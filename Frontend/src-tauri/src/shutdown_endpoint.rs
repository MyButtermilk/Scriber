//! Verify the established server half of a managed shutdown connection.
//! Neither a public health response nor a live child proves port ownership.

use super::BackendJob;
use std::net::TcpStream;

#[cfg(windows)]
pub(super) fn owned_by_backend(
    stream: &TcpStream,
    child_pid: u32,
    redirector_job: Option<&BackendJob>,
) -> bool {
    let Some(owner) = connected_owner(stream) else {
        return false;
    };
    // The packaged sidecar owns its socket directly. A Windows venv's
    // python.exe can forward to the real interpreter in its private kill job.
    owner == child_pid || redirector_job.is_some_and(|job| same_backend_job(job, child_pid, owner))
}

#[cfg(not(windows))]
pub(super) fn owned_by_backend(_: &TcpStream, _: u32, _: Option<&BackendJob>) -> bool {
    // Never send the shell token on an unverified connection.
    false
}

#[cfg(windows)]
fn connected_owner(stream: &TcpStream) -> Option<u32> {
    use std::{
        mem::{offset_of, size_of},
        net::{Ipv4Addr, SocketAddr},
    };
    use windows_sys::Win32::{
        Foundation::{ERROR_INSUFFICIENT_BUFFER, ERROR_SUCCESS},
        NetworkManagement::IpHelper::{
            GetExtendedTcpTable, MIB_TCPROW_OWNER_PID, MIB_TCPTABLE_OWNER_PID, MIB_TCP_STATE_ESTAB,
            TCP_TABLE_OWNER_PID_CONNECTIONS,
        },
        Networking::WinSock::AF_INET,
    };

    let (SocketAddr::V4(client), SocketAddr::V4(server)) =
        (stream.local_addr().ok()?, stream.peer_addr().ok()?)
    else {
        return None;
    };
    if *client.ip() != Ipv4Addr::LOCALHOST || *server.ip() != Ipv4Addr::LOCALHOST {
        return None;
    }

    // The OS API returns a variable-length snapshot. Inspect only the exact
    // reverse four-tuple. Do not retain or log the table or endpoint details.
    let mut buffer = vec![0u32; 4096];
    for _ in 0..3 {
        let capacity = std::mem::size_of_val(buffer.as_slice());
        let mut bytes = u32::try_from(capacity).ok()?;
        // SAFETY: the initialized DWORD buffer is writable, DWORD-aligned
        // and its byte capacity is passed to the OS for this call only.
        let result = unsafe {
            GetExtendedTcpTable(
                buffer.as_mut_ptr().cast(),
                &mut bytes,
                0,
                AF_INET.into(),
                TCP_TABLE_OWNER_PID_CONNECTIONS,
                0,
            )
        };
        let bytes = bytes as usize;
        if result == ERROR_INSUFFICIENT_BUFFER && bytes <= 16 * 1024 * 1024 {
            buffer.resize(bytes.div_ceil(size_of::<u32>()), 0);
            continue;
        }
        let offset = offset_of!(MIB_TCPTABLE_OWNER_PID, table);
        if result != ERROR_SUCCESS || bytes > capacity || bytes < offset {
            return None;
        }
        let count = buffer[0] as usize;
        if count > (bytes - offset) / size_of::<MIB_TCPROW_OWNER_PID>() {
            return None;
        }
        // SAFETY: the SDK layout uses only DWORD fields, with the first
        // row at this DWORD-aligned offset. Both lengths were checked above.
        let rows = unsafe {
            std::slice::from_raw_parts(
                buffer
                    .as_ptr()
                    .cast::<u8>()
                    .add(offset)
                    .cast::<MIB_TCPROW_OWNER_PID>(),
                count,
            )
        };
        let mut matches = rows.iter().filter(|row| {
            row.dwState == MIB_TCP_STATE_ESTAB as u32
                && row.dwLocalAddr.to_ne_bytes() == server.ip().octets()
                && row.dwRemoteAddr.to_ne_bytes() == client.ip().octets()
                && u16::from_be(row.dwLocalPort as u16) == server.port()
                && u16::from_be(row.dwRemotePort as u16) == client.port()
        });
        let pid = matches.next()?.dwOwningPid;
        return (pid != 0 && matches.next().is_none()).then_some(pid);
    }
    None
}

#[cfg(windows)]
fn same_backend_job(job: &BackendJob, launcher: u32, owner: u32) -> bool {
    use windows_sys::Win32::System::JobObjects::{
        JobObjectBasicProcessIdList, QueryInformationJobObject,
    };

    // Query only this shell's unnamed job. An oversized or changing result
    // fails closed and never requires opening a foreign process handle.
    #[repr(C)]
    struct ProcessIds {
        assigned: u32,
        count: u32,
        ids: [usize; 256],
    }
    let mut list = ProcessIds {
        assigned: 0,
        count: 0,
        ids: [0; 256],
    };
    // SAFETY: list has the JOBOBJECT_BASIC_PROCESS_ID_LIST header followed
    // by a bounded array of ULONG_PTR, and the borrowed job handle is live.
    let ok = unsafe {
        QueryInformationJobObject(
            job.handle,
            JobObjectBasicProcessIdList,
            std::ptr::from_mut(&mut list).cast(),
            std::mem::size_of::<ProcessIds>() as u32,
            std::ptr::null_mut(),
        )
    };
    ok != 0
        && list.count == list.assigned
        && list.ids.get(..list.count as usize).is_some_and(|ids| {
            ids.contains(&(launcher as usize)) && ids.contains(&(owner as usize))
        })
}
