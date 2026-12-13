/** Choose a stable local illustration even when a feed supplies no cover. */
export function mediaSeed(label: string) {
  let hash = 2166136261;
  for (const character of label) hash = Math.imul(hash ^ character.charCodeAt(0), 16777619);
  return (hash ^ (hash >>> 16)) >>> 0;
}
