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

/** Runs animation frames on a clock that the test moves. */
function installFrames() {
  let now = performance.now();
  let frames = new Map<number, FrameRequestCallback>();
  let id = 0;
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    frames.set((id += 1), callback);
    return id;
  });
  vi.stubGlobal("cancelAnimationFrame", (handle: number) => frames.delete(handle));
  vi.spyOn(performance, "now").mockImplementation(() => now);
  return {
    pending: () => frames.size,
    run(seconds: number) {
      act(() => {
        for (let frame = 0; frame < seconds * 60; frame += 1) {
          now += 1000 / 60;
          const due = [...frames.values()];
          frames = new Map();
          for (const callback of due) callback(now);
        }
      });
    },
  };
}

/** jsdom does not draw. The switch only needs a context that accepts its calls. */
function installCanvas() {
  const gradient = { addColorStop: () => undefined };
  const answers: Record<string, unknown> = {
    getTransform: () => ({ a: 1 }),
    createLinearGradient: () => gradient,
    createRadialGradient: () => gradient,
    createImageData: (width: number, height: number) => ({ data: new Uint8ClampedArray(width * height * 4) }),
  };
  const context = new Proxy({} as Record<string, unknown>, {
    get: (target, key: string) => target[key] ?? answers[key] ?? (() => undefined),
  });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  vi.stubGlobal(
    "Path2D",
    class {
      moveTo() {}
      lineTo() {}
      arc() {}
    },
  );
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect(20, 700, 72, 34));
}

function ThemeControl({ target }: { target: ResolvedTheme }) {
  const { resolvedTheme, setTheme } = useTheme();
  return (
    <>
      <output data-testid="resolved-theme">{resolvedTheme}</output>
      <button type="button" onClick={() => setTheme(target)}>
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

describe("ThemeProvider and the eclipse switch", () => {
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
    vi.restoreAllMocks();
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

  /** The motion loads when the pointer approaches. */
  async function approach(button: HTMLElement) {
    fireEvent.pointerEnter(button);
    await act(async () => {
      await import("@/lib/eclipse-switch");
      await flushMicrotasks();
    });
  }

  const overlay = () => document.querySelector(".theme-reveal-overlay");

  function expectSettled(button: HTMLElement, theme: ResolvedTheme) {
    expect(button).toHaveAttribute("aria-checked", String(theme === "dark"));
    expect(localStorage.getItem("scriber-theme")).toBe(theme);
    expect(document.documentElement).toHaveClass(theme);
    expect(document.documentElement).not.toHaveAttribute("data-theme-reveal-active");
    expect(overlay()).toBeNull();
  }

  it("answers at once, changes the page during totality and leaves nothing behind", async () => {
    installCanvas();
    const frames = installFrames();
    const button = renderToggle();
    await approach(button);
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-checked", "true");
    expect(localStorage.getItem("scriber-theme")).toBe("dark");
    frames.run(0.2);
    expect(document.documentElement).toHaveClass("light");
    expect(overlay()).toHaveAttribute("aria-hidden", "true");
    let covered = "";
    for (let step = 0; step < 90 && !document.documentElement.classList.contains("dark"); step += 1) {
      frames.run(1 / 60);
      covered = (overlay()!.children[1] as HTMLElement).style.opacity;
    }
    expect(document.documentElement).toHaveClass("dark");
    expect(Number(covered)).toBe(1);
    frames.run(6);
    expectSettled(button, "dark");
    expect(frames.pending()).toBe(0);
    fireEvent.click(button);
    frames.run(6);
    expectSettled(button, "light");
    expect(frames.pending()).toBe(0);
  });

  it("reverses a second press at any moment", async () => {
    installCanvas();
    const frames = installFrames();
    const button = renderToggle();
    await approach(button);
    for (const seconds of [0, 0.15, 0.6, 1.2]) {
      fireEvent.click(button);
      frames.run(seconds);
      fireEvent.click(button);
      expect(localStorage.getItem("scriber-theme")).toBe("light");
      frames.run(6);
      expectSettled(button, "light");
    }
  });

  it("counts a press that arrives before the motion has loaded", async () => {
    installCanvas();
    const frames = installFrames();
    const button = renderToggle();
    act(() => {
      // All three arrive before React renders again.
      button.click();
      button.click();
      button.click();
    });
    await approach(button);
    frames.run(6);
    expectSettled(button, "dark");
  });

  it("follows the pointer and decides by position when it lets go", async () => {
    installCanvas();
    const frames = installFrames();
    const button = renderToggle();
    button.setPointerCapture = vi.fn();
    await approach(button);
    // The stub track is 72 by 34 pixels, so the moon travels 38 pixels.
    const drag = (from: number, to: number) => {
      fireEvent.pointerDown(button, { button: 0, clientX: from });
      fireEvent.pointerMove(button, { buttons: 1, clientX: to });
      fireEvent.pointerMove(button, { buttons: 1, clientX: to });
      for (let rest = 0; rest < 8; rest += 1) fireEvent.pointerMove(button, { buttons: 1, clientX: to });
      frames.run(0.1);
      const position = Number((button.firstElementChild as HTMLElement).style.getPropertyValue("--moon"));
      fireEvent.pointerUp(button, { clientX: to });
      fireEvent.click(button);
      frames.run(6);
      return position;
    };
    expect(drag(37, 47)).toBeCloseTo(10 / 38);
    expectSettled(button, "light");
    expect(drag(37, 67)).toBeCloseTo(30 / 38);
    expectSettled(button, "dark");
    expect(drag(75, 45)).toBeCloseTo(8 / 38);
    expectSettled(button, "light");
  });

  it("forgets a press that was released outside the switch", async () => {
    installCanvas();
    const frames = installFrames();
    const button = renderToggle();
    button.setPointerCapture = vi.fn();
    await approach(button);
    fireEvent.pointerDown(button, { button: 0, clientX: 37 });
    // The release happened elsewhere. The pointer returns with no button held.
    fireEvent.pointerMove(button, { buttons: 0, clientX: 70 });
    fireEvent.pointerMove(button, { buttons: 0, clientX: 75 });
    expect(button.setPointerCapture).not.toHaveBeenCalled();
    expect(frames.pending()).toBe(0);
    expectSettled(button, "light");
    fireEvent.click(button);
    frames.run(6);
    expectSettled(button, "dark");
  });

  it("finishes at once when the window is hidden", async () => {
    installCanvas();
    const frames = installFrames();
    const button = renderToggle();
    await approach(button);
    fireEvent.click(button);
    frames.run(0.2);
    expect(overlay()).not.toBeNull();
    vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expectSettled(button, "dark");
  });

  it("lets a change from another window win over a running eclipse", async () => {
    installCanvas();
    const frames = installFrames();
    const button = renderToggle();
    await approach(button);
    fireEvent.click(button);
    frames.run(6);
    fireEvent.click(button);
    frames.run(0.05);
    localStorage.setItem("scriber-theme", "dark");
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: "scriber-theme", newValue: "dark" }));
    });
    frames.run(6);
    expectSettled(button, "dark");
  });

  it("changes at once without an overlay when nothing can be drawn", () => {
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    const button = renderToggle();
    fireEvent.click(button);
    expectSettled(button, "dark");
    fireEvent.click(button);
    expectSettled(button, "light");
  });

  it("changes at once for reduced motion", () => {
    installCanvas();
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query.includes("reduced-motion"),
      media: query,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    const button = renderToggle();
    fireEvent.click(button);
    expectSettled(button, "dark");
  });

  it("keeps its name and the focus while it announces the mode", () => {
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    const button = renderToggle();
    expect(button).toHaveAccessibleName("Dark mode");
    button.focus();
    fireEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAccessibleName("Dark mode");
    expect(button).toHaveAttribute("aria-checked", "true");
    expect(button).toHaveAttribute("title", "Switch to light mode");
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
