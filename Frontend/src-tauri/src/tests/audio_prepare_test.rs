use super::*;
use crate::audio_codec::{EncodedAudioFormat, EncoderImplementation};

fn test_plan(queue_capacity_frames: usize, max_pcm_bytes: u64) -> EncoderPlan {
    EncoderPlan {
        format: EncodedAudioFormat::WavPcm16,
        implementation: EncoderImplementation::WavPcm16Virtual,
        sample_rate: 16_000,
        channels: 1,
        bits_per_sample: 16,
        queue_capacity_frames,
        max_pcm_bytes,
    }
}

fn file_plan(queue_capacity_frames: usize, max_pcm_bytes: u64) -> EncoderPlan {
    EncoderPlan {
        implementation: EncoderImplementation::WavPcm16FileV1,
        ..test_plan(queue_capacity_frames, max_pcm_bytes)
    }
}

fn test_artifact_target() -> CaptureArtifactTarget {
    let lease_id = uuid::Uuid::new_v4().simple().to_string();
    CaptureArtifactTarget {
        path: std::env::temp_dir().join(format!("{lease_id}.wav")),
        lease_id,
    }
}

#[test]
fn bounded_worker_preserves_fragmented_pcm() {
    let mut worker = AudioPreparationWorker::start(test_plan(8, 32)).unwrap();
    assert_eq!(
        worker.try_submit(Arc::new(vec![1_u8, 2, 3])),
        AudioPreparationSubmit::Accepted
    );
    assert_eq!(
        worker.try_submit(Arc::new(vec![4_u8])),
        AudioPreparationSubmit::Accepted
    );

    let result = worker.finish().unwrap();
    assert_eq!(result.state, AudioPreparationState::Ready);
    assert_eq!(result.submitted_segments, 2);
    assert_eq!(result.submitted_pcm_bytes, 4);
    assert_eq!(result.virtual_wav.as_ref().unwrap().pcm_bytes(), 4);
}

#[test]
fn bounded_worker_queue_overflow_invalidates_only_candidate() {
    let (gate_tx, gate_rx) = mpsc::channel();
    let mut worker =
        AudioPreparationWorker::start_inner(test_plan(1, 32), None, Some(gate_rx)).unwrap();
    assert_eq!(
        worker.try_submit(Arc::new(vec![1_u8, 2])),
        AudioPreparationSubmit::Accepted
    );
    assert_eq!(
        worker.try_submit(Arc::new(vec![3_u8, 4])),
        AudioPreparationSubmit::CandidateInvalidated
    );
    gate_tx.send(()).unwrap();

    let result = worker.finish().unwrap();
    assert_eq!(result.state, AudioPreparationState::Invalidated);
    assert_eq!(result.reason, Some("encoderQueueFull"));
    assert!(result.virtual_wav.is_none());
    assert_eq!(result.submitted_segments, 1);
    assert_eq!(result.submitted_pcm_bytes, 2);
}

#[test]
fn pcm_limit_overflow_is_local_candidate_failure() {
    let mut worker = AudioPreparationWorker::start(test_plan(8, 4)).unwrap();
    assert_eq!(
        worker.try_submit(Arc::new(vec![0_u8; 6])),
        AudioPreparationSubmit::CandidateInvalidated
    );

    let result = worker.finish().unwrap();
    assert_eq!(result.state, AudioPreparationState::Invalidated);
    assert_eq!(result.reason, Some("audioPreparationPcmLimitExceeded"));
    assert!(result.virtual_wav.is_none());
    assert_eq!(result.submitted_pcm_bytes, 0);
}

#[test]
fn production_file_worker_streams_pcm_and_patches_header() {
    let target = test_artifact_target();
    let mut worker =
        AudioPreparationWorker::start_file(file_plan(8, 32), target.clone()).unwrap();
    assert_eq!(
        worker.try_submit(Arc::new(vec![1_u8, 2, 3, 4])),
        AudioPreparationSubmit::Accepted
    );
    let result = worker.finish().unwrap();

    assert_eq!(result.state, AudioPreparationState::Ready);
    let artifact = result.artifact.as_ref().unwrap();
    assert_eq!(artifact.lease_id, target.lease_id);
    assert_eq!(artifact.pcm_bytes, 4);
    assert_eq!(artifact.byte_length, 48);
    let bytes = fs::read(&target.path).unwrap();
    assert_eq!(&bytes[0..4], b"RIFF");
    assert_eq!(u32::from_le_bytes(bytes[4..8].try_into().unwrap()), 40);
    assert_eq!(u32::from_le_bytes(bytes[40..44].try_into().unwrap()), 4);
    assert_eq!(&bytes[44..], &[1, 2, 3, 4]);
    fs::remove_file(target.path).unwrap();
}

#[test]
fn production_file_worker_removes_partial_artifact_on_invalidation() {
    let target = test_artifact_target();
    let mut worker =
        AudioPreparationWorker::start_file(file_plan(8, 4), target.clone()).unwrap();
    assert_eq!(
        worker.try_submit(Arc::new(vec![0_u8; 6])),
        AudioPreparationSubmit::CandidateInvalidated
    );
    let result = worker.finish().unwrap();

    assert_eq!(result.state, AudioPreparationState::Invalidated);
    assert!(!target.path.exists());
}
