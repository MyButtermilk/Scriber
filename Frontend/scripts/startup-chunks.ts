type OutputChunk = {
  fileName: string;
  imports: readonly string[];
};

/**
 * Validate the emitted static import graph once and return the closure of any
 * window's entries. Lazy imports do not block a frame and can safely point back
 * to shared code. Cyclic static chunks can run before their exports are ready.
 */
export function staticChunkGraph<T extends OutputChunk>(chunks: readonly T[]) {
  const byName = new Map(chunks.map((chunk) => [chunk.fileName, chunk]));
  const checked = new Set<T>();
  const visiting = new Set<T>();
  const visit = (chunk: T) => {
    if (checked.has(chunk)) return;
    if (visiting.has(chunk)) {
      const path = [...visiting];
      const cycle = [...path.slice(path.indexOf(chunk)), chunk].map((item) => item.fileName);
      throw new Error("Circular static chunk imports: " + cycle.join(" -> "));
    }
    visiting.add(chunk);
    for (const name of chunk.imports) {
      const imported = byName.get(name);
      if (imported) visit(imported);
    }
    visiting.delete(chunk);
    checked.add(chunk);
  };
  chunks.forEach(visit);

  return (entries: Iterable<T>) => {
    const reachable = new Set(entries);
    for (const file of reachable) {
      for (const name of file.imports) {
        const imported = byName.get(name);
        if (imported) reachable.add(imported);
      }
    }
    return [...reachable];
  };
}
