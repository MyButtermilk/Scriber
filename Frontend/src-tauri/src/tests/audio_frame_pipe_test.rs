use super::*;
use std::fmt::Write as _;

const DOCUMENTED_HEADER_HEX: &str =
    "5341463124000200000800002a0000000000000015cd5b07000000000002000002000100";

fn documented_header() -> AudioFrameHeader {
    AudioFrameHeader::new(2048, 42, 123_456_789, 512, 2, AUDIO_FRAME_FLAG_PREBUFFER).unwrap()
}

fn hex(bytes: &[u8]) -> String {
    let mut output = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        write!(&mut output, "{byte:02x}").unwrap();
    }
    output
}

#[test]
fn audio_frame_header_round_trips_with_documented_layout() {
    let header = documented_header();
    let encoded = header.encode().unwrap();

    assert_eq!(encoded.len(), AUDIO_FRAME_HEADER_LEN);
    assert_eq!(hex(&encoded), DOCUMENTED_HEADER_HEX);
    assert_eq!(AudioFrameHeader::decode(&encoded).unwrap(), header);
}

#[test]
fn audio_frame_round_trip_preserves_payload() {
    let header = documented_header();
    let payload = vec![7_u8; header.payload_len as usize];

    let frame = encode_audio_frame(&header, &payload).unwrap();
    let (decoded_header, decoded_payload) = decode_audio_frame(&frame).unwrap();

    assert_eq!(decoded_header, header);
    assert_eq!(decoded_payload, payload.as_slice());
}

#[test]
fn audio_frame_decode_rejects_bad_magic() {
    let mut encoded = documented_header().encode().unwrap();
    encoded[0] = b'X';

    assert!(matches!(
        AudioFrameHeader::decode(&encoded),
        Err(AudioFrameProtocolError::BadMagic { .. })
    ));
}

#[test]
fn audio_frame_rejects_payload_length_mismatch() {
    let header = documented_header();

    assert!(matches!(
        encode_audio_frame(&header, &[0; 12]),
        Err(AudioFrameProtocolError::PayloadLengthMismatch { .. })
    ));
}

#[test]
fn audio_frame_sequence_guard_rejects_out_of_order_frame() {
    let mut guard = AudioFrameSequenceGuard::new();
    let first = AudioFrameHeader::new(1024, 0, 1, 512, 1, 0).unwrap();
    let skipped = AudioFrameHeader::new(1024, 2, 2, 512, 1, 0).unwrap();

    guard.verify_and_advance(&first).unwrap();

    assert!(matches!(
        guard.verify_and_advance(&skipped),
        Err(AudioFrameProtocolError::SequenceOutOfOrder {
            expected: 1,
            actual: 2
        })
    ));
}

#[test]
fn zero_length_end_of_stream_control_frame_round_trips() {
    let header =
        AudioFrameHeader::new(0, 7, 123, 0, 1, AUDIO_FRAME_FLAG_END_OF_STREAM).unwrap();
    let frame = encode_audio_frame(&header, &[]).unwrap();
    let (decoded, payload) = decode_audio_frame(&frame).unwrap();

    assert_eq!(decoded, header);
    assert!(payload.is_empty());
}

#[test]
fn zero_length_non_eos_frame_is_rejected() {
    assert!(matches!(
        AudioFrameHeader::new(0, 0, 0, 0, 1, 0),
        Err(AudioFrameProtocolError::InvalidFrameCount { frame_count: 0 })
    ));
}
