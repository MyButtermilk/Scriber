import { describe, expect, it } from "vitest";

import { prepareSummaryHtml } from "./summary-html";

describe("prepareSummaryHtml editorial structure", () => {
  it("replaces model-supplied classes with app-owned overview and compact takeaway hooks", () => {
    const prepared = prepareSummaryHtml(`
      <section class="model-card">
        <h2>Project status</h2>
        <p>The delivery plan is ready for review.</p>
        <ul class="forced-grid">
          <li><strong>Scope:</strong> The first release stays focused.</li>
          <li><strong>Timing:</strong> Review starts on Thursday.</li>
          <li><strong>Owner:</strong> The product team coordinates delivery.</li>
          <li><strong>Risk:</strong> One external dependency remains.</li>
        </ul>
      </section>
      <section><h2>Background</h2><p>Supporting context follows.</p></section>
    `);

    const document = new DOMParser().parseFromString(prepared.html, "text/html");
    const overview = document.querySelector(":scope section:first-of-type");
    const takeaways = overview?.querySelector(":scope > ul");

    expect(overview?.classList.contains("summary-overview")).toBe(true);
    expect(overview?.classList.contains("model-card")).toBe(false);
    expect(takeaways?.classList.contains("summary-snapshot")).toBe(true);
    expect(takeaways?.classList.contains("summary-snapshot--takeaways")).toBe(true);
    expect(takeaways?.classList.contains("is-compact")).toBe(true);
    expect(takeaways?.classList.contains("forced-grid")).toBe(false);
  });
});
