import assert from "node:assert/strict";
import test from "node:test";
import { readMediaDuplicate } from "./media-duplicates";

const file = {
  id: "local-older_108",
  type: "file",
  status: "completed",
  title: "Änderung im Mietrecht",
  date: "2026-03-05",
  duration: "1:03:54",
} as const;

test("existing media can have old IDs but only use the allowed metadata", () => {
  const payload = { duplicate: { ...file, content: "private", sourceUrl: "private" }, message: "private" };
  assert.deepEqual(readMediaDuplicate(payload, "file"), file);
  const pending = { ...file, type: "youtube", status: "processing", duration: "--:--", date: "Today" };
  assert.deepEqual(readMediaDuplicate({ duplicate: pending }, "youtube"), pending);
});

test("reject a wrong source, unsafe links, ambiguous results and error payloads", () => {
  for (const duplicate of [
    null,
    file.id,
    { id: file.id },
    [file],
    { ...file, type: "youtube" },
    { ...file, status: "stopped" },
    { ...file, status: "failed" },
    ...["..", "a#p", "m/d", "m:abc", "later?view=true", "", "a".repeat(64), "z".repeat(129), [file.id]].map((id) => ({
      ...file,
      id,
    })),
    { ...file, title: { text: file.title } },
    { ...file, duration: 65 },
    { ...file, date: null },
  ]) {
    assert.equal(readMediaDuplicate({ duplicate }, "file"), null);
  }
  for (const payload of [file, null, [], "!", true]) assert.equal(readMediaDuplicate(payload, "file"), null);
});

test("do not echo local paths, digests, urls or control characters in a duplicate offer", () => {
  for (const title of ["https://example.com/token", "C:\\private\\secret.wav", "noise\u202E.exe", "f".repeat(64)]) {
    const duplicate = { ...file, title, duration: "private", date: "/home/user/private" };
    assert.deepEqual(readMediaDuplicate({ duplicate }, "file"), { ...file, title: "", duration: "", date: "" });
  }
});
