import type { Matrix } from "./types";

const TOKENS = /[A-Za-z]|-?(?:\d+\.?\d*|\.\d+)/g;

/** Sample an SVG path at even steps without a DOM. Each subpath becomes one
 * line of alternating x and y values, with a fixed number of steps on request. Supports the absolute commands used by
 * the signs: M, L, H, V, C, S, A and Z. */
export function sampleStrings(d: string, at: Matrix | undefined, step: number, points?: number): Float32Array[] {
  const tokens = d.match(TOKENS) ?? [];
  const strings: Float32Array[] = [];
  let run: number[] = [];
  let i = 0;
  let command = "";
  let x = 0;
  let y = 0;
  let startX = 0;
  let startY = 0;
  let controlX = 0;
  let controlY = 0;

  const number = () => Number(tokens[i++]);
  const flush = () => {
    if (run.length > 2) strings.push(resample(run, step, at, points));
    run = [];
  };
  const line = (toX: number, toY: number) => {
    run.push(toX, toY);
    x = toX;
    y = toY;
  };
  const cubic = (x1: number, y1: number, x2: number, y2: number, toX: number, toY: number) => {
    const length = Math.hypot(x1 - x, y1 - y) + Math.hypot(x2 - x1, y2 - y1) + Math.hypot(toX - x2, toY - y2);
    const count = Math.max(4, Math.ceil(length / 6));
    for (let k = 1; k <= count; k++) {
      const t = k / count;
      const s = 1 - t;
      const a = s * s * s;
      const b = 3 * s * s * t;
      const c = 3 * s * t * t;
      const e = t * t * t;
      run.push(a * x + b * x1 + c * x2 + e * toX, a * y + b * y1 + c * y2 + e * toY);
    }
    controlX = x2;
    controlY = y2;
    x = toX;
    y = toY;
  };

  while (i < tokens.length) {
    if (/[A-Za-z]/.test(tokens[i])) command = tokens[i++];
    switch (command) {
      case "M":
        flush();
        x = startX = number();
        y = startY = number();
        run.push(x, y);
        command = "L";
        break;
      case "L":
        line(number(), number());
        break;
      case "H":
        line(number(), y);
        break;
      case "V":
        line(x, number());
        break;
      case "C":
        cubic(number(), number(), number(), number(), number(), number());
        break;
      case "S":
        cubic(2 * x - controlX, 2 * y - controlY, number(), number(), number(), number());
        break;
      case "A": {
        const radius = number();
        i += 2; // every arc in the signs is circular, so ry and the rotation repeat nothing
        const large = number() === 1;
        const sweep = number() === 1;
        arc(run, x, y, radius, large, sweep, (x = number()), (y = number()));
        break;
      }
      case "Z":
        line(startX, startY);
        break;
      default:
        throw new Error(`Unsupported path command "${command}".`);
    }
    if (command !== "C" && command !== "S") {
      controlX = x;
      controlY = y;
    }
  }
  flush();
  return strings;
}

function arc(
  run: number[],
  fromX: number,
  fromY: number,
  size: number,
  large: boolean,
  sweep: boolean,
  toX: number,
  toY: number,
) {
  const halfX = (fromX - toX) / 2;
  const halfY = (fromY - toY) / 2;
  const half = Math.hypot(halfX, halfY);
  const radius = Math.max(size, half);
  const height = Math.sqrt(Math.max(0, radius * radius - half * half)) / (half || 1);
  const side = large === sweep ? -1 : 1;
  const centerX = (fromX + toX) / 2 + side * height * halfY;
  const centerY = (fromY + toY) / 2 - side * height * halfX;
  const from = Math.atan2(fromY - centerY, fromX - centerX);
  let turn = Math.atan2(toY - centerY, toX - centerX) - from;
  if (sweep && turn < 0) turn += Math.PI * 2;
  if (!sweep && turn > 0) turn -= Math.PI * 2;
  const count = Math.max(2, Math.ceil(Math.abs(turn) * Math.max(4, Math.sqrt(radius))));
  for (let k = 1; k < count; k++) {
    const angle = from + (turn * k) / count;
    run.push(centerX + radius * Math.cos(angle), centerY + radius * Math.sin(angle));
  }
  run.push(toX, toY);
}

function resample(run: number[], step: number, at: Matrix | undefined, points?: number): Float32Array {
  let length = 0;
  for (let k = 2; k < run.length; k += 2) length += Math.hypot(run[k] - run[k - 2], run[k + 1] - run[k - 1]);
  const count = points ?? Math.max(2, Math.ceil(length / step));
  const out = new Float32Array((count + 1) * 2);
  const [a, b, c, d, e, f] = at ?? [1, 0, 0, 1, 0, 0];
  let segment = 2;
  let passed = 0;
  let size = Math.hypot(run[2] - run[0], run[3] - run[1]);
  for (let k = 0; k <= count; k++) {
    const target = (length * k) / count;
    while (segment < run.length - 2 && passed + size < target) {
      passed += size;
      segment += 2;
      size = Math.hypot(run[segment] - run[segment - 2], run[segment + 1] - run[segment - 1]);
    }
    const t = size ? Math.min(1, (target - passed) / size) : 1;
    const x = run[segment - 2] + (run[segment] - run[segment - 2]) * t;
    const y = run[segment - 1] + (run[segment + 1] - run[segment - 1]) * t;
    out[k * 2] = a * x + c * y + e;
    out[k * 2 + 1] = b * x + d * y + f;
  }
  return out;
}
