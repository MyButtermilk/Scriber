import { expect, it } from "vitest";
import { installFastComputedStyle } from "../../../vitest.computed-style";

const tags = "a button col dialog details div embed input li noscript script span summary tbody td tr".split(" ");
const parents = [
  "<div>",
  "<div hidden>",
  '<div style="visibility:hidden">',
  '<div style="display:none">',
  "<tr hidden>",
];
const attributes = [
  "",
  "hidden",
  'hidden="until-found"',
  "open",
  "popover",
  'type="hidden"',
  'style="display:none"',
  'style="visibility:hidden"',
  'hidden style="display:block"',
];

/** The setup answers display and visibility without jsdom; role queries rely on both. */
it("reports the same display and visibility as jsdom itself", () => {
  const differences: string[] = [];
  const iframe = document.body.appendChild(document.createElement("iframe"));
  const frame = iframe.contentWindow as Window & typeof globalThis;
  const real = installFastComputedStyle(frame);
  const compare = (element: Element, label: string) => {
    const expected = real.call(frame, element);
    const actual = frame.getComputedStyle(element);
    for (const name of ["display", "visibility"] as const) {
      if (actual[name] !== expected[name] || actual.getPropertyValue(name) !== expected[name]) {
        differences.push(`${label} ${name}: ${actual[name]} instead of ${expected[name]}`);
      }
    }
  };
  const page = frame.document;
  for (const opening of parents) {
    const template = page.createElement("template");
    template.innerHTML = opening;
    const parent = page.body.appendChild(template.content.firstElementChild!);
    for (const tag of tags) {
      for (const attribute of attributes) {
        template.innerHTML = `<${tag} ${attribute}>`;
        const element = parent.appendChild(template.content.firstElementChild!);
        compare(element, `${opening} ${tag} ${attribute}`);
        element.remove();
      }
    }
  }
  const button = page.body.appendChild(page.createElement("button"));
  button.className = "gone";
  page.head.append(Object.assign(page.createElement("style"), { textContent: ".gone { display: none }" }));
  compare(button, "page style");
  expect(frame.getComputedStyle(button).display).toBe("none");
  expect(differences).toEqual([]);
});
