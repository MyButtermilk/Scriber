import type { Band, Profile } from "./types";

// Small helpers for the drawings of the signs.
const n = (value: number) => Math.round(value * 10) / 10;

/** An arc around x and y, angles in degrees, clockwise from three o'clock. */
export function arc(x: number, y: number, radius: number, from: number, to: number) {
  const at = (degrees: number) => {
    const angle = (degrees * Math.PI) / 180;
    return `${n(x + radius * Math.cos(angle))} ${n(y + radius * Math.sin(angle))}`;
  };
  const steps = Math.max(1, Math.ceil(Math.abs(to - from) / 120));
  let d = `M${at(from)}`;
  for (let i = 1; i <= steps; i++)
    d += `A${radius} ${radius} 0 0 ${to > from ? 1 : 0} ${at(from + ((to - from) * i) / steps)}`;
  return d;
}

/** A closed frame with round corners that starts in the middle of its upper edge. */
export function frame(x: number, y: number, halfWidth: number, halfHeight: number, r: number) {
  const [l, right, t, b] = [x - halfWidth, x + halfWidth, y - halfHeight, y + halfHeight];
  return (
    `M${x} ${t}H${right - r}A${r} ${r} 0 0 1 ${right} ${t + r}V${b - r}A${r} ${r} 0 0 1 ${right - r} ${b}` +
    `H${l + r}A${r} ${r} 0 0 1 ${l} ${b - r}V${t + r}A${r} ${r} 0 0 1 ${l + r} ${t}H${x}`
  );
}

type Fold = readonly [from: number, to: number];
type Edge = [at: number, across: number][];

interface Face extends Pick<Band, "ink" | "shade" | "light" | "part"> {
  /** Where this face turns away. It lies on top there and uncovers the next one. */
  fold?: Fold;
  /** The fold runs from the second edge to the first. */
  flip?: boolean;
}

/** An uncovered face starts this much below the one that turns away. */
const TUCK = 0.12;

const slice = (first: Profile, second: Profile): readonly [Profile, Profile] => [
  first.length
    ? first
    : [
        [0, 0],
        [1, 0],
      ],
  second.length
    ? second
    : [
        [0, 1],
        [1, 1],
      ],
];

/** One ribbon that turns over. Its faces are listed from the start to the end
 * of the line and returned from the lowest to the uppermost. */
export function twist(ribbon: Pick<Band, "center" | "width" | "strings" | "at">, faces: readonly Face[]): Band[] {
  return faces
    .map(({ fold, flip, ...face }, index): Band => {
      const first: Edge = [];
      const second: Edge = [];
      const above = faces[index - 1];
      if (above) {
        const [from, to] = above.fold!;
        if (above.flip) first.push([from, 1 - TUCK], [to, 0]);
        else second.push([from, TUCK], [to, 1]);
      }
      if (fold) {
        if (flip) second.push([fold[0], 1], [fold[1], 0]);
        else first.push([fold[0], 0], [fold[1], 1]);
      }
      return {
        ...ribbon,
        ...face,
        range: [above ? above.fold![0] : 0, fold ? fold[1] : 1],
        slice: slice(first, second),
      };
    })
    .reverse();
}

/** A closed ribbon that shows its front between two folds and its back for the
 * rest of the way. The back runs past the start of the line, so the loop has no
 * seam; its shade continues beyond 1 in the same way. */
export function coil(
  ribbon: Pick<Band, "center" | "width" | "strings">,
  { opens, fold, flip, ...front }: Face & { opens: Fold; fold: Fold },
  back: Face,
): Band[] {
  const [near, far] = flip ? [0, 1] : [1, 0];
  const tuck = flip ? 1 - TUCK : TUCK;
  const frontEdge: Edge = [
    [opens[0], near],
    [opens[1], far],
    [fold[0], far],
    [fold[1], near],
  ];
  const backEdge: Edge = [
    [fold[0], tuck],
    [fold[1], near],
    [1 + opens[0], near],
    [1 + opens[1], tuck],
  ];
  return [
    {
      ...ribbon,
      ...back,
      range: [fold[0], 1 + opens[1]],
      slice: flip ? slice(backEdge, []) : slice([], backEdge),
    },
    {
      ...ribbon,
      ...front,
      range: [opens[0], fold[1]],
      slice: flip ? slice([], frontEdge) : slice(frontEdge, []),
    },
  ];
}

/** A closed ellipse that starts at its top. */
export function ellipse(x: number, y: number, rx: number, ry: number): string {
  const kx = rx * 0.5523;
  const ky = ry * 0.5523;
  return (
    `M${x} ${y - ry}C${x + kx} ${y - ry} ${x + rx} ${y - ky} ${x + rx} ${y}` +
    `C${x + rx} ${y + ky} ${x + kx} ${y + ry} ${x} ${y + ry}` +
    `C${x - kx} ${y + ry} ${x - rx} ${y + ky} ${x - rx} ${y}` +
    `C${x - rx} ${y - ky} ${x - kx} ${y - ry} ${x} ${y - ry}`
  );
}
