import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";
import { installFastComputedStyle } from "./vitest.computed-style";

// The VM pool reuses workers and creates a new context for each test file only
// while files are scheduled individually. A single-worker run batches files into
// one shared context; fail instead of letting state leak between test files.
const fileContextMarker = Symbol.for("scriber.components.fileContext");
const markedGlobal = globalThis as typeof globalThis & { [fileContextMarker]?: true };
if (markedGlobal[fileContextMarker]) {
  throw new Error(
    "Component test files are sharing one global context. Run them with at least two workers (do not use --maxWorkers=1 or --no-file-parallelism).",
  );
}
markedGlobal[fileContextMarker] = true;

// jsdom has no canvas and reports every request for a context as an error.
// Tests that look at a drawing install their own context.
HTMLCanvasElement.prototype.getContext = () => null;

installFastComputedStyle(window);

afterEach(() => {
  cleanup();
});
