import { describe, expect, it } from "vitest";

import { prepareSummaryHtml } from "./summary-html";

describe("prepareSummaryHtml editorial structure", () => {
  it("maps legacy deep headings to safe markup and bounds accessible depth at six", () => {
    const prepared = prepareSummaryHtml(
      '<h5 onclick="bad()">First</h5><h6 aria-level="1"><strong>Nested</strong></h6>' +
        "<h2>Root</h2><h3>Part</h3><h4>A</h4><h5>B</h5><h6>C</h6>",
    );
    const document = new DOMParser().parseFromString(prepared.html, "text/html");
    const headings = Array.from(document.querySelectorAll("h2, h3, h4"));
    expect(headings.map((heading) => heading.getAttribute("aria-level"))).toEqual(["3", "4", "3", "4", "5", "6", "6"]);
    expect(headings[1].querySelector("strong")?.textContent).toBe("Nested");
    expect(prepared.html).not.toMatch(/<h[56]|onclick|bad/);
    expect(prepared.plainText).toContain("First\n\nNested\n\nRoot");
  });

  it("counts only visible safe headings and retains source levels and unique anchors", () => {
    const prepared = prepareSummaryHtml(
      '<h2> </h2><h4 aria-level="1" id="bad" onclick="bad()">Overview</h4>' +
        "<script>bad()</script><h4>Overview</h4><h2>Details</h2><h4><strong>Next</strong></h4>",
    );
    const document = new DOMParser().parseFromString(prepared.html, "text/html");
    const headings = Array.from(document.querySelectorAll("h2, h3, h4"));
    expect(headings.map((heading) => heading.getAttribute("aria-level"))).toEqual(["3", "3", "3", "4"]);
    expect(headings.map((heading) => heading.id)).toEqual(prepared.outline.map((heading) => heading.id));
    expect(prepared.outline.map((heading) => heading.level)).toEqual([4, 4, 2, 4]);
    expect(headings[1].id).toBe("summary-overview-2");
    expect(prepared.html).not.toMatch(/bad|script|onclick/);
    expect(prepared.plainText).toBe("Overview\n\nOverview\n\nDetails\n\nNext");
  });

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
