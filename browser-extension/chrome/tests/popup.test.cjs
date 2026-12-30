const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");
const bridge = require("../shared.js");
const { permissions } = require("../session.js");

const source = fs.readFileSync(path.join(__dirname, "../popup.js"), "utf8");
const css = fs.readFileSync(path.join(__dirname, "../popup.css"), "utf8");
const videoId = "abc_123-X9Z";
const url = `https://www.youtube.com/watch?v=${videoId}&private=hidden`;
const failure = () => {
  throw new Error(`Technical detail: ${url} cookie=hidden`);
};

// Run the actual popup with inert anchors, Chrome APIs and a manual clock.
async function popup({
  query = async () => [{ url, title: "Ein Tag am See - YouTube" }],
  request = async () => false,
  sendMessage = async () => ({ connected: true }),
  buildDeepLink = bridge.buildDeepLink,
  launch,
} = {}) {
  const requests = [];
  const messages = [];
  const launches = [];
  const timers = [];
  const anchors = new Set();
  const title = { textContent: "Aktuelles Video wird geprüft …" };
  const status = {};
  const start = {
    disabled: true,
    addEventListener(name, callback) {
      if (name === "click") this.click = callback;
    },
  };
  await vm.runInNewContext(source, {
    ScriberYoutubeBridge: { ...bridge, buildDeepLink },
    document: {
      getElementById: (id) => ({ "video-title": title, status, start })[id],
      documentElement: { appendChild: (node) => anchors.add(node) },
      createElement: () => ({
        setAttribute() {},
        click() {
          launch?.();
          launches.push(this.href);
        },
        remove() {
          anchors.delete(this);
        },
      }),
    },
    chrome: {
      tabs: { query },
      permissions: {
        request(options) {
          requests.push(structuredClone(options));
          return request();
        },
      },
      runtime: {
        sendMessage(message) {
          messages.push(structuredClone(message));
          return sendMessage();
        },
      },
    },
    setTimeout: (callback, delay) => timers.push({ callback, delay }),
  });
  function cooldown() {
    assert.equal(timers.length, 1);
    const { callback, delay } = timers.shift();
    assert.ok(delay >= 1000 && delay <= 3200);
    callback();
    assert.equal(start.disabled, false);
    assert.match(start.textContent, /erneut/i);
  }
  return {
    title,
    status,
    start,
    requests,
    messages,
    launches,
    anchors,
    cooldown,
  };
}

test("the popup keeps long unbroken titles intact and allows wrapping", async () => {
  const title = "Schulungsreihe" + "Langtitel2026".repeat(6);
  const h = await popup({
    query: async () => [{ url, title: title + " - YouTube" }],
  });
  assert.equal(h.title.textContent, title);
  assert.match(css, /\.video-title\s*\{[^}]*overflow-wrap:\s*anywhere/);
});

test("popup status and keyboard focus meet contrast thresholds in both themes", () => {
  function luminance(hex) {
    const [r, g, b] = hex.match(/../g).map((pair) => {
      const value = Number.parseInt(pair, 16) / 255;
      return value <= 0.04045
        ? value / 12.92
        : ((value + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }
  const themes = css.split(/@media\s*\(prefers-color-scheme:\s*dark\)/);
  assert.equal(themes.length, 2);
  const [, focus] = css.match(/button:focus-visible\s*\{[^}]*outline:\s*\d+px solid #([\da-f]{6})/i);
  for (const theme of themes) {
    const [, bg] = theme.match(/body\s*\{[^}]*background:\s*#([\da-f]{6})/i);
    const [, fg] = theme.match(/\.status\s*\{[^}]*color:\s*#([\da-f]{6})/i);
    const a = luminance(bg) + 0.05;
    const b = luminance(fg) + 0.05;
    assert.ok(Math.max(a, b) / Math.min(a, b) >= 4.5);
    const ring = luminance(focus) + 0.05;
    assert.ok(Math.max(a, ring) / Math.min(a, ring) >= 3);
  }
});

test("empty or URL fallback titles reveal no tab address in the UI or link", async () => {
  for (const title of ["", url]) {
    const h = await popup({ query: async () => [{ url, title }] });
    assert.equal(h.title.textContent, "YouTube-Video");
    await h.start.click();
    assert.deepEqual(h.launches, [bridge.buildDeepLink({ videoId })]);
  }
});

test("tab read failure ends loading with safe instructions and no action", async () => {
  for (const query of [
    failure,
    async () => failure(),
    async () => [],
    async () => [{}],
  ]) {
    const h = await popup({ query });
    assert.match(h.title.textContent, /nicht gelesen/);
    assert.match(h.status.textContent, /erneut/);
    assert.doesNotMatch(
      h.title.textContent + h.status.textContent,
      /geprüft|Technical|https:|hidden/,
    );
    assert.equal(h.start.disabled, true);
    assert.equal(h.requests.length + h.messages.length + h.launches.length, 0);
  }
});

test("unsupported pages stay disabled and never display tab details", async () => {
  const h = await popup({
    query: async () => [{ url: "https://example.test/", title: "hidden" }],
  });
  assert.match(h.title.textContent, /Kein unterstütztes/);
  assert.equal(h.start.disabled, true);
  assert.equal(h.requests.length + h.messages.length + h.launches.length, 0);
});

test("popup guards permission and cooldown, then allows only a deliberate retry", async () => {
  const permission = Promise.withResolvers();
  const h = await popup({ request: () => permission.promise });
  assert.equal(h.title.textContent, "Ein Tag am See");
  assert.equal(h.start.disabled, false);
  assert.deepEqual(h.requests, []);
  const first = h.start.click();
  assert.equal(h.start.disabled, true);
  const duplicate = h.start.click();
  assert.deepEqual(h.requests, [permissions]);
  assert.deepEqual(h.launches, []);
  permission.resolve(true);
  await Promise.all([first, duplicate]);
  assert.deepEqual(h.messages, [{ type: "youtube-session", videoId }]);
  const link = bridge.buildDeepLink({ videoId, title: "Ein Tag am See" });
  assert.deepEqual(h.launches, [link]);
  assert.equal(h.anchors.size, 0);
  assert.equal(h.start.disabled, true);
  assert.match(h.status.textContent, /prüfen/i);
  assert.doesNotMatch(h.status.textContent, /übergeben|gestartet|hidden/);
  await h.start.click();
  h.cooldown();
  assert.deepEqual(h.launches, [link]);
  await h.start.click();
  assert.deepEqual(h.launches, [link, link]);
  assert.deepEqual(h.requests, [permissions, permissions]);
  assert.equal(h.start.disabled, true);
  h.cooldown();
});

for (const [name, request, sendMessage] of [
  ["denied", async () => false],
  ["rejected", async () => failure()],
  ["unavailable", failure],
  ["worker throws", async () => true, failure],
  ["worker rejects", async () => true, async () => failure()],
  ["worker pending", async () => true, () => new Promise(() => {})],
]) {
  test(`popup opens the ordinary video link with optional session ${name}`, async () => {
    const h = await popup({ request, sendMessage });
    await h.start.click();
    assert.deepEqual(h.requests, [permissions]);
    assert.equal(h.messages.length, sendMessage ? 1 : 0);
    assert.equal(h.launches.length, 1);
    assert.doesNotMatch(
      h.status.textContent + h.launches[0],
      /Technical|https:|hidden|cookie/,
    );
    h.cooldown();
    assert.equal(h.launches.length, 1);
  });
}

test("invalid link or failed protocol click is safe and recoverable", async () => {
  for (const options of [
    { buildDeepLink: () => null },
    { buildDeepLink: failure },
    { launch: failure },
  ]) {
    const h = await popup(options);
    await h.start.click();
    assert.equal(h.anchors.size, 0);
    assert.equal(h.launches.length, 0);
    if (options.buildDeepLink) assert.equal(h.requests.length, 0);
    assert.match(h.status.textContent, /installiert/);
    assert.doesNotMatch(h.status.textContent, /Technical|https:|hidden/);
    h.cooldown();
  }
});
