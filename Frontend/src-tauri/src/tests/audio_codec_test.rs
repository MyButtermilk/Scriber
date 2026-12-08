use super::*;

fn test_plan(max_pcm_bytes: u64) -> EncoderPlan {
    EncoderPlan {
        format: EncodedAudioFormat::WavPcm16,
        implementation: EncoderImplementation::WavPcm16Virtual,
        sample_rate: 16_000,
        channels: 1,
        bits_per_sample: 16,
        queue_capacity_frames: 8,
        max_pcm_bytes,
    }
}

fn read_u16(bytes: &[u8], offset: usize) -> u16 {
    u16::from_le_bytes(bytes[offset..offset + 2].try_into().unwrap())
}

fn read_u32(bytes: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(bytes[offset..offset + 4].try_into().unwrap())
}

#[test]
fn wav_header_has_exact_pcm16_riff_sizes() {
    let header = wav_pcm16_header(16_000, 1, 32_000).unwrap();

    assert_eq!(&header[0..4], b"RIFF");
    assert_eq!(read_u32(&header, 4), 32_036);
    assert_eq!(&header[8..12], b"WAVE");
    assert_eq!(&header[12..16], b"fmt ");
    assert_eq!(read_u32(&header, 16), 16);
    assert_eq!(read_u16(&header, 20), WAV_FORMAT_PCM);
    assert_eq!(read_u16(&header, 22), 1);
    assert_eq!(read_u32(&header, 24), 16_000);
    assert_eq!(read_u32(&header, 28), 32_000);
    assert_eq!(read_u16(&header, 32), 2);
    assert_eq!(read_u16(&header, 34), 16);
    assert_eq!(&header[36..40], b"data");
    assert_eq!(read_u32(&header, 40), 32_000);
}

#[test]
fn virtual_wav_preserves_fragmented_segments_without_pcm_reassembly() {
    let first = Arc::new(vec![1_u8, 2, 3]);
    let second = Arc::new(vec![4_u8]);
    let first_identity = first.as_slice().as_ptr();
    let second_identity = second.as_slice().as_ptr();
    let mut encoder = WavPcm16VirtualEncoder::new(test_plan(16)).unwrap();

    encoder.push_pcm_segment(Arc::clone(&first)).unwrap();
    encoder.push_pcm_segment(Arc::clone(&second)).unwrap();
    let wav = encoder.finish().unwrap();

    assert_eq!(wav.pcm_bytes(), 4);
    assert_eq!(wav.total_bytes(), 48);
    assert_eq!(wav.segments().len(), 2);
    assert_eq!(wav.segments()[0].as_slice().as_ptr(), first_identity);
    assert_eq!(wav.segments()[1].as_slice().as_ptr(), second_identity);
    let mut emitted = Vec::new();
    assert_eq!(wav.write_to(&mut emitted).unwrap(), 48);
    assert_eq!(&emitted[44..], &[1, 2, 3, 4]);
}

#[test]
fn virtual_wav_rejects_overflow_before_mutating_segments() {
    let mut encoder = WavPcm16VirtualEncoder::new(test_plan(4)).unwrap();
    encoder
        .push_pcm_segment(Arc::new(vec![1_u8, 2, 3, 4]))
        .unwrap();

    assert_eq!(
        encoder.push_pcm_segment(Arc::new(vec![5_u8, 6])),
        Err(AudioCodecError::PcmLimitExceeded)
    );
    let wav = encoder.finish().unwrap();
    assert_eq!(wav.pcm_bytes(), 4);
    assert_eq!(wav.segments().len(), 1);
}

#[test]
fn plan_parse_is_exact_and_fail_closed() {
    let value = json!({
        "schemaVersion": "1",
        "format": "wav_pcm16",
        "implementation": "wav_pcm16_virtual",
        "sampleRate": 16_000,
        "channels": 1,
        "bitsPerSample": 16,
        "queueCapacityFrames": 8,
        "maxPcmBytes": 32_000,
    });
    let plan = EncoderPlan::parse(&value, 16_000, 1).unwrap();
    assert_eq!(plan, test_plan(32_000));
    assert_eq!(
        EncoderPlan::parse(&plan.to_payload(), 16_000, 1).unwrap(),
        plan
    );

    let mut unknown = value.clone();
    unknown["provider"] = Value::String("must-not-cross-boundary".to_string());
    assert_eq!(
        EncoderPlan::parse(&unknown, 16_000, 1),
        Err(AudioCodecError::UnknownPlanField)
    );

    let mut unsupported = value;
    unsupported["implementation"] = Value::String("mp3lame".to_string());
    assert_eq!(
        EncoderPlan::parse(&unsupported, 16_000, 1),
        Err(AudioCodecError::UnsupportedImplementation)
    );
}

#[test]
fn codec_attestation_never_promotes_experimental_features() {
    let payload = codec_attestation_payload();
    assert_eq!(payload["implementations"][0]["id"], "wav_pcm16_virtual");
    assert_eq!(payload["implementations"][0]["lossless"], true);
    assert_eq!(payload["implementations"][0]["productionReady"], false);
    assert_eq!(
        payload["implementations"][0]["lifecycleState"],
        "captureLabGated"
    );
    assert_eq!(payload["implementations"][0]["artifactExposed"], false);
    assert_eq!(payload["implementations"][1]["id"], "wav_pcm16_file_v1");
    assert_eq!(payload["implementations"][1]["productionReady"], true);
    assert_eq!(payload["implementations"][1]["artifactExposed"], true);
}
