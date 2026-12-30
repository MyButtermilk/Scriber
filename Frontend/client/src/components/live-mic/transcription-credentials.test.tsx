import { expect, it } from "vitest";
import {
  API_CREDENTIAL_SPEC_BY_ID,
  requiredCredentialForTranscriptionModel,
} from "@/components/settings/settings-catalog";
import { missingSpeechProvider } from "@/lib/transcription-credentials";
import { TRANSCRIPTION_MODEL_OPTIONS, transcriptionSettingsPatch } from "@/lib/transcription-options";

it.each(TRANSCRIPTION_MODEL_OPTIONS)("checks the same credential as Settings for $value", ({ value }) => {
  const required = requiredCredentialForTranscriptionModel(value);
  if (value === "onnx_local") {
    expect(required).toBeNull();
    return;
  }
  const spec = API_CREDENTIAL_SPEC_BY_ID[required!.provider];
  const settings = transcriptionSettingsPatch(value);
  expect(missingSpeechProvider({ ...settings, apiKeys: { [spec.apiKeyField]: "" } })).toBe(required!.provider);
  expect(missingSpeechProvider({ ...settings, apiKeys: { [spec.apiKeyField]: "test" } })).toBeUndefined();
});
