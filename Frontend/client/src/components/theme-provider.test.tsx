import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";

const desktopThemeBoundary = vi.hoisted(() => ({
  runtime: { enabled: false },
  setWindowTheme: vi.fn(async (_theme: "dark" | "light") => undefined),
  setAppTheme: vi.fn(async (_theme: "dark" | "light") => undefined),
  invoke: vi.fn(async (_command: string, _payload: unknown): Promise<unknown> => undefined),
}));

vi.mock("@/lib/backend", () => ({
  isTauriRuntime: () => desktopThemeBoundary.runtime.enabled,
}));

vi.mock("@tauri-apps/api/window", () => ({
  getCurrentWindow: () => ({ setTheme: desktopThemeBoundary.setWindowTheme }),
}));

vi.mock("@tauri-apps/api/app", () => ({
  setTheme: desktopThemeBoundary.setAppTheme,
}));

vi.mock("@tauri-apps/api/core", () => ({
  invoke: desktopThemeBoundary.invoke,
}));

import { LocaleProvider } from "@/i18n";
import { ThemeToggle } from "./theme-toggle";
import { ThemeProvider, useTheme } from "./theme-provider";
import { Toaster } from "./ui/toaster";
import { dismiss } from "@/hooks/use-toast";

type ResolvedTheme = "dark" | "light";

type Deferred = {
  promise: Promise<void>;
  resolve: () => void;
  reject: (reason?: unknown) => void;
};

function deferred(): Deferred {
  let resolve!: () => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<void>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function installAnimateSpy() {
  const animation = { cancel: vi.fn() } as unknown as Animation;
  const animate = vi.fn(
    (_keyframes: Keyframe[] | PropertyIndexedKeyframes, _options?: number | KeyframeAnimationOptions) => animation,
  );
  Object.defineProperty(document.documentElement, "animate", {
    configurable: true,
    value: animate,
  });
  return animate;
}

function ThemeControl({ target }: { target: ResolvedTheme }) {
  const { resolvedTheme, setTheme } = useTheme();
  return (
    <>
      <output data-testid="resolved-theme">{resolvedTheme}</output>
      <button
        type="button"
        onClick={() =>
          setTheme(target, {
            origin: { x: 100, y: 100 },
          })
        }
      >
        Switch to {target}
      </button>
    </>
  );
}

function renderThemeControl(source: ResolvedTheme, target: ResolvedTheme) {
  const storageKey = `theme-provider-test-${source}-to-${target}`;
  window.localStorage.setItem(storageKey, source);
  render(
    <ThemeProvider defaultTheme={source} storageKey={storageKey}>
      <ThemeControl target={target} />
    </ThemeProvider>,
  );
  expect(screen.getByTestId("resolved-theme")).toHaveTextContent(source);
  expect(document.documentElement).toHaveClass(source);
  return storageKey;
}

async function flushMicrotasks(rounds = 12) {
  for (let round = 0; round < rounds; round += 1) {
    await Promise.resolve();
  }
}

describe("ThemeProvider circular reveal", () => {
  beforeEach(() => {
    desktopThemeBoundary.runtime.enabled = false;
    desktopThemeBoundary.setWindowTheme.mockClear();
    desktopThemeBoundary.setAppTheme.mockClear();
    desktopThemeBoundary.invoke.mockClear();
    window.localStorage.clear();
    document.documentElement.classList.remove("dark", "light");
    document.documentElement.style.colorScheme = "";
    delete document.documentElement.dataset.themeRevealActive;
    document.querySelectorAll(".theme-reveal-overlay").forEach((overlay) => overlay.remove());
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(() => true),
      })),
    );
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    Reflect.deleteProperty(document, "startViewTransition");
    Reflect.deleteProperty(document.documentElement, "animate");
    document.documentElement.classList.remove("dark", "light");
    document.documentElement.style.colorScheme = "";
    delete document.documentElement.dataset.themeRevealActive;
  });

  function renderToggle() {
    const storageKey = "scriber-theme";
    window.localStorage.setItem(storageKey, "light");
    render(
      <LocaleProvider>
        <ThemeProvider storageKey={storageKey} initializeWindowFrame={false}>
          <ThemeToggle />
        </ThemeProvider>
      </LocaleProvider>,
    );
    return screen.getByRole("switch");
  }

  it("reverses an immediate second switch even before a view transition takes its snapshot", async () => {
    const snapshots: Array<() => void> = [];
    const requests: Deferred[] = [];
    Object.defineProperty(document, "startViewTransition", {
      configurable: true,
      value: (update: () => void) => {
        const transition = deferred();
        requests.push(transition);
        snapshots.push(update);
        return { ready: transition.promise, finished: transition.promise };
      },
    });
    const animate = installAnimateSpy();
    const button = renderToggle();
    fireEvent.click(button);
    expect(localStorage.getItem("scriber-theme")).toBe("dark");
    fireEvent.click(button);
    expect(localStorage.getItem("scriber-theme")).toBe("light");
    // A tardy callback from the first click must neither reapply dark nor
    // attach a stale animation to a more recent transition.
    await act(async () => {
      for (const snapshot of snapshots.reverse()) snapshot();
      for (const request of requests) request.resolve();
      await flushMicrotasks();
    });
    expect(animate.mock.calls.length).toBeLessThanOrEqual(1);
    expect(button).toHaveAttribute("aria-checked", "false");
    expect(document.documentElement).toHaveClass("light");
    expect(document.documentElement).not.toHaveAttribute("data-theme-reveal-active");
  });

  it("responds immediately without covering the workspace if view transitions are unavailable", () => {
    vi.useFakeTimers();
    const button = renderToggle();
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-checked", "true");
    expect(document.documentElement).toHaveClass("dark");
    expect(document.querySelector(".theme-reveal-overlay")).toBeNull();
    fireEvent.click(button);
    act(() => {
      vi.runAllTimers();
    });
    expect(button).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem("scriber-theme")).toBe("light");
    expect(document.documentElement).toHaveClass("light");
  });

  it("announces the mode consistently even when the transition API throws", () => {
    Object.defineProperty(document, "startViewTransition", {
      configurable: true,
      value: () => {
        throw new Error("Cannot snapshot this WebView");
      },
    });
    const button = renderToggle();
    expect(button).toHaveAccessibleName("Dark mode");
    button.focus();
    fireEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAccessibleName("Dark mode");
    expect(button).toHaveAttribute("aria-checked", "true");
    expect(button).toHaveAttribute("title", "Switch to light mode");
    expect(document.documentElement).not.toHaveAttribute("data-theme-reveal-active");
  });

  it("initializes the theme-invariant desktop frame once on startup", async () => {
    desktopThemeBoundary.runtime.enabled = true;
    renderThemeControl("light", "dark");

    await act(async () => {
      await flushMicrotasks();
    });

    expect(desktopThemeBoundary.invoke).toHaveBeenCalledOnce();
    expect(desktopThemeBoundary.invoke).toHaveBeenCalledWith("initialize_desktop_window_frame");
    expect(desktopThemeBoundary.setWindowTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.setAppTheme).not.toHaveBeenCalled();
  });

  it("offers a redacted history check on the next opening without starting any file request", async () => {
    desktopThemeBoundary.runtime.enabled = true;
    desktopThemeBoundary.invoke.mockResolvedValueOnce({
      failed: true,
      duplicate: true,
      unconfirmed: true,
      fileName: "private-name.wav",
      error: "secret",
    });
    const request = vi.fn();
    vi.stubGlobal("XMLHttpRequest", request);
    const location = memoryLocation({ path: "/live-mic", record: true });
    render(
      <LocaleProvider>
        <ThemeProvider>
          <Router hook={location.hook}>
            <Toaster />
          </Router>
        </ThemeProvider>
      </LocaleProvider>,
    );
    const history = await screen.findByRole("link", { name: "Review in Files" });
    expect(history).toHaveAttribute("href", "/file");
    expect(document.body).toHaveTextContent("File import unsuccessful");
    expect(document.body).toHaveTextContent("Upload not confirmed");
    expect(document.body).toHaveTextContent("Already in history");
    expect(document.body).toHaveTextContent("Check history first.");
    expect(document.body).not.toHaveTextContent(/private-name|secret/);
    fireEvent.click(history);
    expect(location.history.at(-1)).toBe("/file");
    expect(request).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.invoke).toHaveBeenCalledOnce();
    act(() => dismiss());
  });

  it("resolves the stored theme on the first render without a dark flash", () => {
    const renders: ResolvedTheme[] = [];
    function RenderProbe() {
      renders.push(useTheme().resolvedTheme);
      return null;
    }
    window.localStorage.setItem("theme-first-paint", "light");
    render(
      <ThemeProvider defaultTheme="system" storageKey="theme-first-paint">
        <RenderProbe />
      </ThemeProvider>,
    );
    expect(renders[0]).toBe("light");
    expect(renders).not.toContain("dark");
  });
});

describe("ThemeProvider cross-window synchronization", () => {
  const storageKey = "scriber-theme";

  function dispatchStorage(key: string | null, newValue: string | null) {
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key, newValue }));
    });
  }

  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.classList.remove("dark", "light");
    document.documentElement.style.colorScheme = "";
    vi.stubGlobal(
      "matchMedia",
      vi.fn((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(() => true),
      })),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    document.documentElement.classList.remove("dark", "light");
    document.documentElement.style.colorScheme = "";
  });

  it("applies a theme changed by another window and falls back for cleared or invalid values", () => {
    window.localStorage.setItem(storageKey, "light");
    const view = render(
      <ThemeProvider defaultTheme="system" storageKey={storageKey} initializeWindowFrame={false}>
        <ThemeControl target="dark" />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("resolved-theme")).toHaveTextContent("light");
    expect(document.documentElement).toHaveClass("light");

    dispatchStorage(storageKey, "dark");
    expect(screen.getByTestId("resolved-theme")).toHaveTextContent("dark");
    expect(document.documentElement).toHaveClass("dark");
    expect(document.documentElement).not.toHaveClass("light");
    expect(document.documentElement.style.colorScheme).toBe("dark");

    // Unrelated keys never change the theme.
    dispatchStorage("scriber-ui-locale", "de");
    expect(document.documentElement).toHaveClass("dark");

    // Removing or corrupting the preference falls back to the system default.
    dispatchStorage(storageKey, null);
    expect(screen.getByTestId("resolved-theme")).toHaveTextContent("light");
    expect(document.documentElement).toHaveClass("light");

    dispatchStorage(storageKey, "dark");
    dispatchStorage(storageKey, "sepia");
    expect(screen.getByTestId("resolved-theme")).toHaveTextContent("light");

    dispatchStorage(storageKey, "dark");
    dispatchStorage(null, null);
    expect(screen.getByTestId("resolved-theme")).toHaveTextContent("light");
    expect(document.documentElement).toHaveClass("light");

    view.unmount();
    dispatchStorage(storageKey, "dark");
    expect(document.documentElement).toHaveClass("light");
  });
});
