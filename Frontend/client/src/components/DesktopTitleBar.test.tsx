import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const runtime = vi.hoisted(() => ({ tauri: false, close: vi.fn(), minimize: vi.fn() }));

vi.mock("@tauri-apps/api/window", () => ({ getCurrentWindow: () => runtime }));

vi.mock("@/lib/backend", () => ({
  isTauriRuntime: () => runtime.tauri,
}));

import { LocaleProvider } from "@/i18n";
import { onWindowClosing } from "@/lib/window-lifecycle";
import { DesktopTitleBar } from "./DesktopTitleBar";

describe("DesktopTitleBar", () => {
  beforeEach(() => {
    runtime.tauri = false;
  });

  it("renders nothing outside the Tauri runtime", () => {
    const { container } = render(<DesktopTitleBar />, { wrapper: LocaleProvider });
    expect(container).toBeEmptyDOMElement();
  });

  it("announces a close synchronously before invoking the desktop command exactly once", async () => {
    runtime.tauri = true;
    render(<DesktopTitleBar />, { wrapper: LocaleProvider });
    const controller = new AbortController();
    const save = vi.fn();
    onWindowClosing(save, controller.signal);
    try {
      fireEvent.click(screen.getByRole("button", { name: "Minimize window" }));
      await waitFor(() => expect(runtime.minimize).toHaveBeenCalledOnce());
      expect(save).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Close window" }));
      expect(save).toHaveBeenCalledOnce();
      await waitFor(() => expect(runtime.close).toHaveBeenCalledOnce());
      expect(save).toHaveBeenCalledBefore(runtime.close);
    } finally {
      controller.abort();
    }
  });
});
