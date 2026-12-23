import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { Accordion, AccordionContent, AccordionItem, AccordionTrigger } from "@/components/ui/accordion";

describe("Accordion transitions", () => {
  it("publishes no measured size that would restyle the whole panel after it opens", () => {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 640, 90_000));
    const item = (label: string) => (
      <Accordion type="multiple" value={["details"]}>
        <AccordionItem value="details">
          <AccordionTrigger>Details</AccordionTrigger>
          <AccordionContent style={{ color: "red" }}>{label}</AccordionContent>
        </AccordionItem>
      </Accordion>
    );
    const { container, rerender } = render(item("First"));
    rerender(item("Second"));
    const { style } = container.querySelector<HTMLElement>(".t-acc-presence")!;
    expect(style.getPropertyValue("--radix-collapsible-content-height")).toBe("auto");
    expect(style.getPropertyValue("--radix-collapsible-content-width")).toBe("auto");
    expect(style.color).toBe("red");
  });

  it("keeps the grid panel mounted but removes closed content from interaction and accessibility", () => {
    const { container } = render(
      <Accordion type="single" collapsible>
        <AccordionItem value="details">
          <AccordionTrigger>Details</AccordionTrigger>
          <AccordionContent>
            <button type="button">Inside action</button>
          </AccordionContent>
        </AccordionItem>
      </Accordion>,
    );
    const trigger = screen.getByRole("button", { name: "Details" });
    const panel = container.querySelector(".t-acc-panel");
    const presence = container.querySelector(".t-acc-presence");

    expect(container.querySelector(".t-acc")).not.toBeNull();
    expect(container.querySelector(".t-acc-chevron")).not.toBeNull();
    expect(presence).not.toBe(panel);
    expect(presence).toContainElement(panel as HTMLElement);
    expect(presence).toHaveAttribute("aria-hidden", "true");
    expect(presence).toHaveAttribute("inert");
    expect(panel).toHaveAttribute("aria-hidden", "true");
    expect(panel).toHaveAttribute("inert");
    expect(screen.queryByRole("button", { name: "Inside action" })).not.toBeInTheDocument();

    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(panel).not.toHaveAttribute("aria-hidden");
    expect(panel).not.toHaveAttribute("inert");
    expect(screen.getByRole("button", { name: "Inside action" })).toBeInTheDocument();

    fireEvent.click(trigger);
    expect(panel).toHaveAttribute("aria-hidden", "true");
    expect(screen.queryByRole("button", { name: "Inside action" })).not.toBeInTheDocument();
  });
});
