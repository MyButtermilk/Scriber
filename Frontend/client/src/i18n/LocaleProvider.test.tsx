import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const key = "scriber-ui-locale";

beforeEach(() => {
  vi.resetModules();
  window.localStorage.setItem(key, "en");
});
afterEach(() => {
  vi.doUnmock("@/i18n/translations/de");
  vi.doUnmock("@/i18n/translations/de/de-startup");
  vi.doUnmock("@/pages/Settings");
  vi.doUnmock("@/pages/Meetings");
  vi.doUnmock("@/pages/FileTranscribe");
});

const startGerman = { Ready: "Bereit" };
const fullGerman = { ...startGerman, "Only on this tab": "Nur in diesem Tab" };

it.each(["/settings", "/meetings"] as const)(
  "waits for the deferred German labels before publishing %s",
  async (path) => {
    window.localStorage.setItem(key, "de");
    const gate = Promise.withResolvers<void>();
    const full = vi.fn(async () => {
      await gate.promise;
      return { germanTranslations: fullGerman };
    });
    vi.doMock("@/i18n/translations/de/de-startup", () => ({ workspaceGermanTranslations: startGerman }));
    vi.doMock("@/i18n/translations/de", full);
    vi.doMock("@/pages/Settings", () => ({ default: () => null }));
    vi.doMock("@/pages/Meetings", () => ({ default: () => null }));
    vi.doMock("@/pages/FileTranscribe", () => ({ default: () => null }));
    const locale = await import("@/i18n");
    const routes = await import("@/lib/route-preload");
    await locale.initializeLocaleCatalog("workspace");
    await routes.loadRoute("/file");
    expect(locale.translateNow("Ready")).toBe("Bereit");
    expect(full).not.toHaveBeenCalled();
    const visit = routes.loadRoute(path);
    const other = routes.loadRoute(path === "/settings" ? "/meetings" : "/settings");
    expect(routes.loadRoute(path)).toBe(visit);
    await vi.waitFor(() => expect(full).toHaveBeenCalledOnce());
    expect(routes.loadedRoute(path)).toBeUndefined();
    gate.resolve();
    const [page] = await Promise.all([visit, other]);
    expect(routes.loadedRoute(path)).toBe(page.default);
    expect(locale.translateNow("Only on this tab")).toBe("Nur in diesem Tab");
  },
);

it("keeps a full catalog after a slower startup import and a later language switch", async () => {
  window.localStorage.setItem(key, "de");
  const gate = Promise.withResolvers<void>();
  vi.doMock("@/i18n/translations/de/de-startup", async () => {
    await gate.promise;
    return { workspaceGermanTranslations: startGerman };
  });
  vi.doMock("@/i18n/translations/de", () => ({ germanTranslations: fullGerman }));
  const locale = await import("@/i18n");
  const starting = locale.initializeLocaleCatalog("workspace");
  await locale.initializeLocaleCatalog("full");
  gate.resolve();
  await starting;
  expect(locale.translateNow("Only on this tab")).toBe("Nur in diesem Tab");
  const { result } = renderHook(locale.useI18n, { wrapper: locale.LocaleProvider });
  act(() => result.current.setLocale("en"));
  expect(result.current.t("Only on this tab")).toBe("Only on this tab");
  act(() => fromOtherWindow("de"));
  expect(result.current.t("Only on this tab")).toBe("Nur in diesem Tab");
});

it("keeps the workspace usable when the extended catalog fails and retries on the next visit", async () => {
  window.localStorage.setItem(key, "de");
  vi.doMock("@/i18n/translations/de/de-startup", () => ({ workspaceGermanTranslations: startGerman }));
  vi.doMock("@/i18n/translations/de", () => {
    throw new Error("Missing chunk");
  });
  vi.doMock("@/pages/Settings", () => ({ default: () => null }));
  const locale = await import("@/i18n");
  const routes = await import("@/lib/route-preload");
  await locale.initializeLocaleCatalog("workspace");
  await expect(routes.loadRoute("/settings")).rejects.toThrow();
  expect(routes.routeIsPending("/settings")).toBe(true);
  expect(locale.translateNow("Ready")).toBe("Bereit");
  vi.doMock("@/i18n/translations/de", () => ({ germanTranslations: fullGerman }));
  await routes.loadRoute("/settings");
  expect(locale.translateNow("Only on this tab")).toBe("Nur in diesem Tab");
});

it("loads full labels before switching to German on an already loaded English page", async () => {
  const { result, locale, finish } = await pendingCatalog();
  await locale.initializeLocaleCatalog("workspace");
  act(() => result.current.setLocale("de"));
  expect(result.current.locale).toBe("en");
  await finish();
  expect(result.current.locale).toBe("de");
  expect(result.current.t("Ready")).toBe("Bereit");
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

it.each(["local", "unmount"])("discards a pending dictionary when the last instruction is %s", async (change) => {
  const { result, finish, locale, unmount } = await pendingCatalog();
  act(() => result.current.setLocale("de"));
  expect(result.current.locale).toBe("en");
  act(() => {
    if (change === "unmount") unmount();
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
});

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
