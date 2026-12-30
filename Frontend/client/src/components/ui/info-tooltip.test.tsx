import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { InfoTooltip } from "./info-tooltip";

describe("InfoTooltip", () => {
  it("keeps the description available when focus scrolls its trigger into view", () => {
    render(<InfoTooltip label="Upload limits">Audio size</InfoTooltip>);
    const trigger = screen.getByRole("button", { name: "Upload limits" });
    act(() => trigger.focus());
    fireEvent.scroll(document);
    expect(trigger).toHaveAccessibleDescription("Upload limits Audio size");
    vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue(new DOMRect(0, -50, 20, 20));
    fireEvent.scroll(document);
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("exposes the complete side note on focus and dismisses with Escape without activating the setting", () => {
    render(
      <InfoTooltip label="Benchmark notes">
        <p>Benchmark scores compare models.</p>
        <p>Higher scores indicate better results.</p>
      </InfoTooltip>,
    );
    const trigger = screen.getByRole("button", { name: "Benchmark notes" });
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    fireEvent.focus(trigger);
    const tooltip = screen.getByRole("tooltip");
    expect(trigger).toHaveAttribute("aria-describedby", tooltip.id);
    expect(tooltip).toHaveTextContent("Higher scores indicate better results.");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    expect(trigger).not.toHaveAttribute("aria-describedby");
  });

  it("supports tap, outside dismissal, and small-screen placement", () => {
    vi.spyOn(window, "innerWidth", "get").mockReturnValue(320);
    render(
      <InfoTooltip label="Data region" compact>
        Region and API key must match.
      </InfoTooltip>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Data region" }));
    expect(screen.getByRole("tooltip")).toHaveStyle({ width: "296px", left: "12px" });
    fireEvent.pointerDown(document.body);
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });
});
