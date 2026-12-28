/** Paints the day and night switch: a lit moon that rolls in front of the sun. */

export type EclipseView = {
  /** Moon position. 0 uncovers the sun, 1 covers it. */
  position: number;
  /** Daylight on the page and the moon, from 0 to 1. */
  day: number;
  /** Colour of the sun, from a deep orange sunrise (0) to white gold (1). */
  heat: number;
  /** Light around the covered sun, from 0 to 1. */
  corona: number;
  /** Last ray beside the moon just before totality, from 0 to 1. */
  flare: number;
};

/** The light around the moon once the eye is used to the dark. */
export const REST_CORONA = 0.4;

export const restingView = (theme: "dark" | "light"): EclipseView =>
  theme === "dark"
    ? { position: 1, day: 0, heat: 0, corona: REST_CORONA, flare: 0 }
    : { position: 0, day: 1, heat: 1, corona: 0, flare: 0 };

export type Rgb = readonly [number, number, number];
type Ramp = readonly (readonly [number, Rgb])[];

/** Light that spills past the track, as a share of its height. */
export const GLOW_BLEED = 0.8;

export const clamp = (value: number, low = 0, high = 1) => Math.min(high, Math.max(low, value));
export const smoothstep = (from: number, to: number, value: number) => {
  const t = clamp((value - from) / (to - from));
  return t * t * (3 - 2 * t);
};
const mix = (from: number, to: number, share: number) => from + (to - from) * share;

export function ramp(stops: Ramp, value: number): Rgb {
  let previous = stops[0]!;
  for (const stop of stops) {
    if (value <= stop[0]) {
      const share = stop[0] === previous[0] ? 1 : clamp((value - previous[0]) / (stop[0] - previous[0]));
      return [0, 1, 2].map((i) => mix(previous[1][i]!, stop[1][i]!, share)) as unknown as Rgb;
    }
    previous = stop;
  }
  return previous[1];
}
export const rgba = ([r, g, b]: Rgb, alpha = 1) =>
  `rgba(${Math.round(r)},${Math.round(g)},${Math.round(b)},${alpha.toFixed(3)})`;

/** Repeatable noise, so the moon keeps the same face. */
export function seededRandom(seed: number) {
  let state = seed;
  return () => {
    state = (state + 0x6d2b79f5) | 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const MAP_WIDTH = 256;
const MAP_HEIGHT = 128;
let moonMap: { shade: Float32Array; slopeX: Float32Array; slopeY: Float32Array } | undefined;

function buildMoonMap() {
  const random = seededRandom(20);
  const lattice = Float32Array.from({ length: 32 * 32 }, random);
  const noise = (x: number, y: number, period: number) => {
    const column = Math.floor(x);
    const row = Math.floor(y);
    const fx = x - column;
    const fy = y - row;
    const at = (cx: number, cy: number) => lattice[((cy & 31) << 5) | (((cx % period) + period) % period)]!;
    const sx = fx * fx * (3 - 2 * fx);
    const sy = fy * fy * (3 - 2 * fy);
    return mix(
      mix(at(column, row), at(column + 1, row), sx),
      mix(at(column, row + 1), at(column + 1, row + 1), sx),
      sy,
    );
  };

  const size = MAP_WIDTH * MAP_HEIGHT;
  const shade = new Float32Array(size);
  const height = new Float32Array(size);
  for (let y = 0; y < MAP_HEIGHT; y += 1) {
    for (let x = 0; x < MAP_WIDTH; x += 1) {
      let value = 0;
      for (let octave = 0, period = 7, weight = 0.55; octave < 4; octave += 1, period *= 2, weight *= 0.5) {
        value += weight * noise((x / MAP_WIDTH) * period, (y / MAP_HEIGHT) * period * 0.6 + octave * 9, period);
      }
      // Dark plains with a soft shore between brighter highlands.
      shade[y * MAP_WIDTH + x] = 0.7 + 0.27 * smoothstep(0.36, 0.62, value) + 0.14 * (value - 0.5);
    }
  }
  for (let crater = 0; crater < 64; crater += 1) {
    const longitude = random() * MAP_WIDTH;
    const latitude = MAP_HEIGHT * (0.14 + 0.72 * random());
    const radius = 1.7 + 4.4 * random() ** 4;
    const stretch = 1 / Math.max(0.35, Math.sin((latitude / MAP_HEIGHT) * Math.PI));
    const reach = Math.ceil(radius * 1.5);
    for (let dy = -reach; dy <= reach; dy += 1) {
      for (let dx = -Math.ceil(reach * stretch); dx <= reach * stretch; dx += 1) {
        const distance = Math.hypot(dx / stretch, dy) / radius;
        const row = Math.round(latitude + dy);
        if (distance > 1.5 || row < 0 || row >= MAP_HEIGHT) continue;
        const index = row * MAP_WIDTH + ((Math.round(longitude + dx) + MAP_WIDTH) % MAP_WIDTH);
        const bowl = distance < 1 ? distance * distance - 1 : 0;
        const rim = Math.exp(-(((distance - 1) / 0.22) ** 2));
        height[index]! += radius * (0.34 * bowl + 0.1 * rim);
        shade[index]! += 0.02 * rim + 0.09 * bowl;
      }
    }
  }
  const slopeX = new Float32Array(size);
  const slopeY = new Float32Array(size);
  for (let y = 0; y < MAP_HEIGHT; y += 1) {
    const above = Math.max(0, y - 1) * MAP_WIDTH;
    const below = Math.min(MAP_HEIGHT - 1, y + 1) * MAP_WIDTH;
    for (let x = 0; x < MAP_WIDTH; x += 1) {
      const row = y * MAP_WIDTH;
      slopeX[row + x] = height[row + ((x + 1) % MAP_WIDTH)]! - height[row + ((x + MAP_WIDTH - 1) % MAP_WIDTH)]!;
      slopeY[row + x] = height[below + x]! - height[above + x]!;
    }
  }
  return { shade, slopeX, slopeY };
}

const AMBIENT: Ramp = [
  [0, [27, 31, 42]],
  [0.12, [34, 40, 60]],
  [0.35, [84, 92, 124]],
  [0.65, [150, 156, 184]],
  [1, [190, 190, 197]],
];
const SUNLIGHT: Ramp = [
  [0, [150, 78, 34]],
  [0.3, [232, 168, 112]],
  [1, [255, 247, 234]],
];
const SUN_CORE: Ramp = [
  [0, [198, 98, 42]],
  [0.18, [226, 140, 62]],
  [0.45, [246, 188, 86]],
  [0.75, [252, 226, 134]],
  [1, [255, 253, 226]],
];
const SUN_EDGE: Ramp = [
  [0, [176, 82, 34]],
  [0.18, [212, 124, 52]],
  [0.45, [238, 172, 74]],
  [0.75, [248, 208, 100]],
  [1, [251, 232, 156]],
];

let sphere: HTMLCanvasElement | undefined;

/** Shades every pixel of the ball, so craters catch the light while it rolls. */
function paintMoon(context: CanvasRenderingContext2D, x: number, y: number, radius: number, view: EclipseView) {
  moonMap ??= buildMoonMap();
  sphere ??= document.createElement("canvas");
  const scale = context.getTransform().a;
  const size = Math.max(8, Math.ceil(radius * 2 * scale));
  if (sphere.width !== size) sphere.width = sphere.height = size;
  const target = sphere.getContext("2d");
  if (!target) return;
  const image = target.createImageData(size, size);
  const { data } = image;
  const { shade, slopeX, slopeY } = moonMap;
  // The sun moves behind the ball, which narrows the lit edge to a sliver.
  const terminator = mix(0.26, 1, view.position ** 0.62);
  const lightX = Math.sqrt(1 - terminator * terminator);
  const ambient = ramp(AMBIENT, view.day);
  const light = ramp(SUNLIGHT, view.heat);
  // Right after totality the eye has not adapted to the dark side yet.
  const adaptation = view.position > 0.9 ? mix(1, 0.32, clamp((view.corona - 0.4) / 0.6)) : 1;
  const roll = view.position * 2.5 - 0.35;
  const half = size / 2;
  for (let row = 0; row < size; row += 1) {
    const ny = (row + 0.5 - half) / half;
    for (let column = 0; column < size; column += 1) {
      const nx = (column + 0.5 - half) / half;
      const distance = Math.hypot(nx, ny);
      const coverage = clamp((1 - distance) * half + 0.5);
      if (!coverage) continue;
      const nz = Math.sqrt(Math.max(0, 1 - distance * distance));
      const longitude = Math.atan2(nx, nz) - roll;
      const u = ((((longitude / (2 * Math.PI)) % 1) + 1) % 1) * MAP_WIDTH;
      const v = Math.min(MAP_HEIGHT - 1, (Math.asin(clamp(ny, -1, 1)) / Math.PI + 0.5) * MAP_HEIGHT);
      const index = Math.floor(v) * MAP_WIDTH + (Math.floor(u) % MAP_WIDTH);
      const bumpX = slopeX[index]!;
      const bumpY = slopeY[index]!;
      const facing = nx * lightX - nz * terminator - bumpX * 0.16;
      const lit = smoothstep(0, 0.42, facing);
      const relief = clamp(1 - bumpX * 0.1 - bumpY * 0.07, 0.55, 1.35);
      const limb = (0.7 + 0.3 * nz) * (1 - 0.1 * ny) * relief * adaptation;
      const albedo = shade[index]!;
      const at = (row * size + column) * 4;
      for (let channel = 0; channel < 3; channel += 1) {
        data[at + channel] = albedo * (ambient[channel]! * limb + light[channel]! * lit * 0.56);
      }
      data[at + 3] = coverage * 255;
    }
  }
  target.putImageData(image, 0, 0);
  context.drawImage(sphere, x - radius, y - radius, radius * 2, radius * 2);
}

function disc(context: CanvasRenderingContext2D, x: number, y: number, radius: number) {
  context.beginPath();
  context.arc(x, y, radius, 0, Math.PI * 2);
  context.fill();
}

export type EclipseTrack = { x: number; y: number; width: number; height: number };

/** `sparks` paint above the sun and behind the moon. */
export function paintEclipse(
  context: CanvasRenderingContext2D,
  { x, y, width, height }: EclipseTrack,
  view: EclipseView,
  sparks?: () => void,
) {
  const { day, position } = view;
  const middle = y + height / 2;
  const sunX = x + width - height / 2;
  const sunRadius = height * 0.415;
  const moonRadius = height * 0.44;
  const moonX = x + height / 2 + position * (width - height);
  const open = 1 - smoothstep(0.72, 1, position);
  const core = ramp(SUN_CORE, view.heat);
  const reach = height * (0.5 + GLOW_BLEED);

  // Sunlight on the surrounding surface.
  const halo = context.createRadialGradient(sunX, middle, sunRadius * 0.9, sunX, middle, reach);
  const spill = view.heat > 0.6 ? ([255, 240, 196] as const) : core;
  halo.addColorStop(0, rgba(spill, 0.75 * open));
  halo.addColorStop(0.35, rgba(spill, 0.3 * open));
  halo.addColorStop(1, rgba(spill, 0));
  context.fillStyle = halo;
  context.fillRect(sunX - reach, middle - reach, reach * 2, reach * 2);

  // The groove: shaded where the rim blocks the light, bright on the far side.
  context.save();
  context.beginPath();
  context.roundRect(x, y, width, height, height / 2);
  const floor = context.createLinearGradient(x, 0, x + width, 0);
  floor.addColorStop(0, rgba([mix(3, 226, day), mix(5, 227, day), mix(10, 230, day)], mix(0.5, 0.75, day)));
  floor.addColorStop(1, rgba([mix(4, 255, day), mix(6, 247, day), mix(12, 236, day)], mix(0.42, 0.85, day)));
  context.fillStyle = floor;
  context.fill();
  context.clip();
  for (const [shiftX, shiftY, blur, color] of [
    [0.03, 0.045, 0.11, rgba([mix(0, 96, day), mix(0, 82, day), mix(4, 80, day)], mix(0.75, 0.36, day))],
    [-0.02, -0.035, 0.05, rgba([mix(120, 255, day), mix(140, 255, day), mix(170, 255, day)], mix(0.12, 0.95, day))],
  ] as const) {
    // Only the shadow of this outer frame falls into the groove.
    const scale = context.getTransform().a;
    context.shadowColor = color;
    context.shadowBlur = blur * height * scale;
    context.shadowOffsetX = shiftX * height * scale;
    context.shadowOffsetY = shiftY * height * scale;
    context.fillStyle = "#000";
    context.beginPath();
    context.rect(x - height, y - height, width + height * 2, height * 3);
    context.roundRect(x, y, width, height, height / 2);
    context.fill("evenodd");
  }
  context.restore();

  const sun = context.createRadialGradient(sunX, middle, 0, sunX, middle, sunRadius);
  const edge = ramp(SUN_EDGE, view.heat);
  sun.addColorStop(0, rgba(core));
  sun.addColorStop(0.55, rgba(core));
  sun.addColorStop(0.93, rgba([0, 1, 2].map((i) => mix(core[i]!, edge[i]!, 0.6)) as unknown as Rgb));
  sun.addColorStop(1, rgba(edge));
  context.fillStyle = sun;
  disc(context, sunX, middle, sunRadius);

  const covered = smoothstep(0.93, 1, position);
  if (covered) {
    const glow = view.corona * covered;
    const corona = context.createRadialGradient(moonX, middle, moonRadius * 0.94, moonX, middle, reach);
    corona.addColorStop(0, rgba([252, 250, 246], glow));
    corona.addColorStop(0.07, rgba([240, 238, 234], 0.62 * glow));
    corona.addColorStop(0.16, rgba([226, 226, 226], 0.26 * glow));
    corona.addColorStop(0.42, rgba([206, 208, 214], 0.07 * glow));
    corona.addColorStop(1, rgba([200, 206, 220], 0));
    context.fillStyle = corona;
    disc(context, moonX, middle, reach);
  }
  sparks?.();

  context.save();
  const scale = context.getTransform().a;
  context.shadowColor = rgba([40, 38, 44], 0.42 * day);
  context.shadowBlur = height * 0.16 * scale;
  context.shadowOffsetX = -height * 0.03 * scale;
  context.shadowOffsetY = height * 0.05 * scale;
  context.fillStyle = "#000";
  disc(context, moonX, middle, moonRadius - 0.5);
  context.restore();
  paintMoon(context, moonX, middle, moonRadius, view);

  if (covered) {
    context.strokeStyle = rgba([244, 239, 228], covered * mix(0.2, 0.9, view.corona));
    context.lineWidth = Math.max(0.8, height * 0.012);
    context.beginPath();
    context.arc(moonX, middle, moonRadius, 0, Math.PI * 2);
    context.stroke();
  }
  if (view.flare > 0.01) {
    const flareX = moonX + moonRadius * 0.99;
    const size = height * 0.8;
    const flare = context.createRadialGradient(flareX, middle, 0, flareX, middle, size);
    flare.addColorStop(0, rgba([255, 255, 250], view.flare));
    flare.addColorStop(0.05, rgba([255, 250, 232], 0.95 * view.flare));
    flare.addColorStop(0.13, rgba([255, 226, 170], 0.42 * view.flare));
    flare.addColorStop(0.4, rgba([226, 142, 84], 0.2 * view.flare));
    flare.addColorStop(1, rgba([255, 170, 100], 0));
    context.fillStyle = flare;
    disc(context, flareX, middle, size);
  }
}

/** Paints the switch on its own canvas, which leaves room for the glow. */
export function paintSwitch(canvas: HTMLCanvasElement, view: EclipseView) {
  const { width, height } = canvas.parentElement!.getBoundingClientRect();
  const context = height ? canvas.getContext("2d") : null;
  if (!context) return;
  const ratio = window.devicePixelRatio || 1;
  const bleed = height * GLOW_BLEED;
  canvas.width = Math.round((width + bleed * 2) * ratio);
  canvas.height = Math.round((height + bleed * 2) * ratio);
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  paintEclipse(context, { x: bleed, y: bleed, width, height }, view);
}

export const eclipseAllowed = (canvas: HTMLCanvasElement) =>
  !document.hidden &&
  !window.matchMedia("(prefers-reduced-motion: reduce)").matches &&
  !window.matchMedia("(forced-colors: active)").matches &&
  Boolean(canvas.getContext("2d"));
