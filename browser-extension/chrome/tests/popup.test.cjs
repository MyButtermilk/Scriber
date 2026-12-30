const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");
const bridge = require("../shared.js");

const source = fs.readFileSync(path.join(__dirname, "../popup.js"), "utf8");
const url = "https://www.youtube.com/watch?v=abc_123-X9Z&private=hidden";

// Run the actual popup with inert anchors, Chrome APIs and a manual clock.
async function popup(query) {
  const view = { launches: 0, timers: [], title: {}, status: {} };
  view.start = {
    disabled: true,
    addEventListener(_name, callback) {
      this.click = callback;
    },
  };
  await vm.runInNewContext(source, {
    ScriberYoutubeBridge: bridge,
    document: {
      getElementById: (id) => view[id === "video-title" ? "title" : id],
      documentElement: { appendChild() {} },
      createElement: () => ({
        setAttribute() {},
        click: () => view.launches++,
        remove() {},
      }),
    },
    chrome: { tabs: { query }, permissions: { request: async () => false } },
    setTimeout: (callback) => view.timers.push(callback),
  });
  return view;
}

test("the popup allows another attempt after the handoff", async () => {
  const view = await popup(async () => [{ url, title: "Video - YouTube" }]);
  await view.start.click();
  assert.equal(view.start.disabled, true);
  view.timers.shift()();
  assert.equal(view.start.disabled, false);
  assert.equal(view.start.textContent, "Erneut versuchen");
  await view.start.click();
  assert.equal(view.launches, 2);
});

test("a failed tab read ends the loading state without technical details", async () => {
  const view = await popup(async () => {
    throw new Error(`Technical detail: ${url}`);
  });
  assert.match(view.title.textContent, /nicht gelesen/);
  assert.match(view.status.textContent, /neu/);
  assert.doesNotMatch(view.title.textContent + view.status.textContent, /Technical|https:/);
  assert.equal(view.start.disabled, true);
});
