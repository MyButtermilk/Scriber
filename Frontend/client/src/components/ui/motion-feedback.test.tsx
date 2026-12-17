import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { TransitionTooltip } from "@/components/ui/transition-tooltip";

describe("transitions.dev feedback primitives", () => {
  it("does not repeat an identical accessible name as the tooltip description", () => {
    const { container } = render(
      <TransitionTooltip content="Refresh logs">
        <button type="button" aria-label="Refresh logs">
          Refresh
        </button>
      </TransitionTooltip>,
    );

    expect(screen.getByRole("button", { name: "Refresh logs" })).not.toHaveAttribute("aria-describedby");
    expect(container.querySelector('[role="tooltip"]')).toHaveAttribute("aria-hidden", "true");
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });
});
