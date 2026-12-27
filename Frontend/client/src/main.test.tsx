import { Component, type ReactNode } from "react";
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const boot = vi.hoisted(() => ({
  locale: Promise.resolve(),
  windowModule: Promise.resolve(),
  page: vi.fn((): Promise<unknown> => Promise.resolve()),
  view: null as ReactNode,
  localeReady: false,
  imports: [] as string[],
  access: vi.fn(() => new Promise<void>(() => {})),
  render: vi.fn(),
  createRoot: vi.fn(),
  observe: vi.fn(() => vi.fn()),
}));

vi.mock("./lib/initial-backend-access", () => ({ loadInitialBackendAccess: boot.access }));

vi.mock("react-dom/client", () => ({ createRoot: boot.createRoot }));
vi.mock("@fontsource/inter/latin-400.css", () => ({}));
vi.mock("@carrot-kpi/switzer-font/latin-400.css", () => ({}));
vi.mock("./index.css", () => ({}));
vi.mock("./lib/route-preload", () => ({ preloadRouteChunk: boot.page }));
vi.mock("./i18n", () => ({
  initializeLocaleCatalog: () => boot.locale,
  LocaleProvider: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("./components/AppErrorBoundary", () => ({
  AppErrorBoundary: ({ children }: { children: ReactNode }) => children,
}));
vi.mock("./lib/frontend-performance", () => ({ startFrontendLongTaskObserver: boot.observe }));

function deferred() {
  let resolve!: () => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<void>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.resetModules();
  boot.imports = [];
  boot.localeReady = false;
  boot.view = null;
  boot.windowModule = Promise.resolve();
  boot.page.mockReset().mockResolvedValue(undefined);
  boot.render.mockReset();
  boot.createRoot.mockReset().mockReturnValue({ render: boot.render });
  boot.observe.mockClear();
  boot.access.mockClear();
  document.body.innerHTML = '<div id="root"></div>';
  delete document.body.dataset.scriberOverlayWindow;
  delete document.documentElement.dataset.scriberOverlayWindow;
  vi.doMock("./App", async () => {
    boot.imports.push("main");
    await boot.windowModule;
    return { default: () => boot.view };
  });
  vi.doMock("./components/TrayPanel", async () => {
    boot.imports.push("tray");
    await boot.windowModule;
    return { default: () => null };
  });
  vi.doMock("./components/NativeRecordingOverlay", async () => {
    boot.imports.push("overlay");
    await boot.windowModule;
    return { default: () => null };
  });
});

afterEach(() => {
  window.history.replaceState(null, "", "/");
});

describe("localized window bootstrap", () => {
  it.each([
    { query: "", expected: "main" },
    { query: "?q=overlay=1&tray=10", expected: "main" },
    { query: "?notray=1&overlay=10", expected: "main" },
    { query: "?tray=1", expected: "tray" },
    { query: "?overlay=1&tray=1", expected: "tray" },
    { query: "?overlay=1", expected: "overlay" },
  ])("loads only $expected alongside its locale and waits for both before rendering", async ({ query, expected }) => {
    const locale = deferred();
    const module = deferred();
    boot.locale = locale.promise.then(() => {
      boot.localeReady = true;
    });
    boot.windowModule = module.promise;
    window.history.replaceState(null, "", `/${query}`);
    await import("./main");

    await vi.waitFor(() => expect(boot.imports).toEqual([expected]));
    expect(boot.access).toHaveBeenCalledTimes(expected === "overlay" ? 0 : 1);
    expect(boot.createRoot).not.toHaveBeenCalled();
    expect(boot.localeReady).toBe(false);
    expect(boot.page.mock.calls).toEqual(expected === "main" ? [["/"]] : []);
    expect(boot.observe).toHaveBeenCalledTimes(expected === "main" ? 1 : 0);
    if (expected === "overlay") {
      expect(document.documentElement.dataset.scriberOverlayWindow).toBe("true");
      expect(document.body.dataset.scriberOverlayWindow).toBe("true");
    } else {
      expect(document.body.dataset.scriberOverlayWindow).toBeUndefined();
    }

    module.resolve();
    await Promise.resolve();
    expect(boot.render).not.toHaveBeenCalled();
    locale.resolve();
    await vi.waitFor(() => expect(boot.render).toHaveBeenCalledOnce());
    expect(boot.localeReady).toBe(true);
    expect(boot.observe).toHaveBeenCalledTimes(expected === "main" ? 1 : 0);
  });

  it("waits for the page it opens on, but starts without it when that import fails", async () => {
    boot.locale = Promise.resolve();
    const page = deferred();
    boot.page.mockReturnValue(page.promise);
    window.history.replaceState(null, "", "/settings");
    await import("./main");
    await vi.waitFor(() => expect(boot.imports).toEqual(["main"]));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(boot.page).toHaveBeenCalledExactlyOnceWith("/settings");
    expect(boot.render).not.toHaveBeenCalled();
    page.reject(new Error("chunk unavailable"));
    await vi.waitFor(() => expect(boot.render).toHaveBeenCalledOnce());
  });

  it("shows the loaded app in the first commit instead of suspending once more", async () => {
    boot.locale = Promise.resolve();
    boot.view = <p>Workspace</p>;
    await import("./main");
    await vi.waitFor(() => expect(boot.render).toHaveBeenCalledOnce());
    // Synchronous on purpose: React keeps a shown fallback for 300 ms.
    render(boot.render.mock.calls[0][0]);
    expect(screen.getByText("Workspace")).toBeInTheDocument();
  });

  it("hands a failed app import to the error boundary", async () => {
    boot.locale = Promise.resolve();
    const chunk = deferred();
    boot.windowModule = chunk.promise;
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    class Boundary extends Component<{ children: ReactNode }, { failed: boolean }> {
      state = { failed: false };
      static getDerivedStateFromError() {
        return { failed: true };
      }
      render() {
        return this.state.failed ? <p>Load error</p> : this.props.children;
      }
    }
    await import("./main");
    await vi.waitFor(() => expect(boot.imports).toEqual(["main"]));
    chunk.reject(new Error("chunk unavailable"));
    await vi.waitFor(() => expect(boot.render).toHaveBeenCalledOnce());
    render(<Boundary>{boot.render.mock.calls[0][0]}</Boundary>);
    expect(await screen.findByText("Load error")).toBeInTheDocument();
  });

  it("retains startup fallback when the locale catalog fails", async () => {
    const locale = deferred();
    boot.locale = locale.promise;
    boot.windowModule = Promise.resolve();
    vi.spyOn(console, "debug").mockImplementation(() => undefined);
    await import("./main");
    await vi.waitFor(() => expect(boot.imports).toEqual(["main"]));
    locale.reject(new Error("catalog unavailable"));
    await vi.waitFor(() => expect(boot.render).toHaveBeenCalledOnce());
  });
});
