import assert from "node:assert/strict";
import test from "node:test";

import {
  failedSessionToastMessage,
  rememberReportedErrorSession,
  showRecordingErrorToast,
} from "@/lib/recording-error-toast";

function finished(session: Record<string, unknown>, sessionId = "session-1") {
  return { apiVersion: "1", type: "session_finished" as const, sessionId, session: { id: sessionId, ...session } };
}

test("a failed session already reported by its error event does not replace that toast", () => {
  const reported = new Set<string>();
  rememberReportedErrorSession(reported, "session-1");
  assert.equal(failedSessionToastMessage(finished({ status: "failed", step: "API key invalid." }), reported), null);
  assert.equal(reported.has("session-1"), false);
});

test("uses the failure step or a legacy marker without treating speech as a diagnostic", () => {
  const kind = (content: string, step?: string) =>
    failedSessionToastMessage(finished({ status: "failed", content, step }), new Set())?.kind;
  assert.equal(kind("partial speech", "API key invalid."), "rejectedKey");
  assert.equal(kind("[Error] Connection failed"), "connection");
  assert.equal(kind("I said [Error] Connection failed"), "failed");
  assert.equal(kind(""), "failed");
  assert.equal(failedSessionToastMessage(finished({ status: "completed" }), new Set()), null);
});

test("only app-owned guidance reaches notifications, once per error and session", () => {
  const shown: object[] = [];
  const event = {
    type: "error",
    apiVersion: "1",
    sessionId: "a",
    category: "auth_invalid",
    message: "Arbitrary server error with secret token",
    title: "secret title",
    providerLabel: "secret provider",
    code: "secret code",
  } as const;
  const toast = (item: object) => shown.push(item);
  showRecordingErrorToast(toast, event);
  showRecordingErrorToast(toast, event);
  assert.equal(shown.length, 1);
  assert.doesNotMatch(JSON.stringify(shown), /secret|Arbitrary/);
  assert.match(JSON.stringify(shown), /API key|API-Schlüssel/i);
  showRecordingErrorToast(toast, { ...event, sessionId: "b" });
  assert.equal(shown.length, 2);
});

test("reported error sessions stay bounded", () => {
  const reported = new Set<string>();
  for (let index = 0; index < 40; index += 1) {
    rememberReportedErrorSession(reported, `session-${index}`);
  }
  rememberReportedErrorSession(reported, "");

  assert.equal(reported.size, 32);
  assert.equal(reported.has("session-0"), false);
  assert.equal(reported.has("session-39"), true);
});
