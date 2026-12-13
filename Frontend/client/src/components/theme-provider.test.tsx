import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const desktopThemeBoundary = vi.hoisted(() => ({
  runtime: { enabled: false },
  setWindowTheme: vi.fn(async (_theme: "dark" | "light") => undefined),
  setAppTheme: vi.fn(async (_theme: "dark" | "light") => undefined),
  invoke: vi.fn(async (_command: string, _payload: unknown) => undefined),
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

type ResolvedTheme = "dark" | "light";

type Deferred = {
  promise: Promise<void>;
  resolve: () => void;
  reject: (reason?: unknown) => void;
};

type ControlledViewTransition = {
  ready: Deferred;
  finished: Deferred;
};

const originalInnerWidth = window.innerWidth;
const originalInnerHeight = window.innerHeight;

function deferred(): Deferred {
  let resolve!: () => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<void>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function installControlledViewTransitions() {
  const transitions: ControlledViewTransition[] = [];
  const startViewTransition = vi.fn((updateCallback: () => void) => {
    const transition = { ready: deferred(), finished: deferred() };
    transitions.push(transition);
    updateCallback();
    return {
      ready: transition.ready.promise,
      finished: transition.finished.promise,
    };
  });

  Object.defineProperty(document, "startViewTransition", {
    configurable: true,
    value: startViewTransition,
  });

  return { startViewTransition, transitions };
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
    Object.defineProperty(window, "innerWidth", { configurable: true, value: 500 });
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 400 });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    Reflect.deleteProperty(document, "startViewTransition");
    Reflect.deleteProperty(document.documentElement, "animate");
    Object.defineProperty(window, "innerWidth", { configurable: true, value: originalInnerWidth });
    Object.defineProperty(window, "innerHeight", { configurable: true, value: originalInnerHeight });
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

  it.each([
    ["light", "dark"],
    ["dark", "light"],
  ] as const)("reveals %s to %s beyond every viewport corner", async (source, target) => {
    const { startViewTransition, transitions } = installControlledViewTransitions();
    const animate = installAnimateSpy();
    const storageKey = renderThemeControl(source, target);

    fireEvent.click(screen.getByRole("button", { name: `Switch to ${target}` }));

    expect(startViewTransition).toHaveBeenCalledOnce();
    expect(document.documentElement).toHaveClass(target);
    expect(document.documentElement).not.toHaveClass(source);
    expect(document.documentElement.style.colorScheme).toBe(target);
    expect(window.localStorage.getItem(storageKey)).toBe(target);
    expect(document.documentElement).toHaveAttribute("data-theme-reveal-active", "true");
    expect(animate).not.toHaveBeenCalled();

    await act(async () => {
      transitions[0].ready.resolve();
      await flushMicrotasks();
    });

    expect(animate).toHaveBeenCalledOnce();
    const [keyframes, options] = animate.mock.calls[0];
    const clipPath = (keyframes as PropertyIndexedKeyframes).clipPath;
    expect(clipPath).toEqual(expect.arrayContaining(["circle(0px at 100px 100px)"]));
    const finalClipPath = Array.isArray(clipPath) ? String(clipPath.at(-1)) : String(clipPath);
    const radius = Number(finalClipPath.match(/^circle\(([\d.]+)px at 100px 100px\)$/)?.[1]);

    // The worked viewport has a 3-4-5 far corner: (500 - 100, 400 - 100)
    // is (400, 300), so 500 px reaches the mathematical corner exactly. At
    // least two extra CSS pixels keep antialiasing/rounding out of the frame.
    expect(radius).toBeGreaterThanOrEqual(502);
    expect((options as KeyframeAnimationOptions & { pseudoElement?: string }).pseudoElement).toBe(
      "::view-transition-new(root)",
    );

    await act(async () => {
      transitions[0].finished.resolve();
      await flushMicrotasks();
    });
    expect(document.documentElement).not.toHaveAttribute("data-theme-reveal-active");
  });

  it.each([
    ["light", "dark"],
    ["dark", "light"],
  ] as const)("keeps native window composition unchanged throughout %s to %s", async (source, target) => {
    vi.useFakeTimers();
    const { transitions } = installControlledViewTransitions();
    installAnimateSpy();
    renderThemeControl(source, target);
    desktopThemeBoundary.runtime.enabled = true;

    fireEvent.click(screen.getByRole("button", { name: `Switch to ${target}` }));
    expect(document.documentElement).toHaveAttribute("data-theme-reveal-active", "true");
    expect(desktopThemeBoundary.setWindowTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.setAppTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.invoke).not.toHaveBeenCalled();

    act(() => vi.advanceTimersByTime(899));
    expect(desktopThemeBoundary.setWindowTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.setAppTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.invoke).not.toHaveBeenCalled();

    await act(async () => {
      transitions[0].finished.resolve();
      await flushMicrotasks();
    });

    expect(document.documentElement).not.toHaveAttribute("data-theme-reveal-active");
    expect(desktopThemeBoundary.setWindowTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.setAppTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.invoke).not.toHaveBeenCalled();

    await act(async () => {
      vi.advanceTimersByTime(1);
      await flushMicrotasks();
    });

    expect(desktopThemeBoundary.setWindowTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.setAppTheme).not.toHaveBeenCalled();
    expect(desktopThemeBoundary.invoke).not.toHaveBeenCalled();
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

  it("does not initialize the main window frame when a secondary WebView opts out", async () => {
    desktopThemeBoundary.runtime.enabled = true;
    render(
      <ThemeProvider defaultTheme="system" storageKey="theme-tray" initializeWindowFrame={false}>
        <ThemeControl target="dark" />
      </ThemeProvider>,
    );

    await act(async () => {
      await flushMicrotasks();
    });

    expect(desktopThemeBoundary.invoke).not.toHaveBeenCalled();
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
