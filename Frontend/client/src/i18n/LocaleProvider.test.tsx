import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const key = "scriber-ui-locale";

beforeEach(() => {
  vi.resetModules();
  window.localStorage.setItem(key, "en");
});
afterEach(() => {
  vi.doUnmock("@/i18n/translations/de");
});

async function pendingCatalog() {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  vi.doMock("@/i18n/translations/de", async () => {
    await gate;
    return { germanTranslations: { Ready: "Bereit" } };
  });
  const locale = await import("@/i18n");
  const controls = renderHook(locale.useI18n, { wrapper: locale.LocaleProvider });
  async function finish() {
    await act(async () => {
      release();
      await vi.dynamicImportSettled();
    });
  }
  return { ...controls, finish, locale };
}

function fromOtherWindow(value: string) {
  window.localStorage.setItem(key, value);
  window.dispatchEvent(new StorageEvent("storage", { key, newValue: value }));
}

it.each(["local", "remote", "toggle", "unmount"])(
  "discards a pending dictionary when the last instruction is %s",
  async (change) => {
    const { result, finish, locale, unmount } = await pendingCatalog();
    act(() => result.current.setLocale("de"));
    expect(result.current.locale).toBe("en");
    act(() => {
      if (change === "remote") fromOtherWindow("en");
      else if (change === "toggle") result.current.toggleLocale();
      else if (change === "unmount") unmount();
      else result.current.setLocale("en");
    });
    await finish();
    expect(locale.getCurrentLocale()).toBe("en");
    expect(document.documentElement.lang).toBe("en");
    expect(window.localStorage.getItem(key)).toBe("en");
    if (change !== "unmount") {
      act(() => result.current.setLocale("de"));
      expect(result.current.t("Ready")).toBe("Bereit");
    }
  },
);

it("takes the latest remote choice without echoing the storage event", async () => {
  const { result, finish } = await pendingCatalog();
  act(() => fromOtherWindow("de"));
  act(() => fromOtherWindow("en"));
  const writes = vi.spyOn(Storage.prototype, "setItem");
  await finish();
  expect(result.current.locale).toBe("en");
  expect(writes).not.toHaveBeenCalled();
  act(() => fromOtherWindow("de"));
  expect(result.current.locale).toBe("de");
  expect(document.documentElement.lang).toBe("de");
});

it("reads the latest preference even when it changes between bootstrap and mount", async () => {
  vi.doMock("@/i18n/translations/de", () => ({ germanTranslations: { Ready: "Bereit" } }));
  const locale = await import("@/i18n");
  await locale.initializeLocaleCatalog();
  window.localStorage.setItem(key, "de");
  const { result } = renderHook(locale.useI18n, { wrapper: locale.LocaleProvider });
  await act(async () => vi.dynamicImportSettled());
  expect(result.current.t("Ready")).toBe("Bereit");
  expect(locale.getCurrentLocale()).toBe("de");
});

it("can load translations after a failed first import", async () => {
  vi.spyOn(console, "debug").mockImplementation(() => {});
  vi.doMock("@/i18n/translations/de", () => {
    throw new Error("Missing chunk");
  });
  const locale = await import("@/i18n");
  const { result } = renderHook(locale.useI18n, { wrapper: locale.LocaleProvider });
  await act(async () => {
    result.current.setLocale("de");
    await vi.dynamicImportSettled();
  });
  expect(result.current.locale).toBe("en");
  expect(window.localStorage.getItem(key)).toBe("en");
  expect(result.current.localeLoadFailed).toBe(true);
  vi.doMock("@/i18n/translations/de", () => ({ germanTranslations: { Ready: "Bereit" } }));
  await act(async () => {
    result.current.setLocale("de");
    await vi.dynamicImportSettled();
  });
  expect(result.current.t("Ready")).toBe("Bereit");
  expect(window.localStorage.getItem(key)).toBe("de");
  expect(result.current.localeLoadFailed).toBe(false);
});
