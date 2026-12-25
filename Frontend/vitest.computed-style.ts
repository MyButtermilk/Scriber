// jsdom matches its whole default stylesheet against an element again after
// every DOM change. Role queries ask for the display and visibility of most
// elements each time, which cost about a sixth of the suite. Without page
// styles both follow from the tag and a few attributes, so ask jsdom once per
// combination. Everything else still reaches jsdom's own implementation.
const displays = new Map<string, string>();
const defaultStyleAttributes = ["hidden", "open", "popover", "type"];
const collapsible = new Set(["COL", "COLGROUP", "THEAD", "TBODY", "TFOOT", "TR"]);

function defaultDisplay(element: Element, realStyle: () => CSSStyleDeclaration): string {
  // `details > summary:first-of-type` depends on the neighbours, a shown
  // popover on state that no attribute reflects.
  if (element.tagName === "SUMMARY" || element.hasAttribute("popover") || element.hasAttribute("style")) {
    return realStyle().display;
  }
  let key = `${element.namespaceURI} ${element.tagName}`;
  for (const name of defaultStyleAttributes) key += `|${element.getAttribute(name) ?? "\0"}`;
  let display = displays.get(key);
  if (display === undefined) {
    display = realStyle().display;
    displays.set(key, display);
  }
  return display;
}

function visibility(element: Element, realStyle: () => CSSStyleDeclaration): string {
  for (let current: Element | null = element; current; current = current.parentElement) {
    if (current.hasAttribute("style") || (collapsible.has(current.tagName) && current.hasAttribute("hidden"))) {
      return realStyle().visibility;
    }
  }
  return "visible";
}

/** Returns the implementation it replaces. */
export function installFastComputedStyle(target: Window & typeof globalThis): typeof target.getComputedStyle {
  const original = target.getComputedStyle;
  target.getComputedStyle = (element, pseudoElement) => {
    if (pseudoElement || !(element instanceof target.Element) || target.document.styleSheets.length > 0) {
      return original.call(target, element, pseudoElement);
    }
    let real: CSSStyleDeclaration | undefined;
    const realStyle = () => (real ??= original.call(target, element));
    return new Proxy({} as CSSStyleDeclaration, {
      get(_target, property) {
        if (property === "display") return defaultDisplay(element, realStyle);
        if (property === "visibility") return visibility(element, realStyle);
        if (property === "getPropertyValue") {
          return (name: string) => {
            if (name === "display") return defaultDisplay(element, realStyle);
            if (name === "visibility") return visibility(element, realStyle);
            return realStyle().getPropertyValue(name);
          };
        }
        const value = Reflect.get(realStyle(), property);
        return typeof value === "function" ? value.bind(realStyle()) : value;
      },
      has: (_target, property) => property in realStyle(),
    });
  };
  return original;
}
