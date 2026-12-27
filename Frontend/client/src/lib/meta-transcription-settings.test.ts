import assert from "node:assert/strict";
import test from "node:test";

import { workspaceGermanTranslations } from "@/i18n/translations/de/de-startup";
import {
  META_MEETING_FINAL_STT_OPTION,
  META_TRANSCRIPTION_OPTIONS,
  metaFrontendModelForService,
  metaSettingsPatchForModel,
} from "@/lib/meta-transcription-settings";

test("Meta offers separate realtime and async routes for one published model", () => {
  assert.deepEqual(
    META_TRANSCRIPTION_OPTIONS.map((option) => option.group),
    ["cloud_streaming", "cloud_async"],
  );
  for (const option of META_TRANSCRIPTION_OPTIONS) {
    assert.equal(option.model, "muse-voice-transcribe-1.0");
    assert.equal(option.usdPerHour, 0.18);
    assert.equal(metaFrontendModelForService(option.service), option.value);
    assert.deepEqual(metaSettingsPatchForModel(option.value), { defaultSttService: option.service });
    assert.ok(workspaceGermanTranslations[option.routeNote]);
    if (option.value === "meta-realtime") {
      assert.equal("wordErrorRatePercent" in option && option.wordErrorRatePercent, 3.06);
    } else {
      assert.equal("wordErrorRatePercent" in option, false);
    }
  }
  assert.equal(metaSettingsPatchForModel("meta-unknown"), null);
  assert.equal(metaFrontendModelForService("meta"), null);
});

test("Meta Meeting option does not promise five-hour or word-level support", () => {
  assert.equal(META_MEETING_FINAL_STT_OPTION.value, "meta_stt_async");
  assert.equal(META_MEETING_FINAL_STT_OPTION.nativeDiarization, true);
  assert.equal(META_MEETING_FINAL_STT_OPTION.fiveHourSupported, false);
  assert.match(META_MEETING_FINAL_STT_OPTION.detail, /10 minutes/);
  assert.ok(workspaceGermanTranslations[META_MEETING_FINAL_STT_OPTION.detail]);
});
