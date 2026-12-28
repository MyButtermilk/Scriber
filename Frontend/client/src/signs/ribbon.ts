import { delaySlot } from "./level";
import { sampleStrings } from "./path";
import type { Band, Field, Profile, Sign } from "./types";

/** Distance between two points along a ribbon in sign units. */
const STEP = 22;

/** The resting shape of one ribbon and everything about its motion that does
 * not change per frame. Angles are stored as sine and cosine, so a frame needs
 * four trigonometric calls and only additions and products per point. */
export interface Ribbon {
  band: Band;
  columns: number;
  /** Strings including both edges. */
  rows: number;
  /** Index of the first point in the state arrays. */
  start: number;
  /** Middle of the whole ribbon, from there to the first visible string, and
   * from one string to the next. Faces of one ribbon share their middle. */
  x: Float32Array;
  y: Float32Array;
  hx: Float32Array;
  hy: Float32Array;
  gx: Float32Array;
  gy: Float32Array;
  /** Normal of the ribbon, the direction in which a plucked string swings. */
  nx: Float32Array;
  ny: Float32Array;
  /** How far a string can give way there, from 0 at both ends to 1. The faces of
   * a folded ribbon meet at their ends, so these stay together. */
  give: Float32Array;
  /** The widest bend that the ribbon bears before it falls apart into single lines. */
  room: number;
  shade: Float32Array;
  /** Column indices between which one straight gradient is enough. */
  spans: number[];
  moving: boolean;
  others: boolean;
  dx: Float32Array;
  dy: Float32Array;
  lift: Float32Array;
  slim: Float32Array;
  full: Float32Array;
  sinA: Float32Array;
  cosA: Float32Array;
  sinB: Float32Array;
  cosB: Float32Array;
  slot: Uint8Array;
  /** Sine and cosine of the lead of each point over the middle of the ribbon. */
  turnSin: Float32Array;
  turnCos: Float32Array;
}

export interface SignGeometry {
  sign: Sign;
  /** Evenly spaced samples along each of the separate outer hairlines. */
  threads: Float32Array[];
  /** Share of the strings of the drawing. */
  density: number;
  ribbons: Ribbon[];
  points: number;
}

function valueAt(profile: number | Profile, t: number): number {
  if (typeof profile === "number") return profile;
  let i = 1;
  while (i < profile.length - 1 && profile[i][0] < t) i++;
  const [from, a] = profile[i - 1];
  const [to, b] = profile[i];
  const s = Math.min(1, Math.max(0, (t - from) / (to - from || 1)));
  return a + (b - a) * s * s * (3 - 2 * s);
}

const cache = new WeakMap<Sign, Map<number, SignGeometry>>();

export function signGeometry(sign: Sign, density = 1): SignGeometry {
  const sizes = cache.get(sign) ?? new Map<number, SignGeometry>();
  cache.set(sign, sizes);
  let geometry = sizes.get(density);
  if (!geometry) {
    let points = 0;
    const ribbons = sign.art.bands.map((band) => {
      const ribbon = buildRibbon(band, sign, points, density);
      points += ribbon.rows * ribbon.columns;
      return ribbon;
    });
    const threads = sign.art.threads ? sampleStrings(sign.art.threads, undefined, 6) : [];
    geometry = { sign, density, ribbons, threads, points };
    sizes.set(density, geometry);
  }
  return geometry;
}

function buildRibbon(band: Band, sign: Sign, start: number, density: number): Ribbon {
  // The rigid yoke has a tight radius. Give its brass edges a finer contour
  // without changing the distance between the moving strings' control points.
  const [first, second] = band.edges
    ? pair(band)
    : [sampleStrings(band.center!, band.at, band.strings ? STEP : 6)[0], undefined];
  // A stretch of a longer line keeps the positions of the whole line, so that
  // width, light and folds of neighbouring faces stay aligned.
  const total = first.length / 2;
  const [begin, finish] = (band.range ?? [0, 1]).map((share) => Math.round(share * (total - 1)));
  const columns = finish - begin + 1;
  const rows = Math.round(band.strings * density) + 2;
  const spread = sign.motion?.spread ?? 0;
  const lane = () => new Float32Array(columns);
  const ribbon: Ribbon = {
    band,
    columns,
    rows,
    start,
    x: lane(),
    y: lane(),
    hx: lane(),
    hy: lane(),
    gx: lane(),
    gy: lane(),
    nx: lane(),
    ny: lane(),
    give: lane(),
    room: 0,
    shade: lane(),
    spans: [0],
    moving: false,
    others: sign.others !== undefined && band.part === sign.others,
    dx: lane(),
    dy: lane(),
    lift: lane(),
    slim: lane(),
    full: lane(),
    sinA: lane(),
    cosA: lane(),
    sinB: lane(),
    cosB: lane(),
    slot: new Uint8Array(columns),
    turnSin: new Float32Array(rows * columns),
    turnCos: new Float32Array(rows * columns),
  };
  const { x, y, hx, hy, gx, gy, nx, ny, give, shade, spans, turnSin, turnCos } = ribbon;
  // The last point of a closed line repeats its first one.
  const closed = Math.hypot(first[0] - first[total * 2 - 2], first[1] - first[total * 2 - 1]) < 1;
  const wrap = (k: number) => (closed ? (k + total - 1) % (total - 1) : Math.min(total - 1, Math.max(0, k)));
  for (let i = 0; i < columns; i++) {
    const k = wrap(begin + i) * 2;
    x[i] = second ? (first[k] + second[k]) / 2 : first[k];
    y[i] = second ? (first[k + 1] + second[k + 1]) / 2 : first[k + 1];
  }
  const middleX = second ? Float32Array.from(x) : first.filter((_, k) => k % 2 === 0);
  const middleY = second ? Float32Array.from(y) : first.filter((_, k) => k % 2 === 1);
  let turned = 0;
  let previous = 0;
  const field: Field = {
    dx: 0,
    dy: 0,
    lift: 0,
    ripple: 0,
    phase: 0,
    ripple2: 0,
    phase2: 0,
    slim: 0,
    full: 0,
    delay: 0,
  };
  const ends = Math.min(11, columns / 2.5);
  for (let i = 0; i < columns; i++) {
    const inwards = Math.min(1, Math.min(i, columns - 1 - i) / ends);
    give[i] = inwards * inwards * (3 - 2 * inwards);
    const k = wrap(begin + i);
    const before = wrap(begin + i - 1);
    const after = wrap(begin + i + 1);
    const alongX = middleX[after] - middleX[before];
    const alongY = middleY[after] - middleY[before];
    const length = Math.hypot(alongX, alongY) || 1;
    nx[i] = alongY / length;
    ny[i] = -alongX / length;
    const t = (begin + i) / (total - 1);
    let width = valueAt(band.width ?? 60, k / (total - 1));
    let top = 0;
    let bottom = 1;
    if (second) {
      hx[i] = (first[k * 2] - second[k * 2]) / 2;
      hy[i] = (first[k * 2 + 1] - second[k * 2 + 1]) / 2;
      width = 2 * Math.hypot(hx[i], hy[i]);
    } else {
      if (band.slice) {
        top = valueAt(band.slice[0], t);
        bottom = valueAt(band.slice[1], t);
      }
      hx[i] = nx[i] * width * (0.5 - top);
      hy[i] = ny[i] * width * (0.5 - top);
    }
    const share = (bottom - top) / (rows - 1);
    gx[i] = second ? (-2 * hx[i]) / (rows - 1) : -nx[i] * width * share;
    gy[i] = second ? (-2 * hy[i]) / (rows - 1) : -ny[i] * width * share;
    ribbon.room += (0.65 * width * (bottom - top)) / columns;
    // The strings of a narrow stretch move as one.
    const lead = spread * Math.min(1, width / 80);
    for (let row = 0; row < rows; row++) {
      turnSin[row * columns + i] = Math.sin(lead * (top + row * share - 0.5));
      turnCos[row * columns + i] = Math.cos(lead * (top + row * share - 0.5));
    }
    // Light from the upper left: flat stretches shine, steep ones turn away.
    const angle = Math.atan2(alongY, alongX);
    shade[i] = band.shade
      ? valueAt(band.shade, t)
      : 0.5 + 0.3 * Math.cos(2 * angle + 0.5) - 0.14 * Math.sign(y[i] - 512) * Math.min(1, Math.abs(y[i] - 512) / 300);

    const turn = i ? Math.abs(Math.atan2(Math.sin(angle - previous), Math.cos(angle - previous))) : 0;
    previous = angle;
    turned += turn;
    const from = spans[spans.length - 1];
    if (i > from && (turned > 0.55 || (band.strings && i - from > 9) || i === columns - 1)) {
      spans.push(i);
      turned = 0;
    }

    field.lift = field.ripple = field.ripple2 = field.slim = field.full = field.delay = 0;
    if (!sign.motion?.at(x[i], y[i], band, field)) continue;
    ribbon.moving = true;
    ribbon.dx[i] = field.dx;
    ribbon.dy[i] = field.dy;
    ribbon.lift[i] = field.lift;
    ribbon.slim[i] = field.slim;
    ribbon.full[i] = field.full;
    ribbon.sinA[i] = field.ripple * Math.sin(field.phase);
    ribbon.cosA[i] = field.ripple * Math.cos(field.phase);
    ribbon.sinB[i] = field.ripple2 * Math.sin(field.phase2);
    ribbon.cosB[i] = field.ripple2 * Math.cos(field.phase2);
    ribbon.slot[i] = delaySlot(field.delay);
  }
  ribbon.room = Math.max(12, Math.min(ribbon.room, columns * STEP * 0.11));
  return ribbon;
}

/** Two edges drawn by hand share the number of points of the longer one. */
function pair(band: Band) {
  const [a, b] = band.edges!;
  const first = sampleStrings(a, band.at, STEP)[0];
  const second = sampleStrings(b, band.at, STEP)[0];
  const count = Math.max(first.length, second.length) / 2;
  return [
    first.length / 2 === count ? first : sampleStrings(a, band.at, STEP, count - 1)[0],
    second.length / 2 === count ? second : sampleStrings(b, band.at, STEP, count - 1)[0],
  ] as const;
}
