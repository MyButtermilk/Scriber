import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { WavePhysicsLoader } from "./wave-physics-loader";

it("announces only a labeled loader and stays decoration beside other text", () => {
  const { rerender } = render(<WavePhysicsLoader label="Loading meetings" />);
  expect(screen.getByRole("status", { name: "Loading meetings" })).toBeInTheDocument();
  rerender(<WavePhysicsLoader />);
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.getByTestId("wave-physics-loader")).toHaveAttribute("aria-hidden", "true");
});

it("moves each string by exactly one period, so that the loop has no seam", () => {
  render(<WavePhysicsLoader size="panel" />);
  const loader = screen.getByTestId("wave-physics-loader");
  const strings = loader.querySelectorAll("svg");
  expect(strings).toHaveLength(3);
  const width = Number.parseFloat(loader.style.width);
  expect(loader.style.getPropertyValue("--period")).toBe(`${-width}px`);
  strings.forEach((string) => expect(string).toHaveAttribute("width", String(2 * width)));
});
