import assert from "node:assert/strict";
import { test } from "node:test";
import { staticChunkGraph } from "./startup-chunks.ts";

const chunk = (fileName, imports = [], dynamicImports = []) => ({ fileName, imports, dynamicImports });

test("charge each shared chunk once and leave lazy pages and external imports out", () => {
  const entry = chunk("entry.js", ["react.js", "shared.js", "external"], ["settings.js"]);
  const page = chunk("mic.js", ["shared.js", "ui.js"]);
  const react = chunk("react.js");
  const shared = chunk("shared.js", ["react.js"]);
  const ui = chunk("ui.js", ["react.js"]);
  const settings = chunk("settings.js", ["entry.js"]);
  const loaded = staticChunkGraph([settings, entry, page, react, shared, ui]);
  assert.deepEqual(new Set(loaded([entry, page])), new Set([entry, page, react, shared, ui]));
  assert.deepEqual(new Set(loaded([entry])), new Set([entry, react, shared]));
});

test("show the actual import cycle even in a route that is not part of startup", () => {
  const chunks = [
    chunk("app.js", [], ["route.js"]),
    chunk("route.js", ["one.js"]),
    chunk("one.js", ["two.js"]),
    chunk("two.js", ["three.js"]),
    chunk("three.js", ["one.js"]),
  ];
  assert.throws(() => staticChunkGraph(chunks), /one\.js -> two\.js -> three\.js -> one\.js/);
  assert.throws(() => staticChunkGraph([chunk("self.js", ["self.js"])]), /self\.js -> self\.js/);
});

test("look up outgoing edges by name instead of rescanning every chunk for every dependency", () => {
  const leaves = Array.from({ length: 1_000 }, (_, i) => chunk("leaf-" + i));
  const root = chunk(
    "root.js",
    leaves.map((item) => item.fileName),
  );
  let reads = 0;
  const graph = [root, ...leaves].map((item) => ({
    ...item,
    get fileName() {
      reads++;
      return item.fileName;
    },
  }));
  const loaded = staticChunkGraph(graph);
  assert.equal(loaded([graph[0]]).length, graph.length);
  assert.ok(reads < 10 * graph.length, "each static edge should need a bounded number of lookups");
});
