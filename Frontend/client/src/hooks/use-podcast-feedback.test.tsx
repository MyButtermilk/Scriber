import { LocaleProvider, LANGUAGE_STORAGE_KEY } from "@/i18n";
import { renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ApiRequestError } from "@/lib/request-errors";
import { toast } from "@/hooks/use-toast";
import { usePodcastFeedback } from "./use-podcast-feedback";

vi.mock("@/hooks/use-toast", () => ({ toast: vi.fn() }));

it("keeps raw player and episode progress errors out of popups", () => {
  window.localStorage.setItem(LANGUAGE_STORAGE_KEY, "en");
  const { result } = renderHook(usePodcastFeedback, { wrapper: LocaleProvider });
  const reference = "1c".repeat(16);
  const error = new ApiRequestError("HTTP 500 request=SECRET https://example.invalid/private", reference);
  result.current.showActionError(error);
  const message = vi.mocked(toast).mock.calls.at(-1)?.[0];
  expect(message?.title).toBe("Episode status not confirmed");
  expect(message?.description).toContain("read and listened");
  expect(message?.description).toContain(reference);
  expect(JSON.stringify(message)).not.toContain("SECRET");
  expect(result.current.requestErrorMessage(error)).not.toContain("example.invalid");
  expect(result.current.requestErrorMessage(error, "Try again.")).toBe("Try again. Reference: " + reference);
});
