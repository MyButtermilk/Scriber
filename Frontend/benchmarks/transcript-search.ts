import assert from "node:assert/strict";
import { performance } from "node:perf_hooks";
import { findPreparedTranscriptMatches, prepareTranscriptSearchIndex } from "../client/src/lib/transcript-content";

const examples = [
  "Über die Brücke geht es zum Büro. Um neun beginnt die Besprechung.",
  "Please confirm the new delivery date and send the report to the team.",
  "Für September wurde die Änderung bereits im letzten Gespräch bestätigt.",
  "Die Straße ist für große Fahrzeuge gesperrt. Die Umleitung führt nach Süden.",
  "Mu\u0308ller verteilt die Unterlagen. Anschließend stimmen wir über die nächsten Schritte ab.",
  "Die Lieferung ist unterwegs 🚲. Der nächste Termin steht noch nicht fest.",
];
const blocks = Array.from({ length: 12_000 }, (_, i) => ({ text: examples[i % examples.length] }));
const queries = ["uber", "delivery", "bestatigt", "strasse", "müller", "🚲"];
const builds: number[] = [];
const searches: number[] = [];
let offsetEntries = 0;
for (let run = 0; run < 6; run++) {
  const start = performance.now();
  const index = prepareTranscriptSearchIndex(blocks);
  const indexed = performance.now();
  const results = queries.map((query) => findPreparedTranscriptMatches(index, query));
  const finished = performance.now();
  assert.deepEqual(
    results.map((matches) => matches.length),
    [4000, 2000, 2000, 2000, 2000, 2000],
  );
  const first = results[3][0];
  assert.equal(blocks[first.blockIndex].text.slice(first.start, first.end), "Straße");
  offsetEntries = index.reduce((total, item) => total + (item.starts?.length ?? 0) + (item.ends?.length ?? 0), 0);
  if (run > 0) {
    builds.push(indexed - start);
    searches.push(finished - indexed);
  }
}
function median(values: number[]) {
  return values.sort((a, b) => a - b)[Math.floor(values.length / 2)];
}
console.log(
  JSON.stringify({
    node: process.version,
    blocks: blocks.length,
    queries: queries.length,
    buildMs: median(builds),
    searchMs: median(searches),
    offsetEntries,
  }),
);
