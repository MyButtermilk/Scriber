import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";

/** Removes balanced `:has(...)` arguments and marks where each one ended. */
function afterHas(selector: string): string | null {
  const start = selector.indexOf(":has(");
  if (start < 0) return null;
  let depth = 0;
  for (let index = start + 4; index < selector.length; index += 1) {
    if (selector[index] === "(") depth += 1;
    else if (selector[index] === ")" && --depth === 0) return selector.slice(index + 1);
  }
  return null;
}

/** A descendant such as `> div` with no class, id or attribute to narrow it. */
function hasGenericDescendant(selector: string): boolean {
  const rest = afterHas(selector);
  if (rest === null) return false;
  return /(?:^|[\s>+~])(?:div|span|p|\*)(?![\w-])(?![^\s>+~]*[.#[])/.test(rest) || hasGenericDescendant(rest);
}

test("recognizes selectors that would restyle every generic element", () => {
  assert.equal(hasGenericDescendant(".viewport:has(~ .bar) > div::after"), true);
  assert.equal(hasGenericDescendant(".viewport:has(> .a:not([hidden])) span"), true);
  assert.equal(hasGenericDescendant(".viewport:has(~ .bar) > .content::after"), false);
  assert.equal(hasGenericDescendant(".viewport > div:has(> .page)"), false);
  assert.equal(hasGenericDescendant(".viewport:has(div) .panel"), false);
});

// Chromium reacts to a change inside the `:has()` anchor by restyling all
// descendants that match the rest of the selector. With a bare `div` there,
// one key press in transcript search restyled several thousand transcript rows.
test("no :has() rule targets all generic descendants of its anchor", () => {
  const root = path.resolve(import.meta.dirname, "..");
  const files = readdirSync(root, { recursive: true, encoding: "utf-8" }).filter((file) => file.endsWith(".css"));
  assert.ok(files.length > 10);
  const offenders: string[] = [];
  for (const file of files) {
    const css = readFileSync(path.join(root, file), "utf-8").replace(/\/\*[\s\S]*?\*\//g, "");
    for (const [, prelude] of css.matchAll(/([^{}]*)\{/g)) {
      if (!prelude.includes(":has(")) continue;
      const selector = prelude.split(";").at(-1)!.replace(/\s+/g, " ").trim();
      if (hasGenericDescendant(selector)) offenders.push(`${file}: ${selector}`);
    }
  }
  assert.deepEqual(offenders, []);
});
