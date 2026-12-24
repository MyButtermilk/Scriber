import { LevelTrail, type SoundSource } from "./level";
import { signGeometry, type Ribbon, type SignGeometry } from "./ribbon";
import { SignStrings } from "./strings";
import type { Core, Ink, Sign } from "./types";

export const SIGN_WIDTH = 1536;
export const SIGN_HEIGHT = 1024;
const FRAME_MS = 1000 / 60;
const CALM_FRAME_MS = 100;
const TOLERANCE_MS = 1.5;
/** A spring for opening and closing: quick, with one small overshoot. */
const OPEN_SPRING = 150;
const OPEN_DAMPING = 19;
/** The strings lose light across a ribbon, away from its lit edge. */
const FALL = [1, 0.88, 0.75, 0.62];
/** How far the shade of a ribbon reaches onto the one below. */
const CONTACT = [26, 13];
const INKS = ["near", "far", "spark", "core"] as const;

export interface SignState {
  /** The sign follows its sound sources. */
  listening: boolean;
  /** Share of a running job, or null while nothing is being worked on. */
  progress: number | null;
}

/** Draws one sign. It owns no React state and schedules frames only while
 * something is moving: sound, a string that still rings, or a change of state. */
export class SignPlayer {
  private readonly ctx: CanvasRenderingContext2D | null;
  private geometry: SignGeometry;
  private strings: SignStrings;
  private readonly voiceTrail = new LevelTrail();
  private readonly othersTrail = new LevelTrail();
  private readonly calm = window.matchMedia?.("(prefers-reduced-motion: reduce)");
  private readonly release: (() => void)[] = [];
  private readonly threads?: Path2D;
  private readonly cores: { core: Core; path: Path2D }[] = [];
  /** Five colors from deep shade to the highlight, for each ink. */
  private ramps: Partial<Record<Ink, string[]>> = {};
  /** One gradient for each span of each ribbon, valid until the colors change. */
  private paints: { film: CanvasGradient; string: CanvasGradient }[][] = [];
  private frame = 0;
  private lastFrame = 0;
  private nextFrame = 0;
  private time = 0;
  private open = 0;
  private openSpeed = 0;
  private work = 0;
  private shown = 0;
  private state: SignState = { listening: false, progress: null };
  private scale = 0;
  private hairline = 1;
  /** Dark strings on a light panel instead of bright ones on a dark one. */
  private day = false;
  private onScreen = true;
  /** Sound from before this moment is over, even if its source still holds it. */
  private since = -Infinity;
  private asleep = false;
  /** What the last frame showed with reduced motion. */
  private still = "";

  constructor(
    private readonly canvas: HTMLCanvasElement,
    sign: Sign,
    private readonly voice?: SoundSource,
    private readonly others?: SoundSource,
  ) {
    // WebView2 can turn a desynchronized canvas into an opaque rectangle.
    this.ctx = canvas.getContext("2d", { alpha: true });
    this.geometry = signGeometry(sign);
    this.strings = new SignStrings(this.geometry);
    if (this.ctx) {
      if (sign.art.threads) this.threads = new Path2D(sign.art.threads);
      this.cores = (sign.art.cores ?? []).map((core) => ({ core, path: corePath(core) }));
    }
    if (voice) this.release.push(voice.subscribe(this.hear));
    if (others) this.release.push(others.subscribe(this.hear));
    const changed = () => {
      this.strings.still();
      this.wake();
    };
    this.calm?.addEventListener?.("change", changed);
    document.addEventListener("visibilitychange", this.awake);
    this.release.push(
      () => this.calm?.removeEventListener?.("change", changed),
      () => document.removeEventListener("visibilitychange", this.awake),
    );
  }

  /** CSS pixels of the canvas. */
  resize(width: number, height: number) {
    if (!width || !height) return;
    const ratio = Math.min(window.devicePixelRatio || 1, 3);
    const pixelWidth = Math.round(width * ratio);
    const pixelHeight = Math.round(height * ratio);
    if (this.canvas.width === pixelWidth && this.canvas.height === pixelHeight && this.scale) return;
    this.canvas.width = pixelWidth;
    this.canvas.height = pixelHeight;
    this.scale = pixelWidth / SIGN_WIDTH;
    // A small sign carries fewer strings, so that each one stays visible.
    const density = Math.min(1, Math.max(0.5, Math.round((10 * width) / SIGN_WIDTH / 0.26) / 10));
    if (density !== this.geometry.density) {
      this.geometry = signGeometry(this.geometry.sign, density);
      this.strings = new SignStrings(this.geometry);
      // An open sign stays open, also when no sound asks for another frame.
      this.strings.update(this.open, this.time, this.voiceTrail.slots, this.othersTrail.slots, 0, this.reduced);
    }
    // About a finger's breadth on screen, whatever the size of the sign.
    this.strings.limit = Math.min(110, Math.max(44, (9 * SIGN_WIDTH) / width));
    this.hairline = (0.5 * ratio) / this.scale;
    // Setting the size clears the canvas, so paint before the browser does.
    this.paint();
  }

  /** Reads the colors of the section and the theme. */
  refreshInk() {
    const style = getComputedStyle(this.canvas);
    const day = style.getPropertyValue("--ribbon-day").trim() === "1";
    let changed = day !== this.day;
    this.day = day;
    for (const ink of INKS) {
      const value = style.getPropertyValue(`--ribbon-${ink}`).trim();
      const ramp = value ? value.split(/,\s*(?![^(]*\))/) : Array<string>(5).fill(style.color);
      changed ||= ramp.join() !== this.ramps[ink]?.join();
      this.ramps[ink] = ramp;
    }
    if (!changed || !this.ctx) return;
    this.paints = this.geometry.ribbons.map((ribbon) => this.gradients(ribbon));
    this.paint();
  }

  private gradients({ band, spans, x, y, shade }: Ribbon) {
    const ramp = this.ramps[band.ink]!;
    return spans.slice(1).map((to, index) => {
      const from = spans[index];
      const middle = (from + to) >> 1;
      const paint = (light: (value: number) => number) => {
        const gradient = this.ctx!.createLinearGradient(x[from], y[from], x[to], y[to]);
        gradient.addColorStop(0, mix(ramp, light(shade[from])));
        if (middle > from && middle < to)
          gradient.addColorStop((middle - from) / (to - from), mix(ramp, light(shade[middle])));
        gradient.addColorStop(1, mix(ramp, light(shade[to])));
        return gradient;
      };
      // Polished metal: a deep tone for most of the way, a narrow highlight.
      return this.day
        ? { film: paint((value) => 0.45 + value * 0.4), string: paint((value) => 0.14 + 0.6 * value ** 1.25) }
        : { film: paint((value) => value * 0.6), string: paint((value) => 0.27 + 0.73 * value ** 1.5) };
    });
  }

  /** A sign outside the window schedules no frames. */
  show(onScreen: boolean) {
    this.onScreen = onScreen;
    this.awake();
  }

  private get reduced() {
    return this.calm?.matches ?? false;
  }

  /** What was heard before a pause must not appear after it. */
  private readonly awake = () => {
    if (this.onScreen && !document.hidden) {
      if (this.asleep) this.since = performance.now();
      this.asleep = false;
      return this.wake();
    }
    this.asleep = true;
    this.voiceTrail.reset();
    this.othersTrail.reset();
    this.strings.still();
  };

  update(state: SignState) {
    const { listening, progress } = this.state;
    this.state = state;
    if (state.listening && !listening) {
      // A quick pause ends before the sign has closed and forgotten its levels.
      this.since = performance.now();
      this.voiceTrail.reset();
      this.othersTrail.reset();
    }
    if (listening !== state.listening || progress !== state.progress) this.wake();
  }

  /** The pointer moved between two points, in CSS pixels of the canvas. */
  strum(ax: number, ay: number, bx: number, by: number) {
    if (this.reduced || !this.scale) return;
    const unit = SIGN_WIDTH / this.canvas.clientWidth;
    if (this.strings.strum(ax * unit, ay * unit, bx * unit, by * unit)) this.wake();
  }

  /** The pointer left. Whatever it held rings out. */
  letGo() {
    if (this.strings.release()) this.wake();
  }

  /** A strike from the core outwards, or from a point in CSS pixels of the canvas. */
  burst(energy = 7, at?: { x: number; y: number }) {
    if (this.reduced || !this.scale) return;
    const unit = SIGN_WIDTH / this.canvas.clientWidth;
    this.strings.burst(at ? at.x * unit : SIGN_WIDTH / 2, at ? at.y * unit : SIGN_HEIGHT / 2, energy);
    this.wake();
  }

  /** Sound matters only while the sign follows it. */
  private readonly hear = () => {
    if (this.state.listening || this.state.progress !== null) this.wake();
  };

  readonly wake = () => {
    if (this.frame || !this.ctx || !this.onScreen || document.hidden) return;
    const now = performance.now();
    // Time does not pass while the sign sleeps.
    if (now - this.lastFrame > 250) this.lastFrame = now - FRAME_MS;
    this.nextFrame = Math.max(this.nextFrame, now - FRAME_MS);
    this.frame = requestAnimationFrame(this.draw);
  };

  private readonly draw = (now: number) => {
    this.frame = 0;
    if (!this.onScreen || document.hidden) return;
    const deadline = now + TOLERANCE_MS;
    if (deadline < this.nextFrame) {
      this.frame = requestAnimationFrame(this.draw);
      return;
    }
    const calm = this.reduced;
    const interval = calm ? CALM_FRAME_MS : FRAME_MS;
    this.nextFrame += (Math.floor((deadline - this.nextFrame) / interval) + 1) * interval;
    const delta = Math.min(100, Math.max(0, now - this.lastFrame));
    this.lastFrame = now;
    if (this.advance(now, delta, calm)) this.frame = requestAnimationFrame(this.draw);
    if (calm) {
      // Without motion only a visible change of the light needs another frame.
      const lights = [this.voiceTrail.level, this.othersTrail.level].map((level) => Math.ceil(level * 50));
      const still = [this.open, this.work, this.shown, ...lights].join();
      if (still === this.still) return;
      this.still = still;
    } else this.still = "";
    this.paint();
  };

  /** Moves the whole sign on by one frame. Returns true while it needs another one. */
  private advance(now: number, delta: number, calm: boolean) {
    const seconds = delta / 1000;
    const { listening, progress } = this.state;
    const active = listening || progress !== null;
    const target = active ? 1 : 0;
    this.time += seconds;
    if (calm) {
      this.open = target;
      this.openSpeed = 0;
    } else {
      const steps = Math.ceil(delta / 8);
      for (let step = 0; step < steps; step++) {
        const dt = seconds / steps;
        this.openSpeed += ((target - this.open) * OPEN_SPRING - this.openSpeed * OPEN_DAMPING) * dt;
        this.open += this.openSpeed * dt;
        // A closed sign is at rest. It must not swing past that.
        if (!target && this.open <= 0) this.open = this.openSpeed = 0;
      }
    }
    const opening = Math.abs(target - this.open) > 0.006 || Math.abs(this.openSpeed) > 0.08;
    if (!opening) {
      this.open = target;
      this.openSpeed = 0;
    }

    const approach = calm ? 1 : 1 - Math.exp(-delta / 170);
    const working = progress === null ? 0 : 1;
    this.work += (working - this.work) * approach;
    if (Math.abs(working - this.work) < 0.003) this.work = working;
    if (progress !== null) {
      // A new job starts from the beginning instead of running backwards.
      if (progress < this.shown - 0.05) this.shown = progress;
      this.shown += (progress - this.shown) * approach;
      if (Math.abs(progress - this.shown) < 0.0015) this.shown = progress;
    } else if (!this.work) this.shown = 0;

    const closed = !active && !opening;
    if (closed) {
      this.voiceTrail.reset();
      this.othersTrail.reset();
    }
    const heard =
      !closed && this.voiceTrail.advance(active ? (this.voice?.read(now, this.since) ?? 0) : 0, now, delta, calm);
    const answered =
      this.others && !closed
        ? this.othersTrail.advance(active ? this.others.read(now, this.since) : 0, now, delta, calm)
        : false;
    this.strings.update(this.open, this.time, this.voiceTrail.slots, this.othersTrail.slots, seconds, calm);
    return (
      opening ||
      heard ||
      answered ||
      this.strings.ringing ||
      this.work !== working ||
      (progress !== null && this.shown !== progress)
    );
  }

  private paint() {
    const { ctx, scale, geometry } = this;
    const { near, core } = this.ramps;
    if (!ctx || !scale || !near || !core) return;
    const { ribbons, sign } = geometry;
    const { over, fade, bands } = sign.art;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalCompositeOperation = "source-over";
    ctx.globalAlpha = 1;
    ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    ctx.lineJoin = "round";
    ctx.lineCap = "butt";
    if (this.threads) {
      ctx.globalAlpha = 0.62;
      ctx.lineWidth = Math.max(2, this.hairline);
      ctx.strokeStyle = core[2];
      ctx.stroke(this.threads);
      ctx.globalAlpha = 1;
    }
    let lines = 0;
    for (const { line } of bands) if (line !== undefined) lines = Math.max(lines, line + 1);
    for (let index = 0; index < ribbons.length; index++) {
      const { band, columns } = ribbons[index];
      const written = band.line === undefined ? 1 : 1 + (clamp(this.shown * lines - band.line) - 1) * this.work;
      if (written > 0.02) this.ribbon(index, 0, Math.max(1, Math.round((columns - 1) * written)), index > 0);
    }
    if (over)
      for (const [index, from, to, ...under] of over) {
        const last = ribbons[index].columns - 1;
        ctx.save();
        ctx.beginPath();
        for (const below of under) {
          this.outline(ribbons[below], 0, ribbons[below].columns - 1, 4);
        }
        ctx.clip();
        this.ribbon(index, Math.round(from * last), Math.round(to * last), true);
        ctx.restore();
      }
    if (fade) {
      const [x, y, inner, outer] = fade;
      const hole = ctx.createRadialGradient(x, y, inner, x, y, outer);
      hole.addColorStop(0, "#000");
      hole.addColorStop(1, "transparent");
      ctx.globalCompositeOperation = "destination-out";
      ctx.fillStyle = hole;
      ctx.beginPath();
      ctx.arc(x, y, outer, 0, Math.PI * 2);
      ctx.fill();
      ctx.globalCompositeOperation = "source-over";
    }
    // With reduced motion the strings grow brighter and nothing changes its size.
    const level = this.reduced ? 0 : Math.max(this.voiceTrail.level, this.othersTrail.level) * Math.min(1, this.open);
    for (const { core: shape, path } of this.cores) {
      const { x, y, radius = 100, ring } = shape;
      const size = 1 + ((radius || (ring ?? 0)) > 70 ? 0.08 : 0.22) * level;
      ctx.setTransform(scale * size, 0, 0, scale * size, scale * x, scale * y);
      if (ring) {
        ctx.beginPath();
        ctx.arc(0, 0, ring, 0, Math.PI * 2);
        ctx.lineWidth = Math.max(2.6, this.hairline);
        ctx.globalAlpha = 0.8 - 0.45 * this.work;
        ctx.strokeStyle = core[2];
        ctx.stroke();
        ctx.globalAlpha = 1;
        if (this.work > 0) {
          ctx.beginPath();
          ctx.arc(0, 0, ring, -Math.PI / 2, (this.shown * 2 - 0.5) * Math.PI);
          ctx.lineWidth = Math.max(8 * this.work, this.hairline);
          ctx.strokeStyle = core[3];
          ctx.stroke();
        }
      }
      if (!radius) {
        ctx.setTransform(scale, 0, 0, scale, 0, 0);
        continue;
      }
      if (shape.shells) {
        // Fine contours instead of a solid body, closing in on a small centre.
        ctx.strokeStyle = this.day ? core[1] : core[3];
        for (let shell = 0; shell < shape.shells; shell++) {
          const share = 1 - (shell / shape.shells) * (1 - 0.32 * level);
          ctx.setTransform(scale * size * share, 0, 0, scale * size * share, scale * x, scale * y);
          ctx.lineWidth = Math.max(3, this.hairline * 2.2) / share;
          ctx.globalAlpha = 1 - 0.35 * (shell / shape.shells);
          ctx.stroke(path);
        }
        ctx.globalAlpha = 1;
      } else {
        ctx.fillStyle = core[this.day ? 2 : 3];
        ctx.fill(path);
      }
      ctx.setTransform(scale, 0, 0, scale, 0, 0);
    }
  }

  /** One stretch of a ribbon. It is strung like an instrument: a thin film
   * holds the shape together, and the strings on it stay visible one by one. */
  private ribbon(index: number, from: number, to: number, contact: boolean) {
    const ctx = this.ctx!;
    const ribbon = this.geometry.ribbons[index];
    const { band, start, rows, columns, spans } = ribbon;
    const last = start + (rows - 1) * columns;
    const solid = band.strings === 0;
    const film = this.day ? 0.36 : 0.42;
    const glow = this.reduced ? (ribbon.others ? this.othersTrail : this.voiceTrail).level : 0;
    if (contact) {
      if (to - from > 8) {
        // Only what is already drawn receives the shade, never the background.
        ctx.globalCompositeOperation = "source-atop";
        ctx.fillStyle = "#020811";
        ctx.globalAlpha = this.day ? 0.07 : 0.27;
        for (const reach of CONTACT) {
          this.contact(ribbon, start, from, to, reach);
          this.contact(ribbon, last, from, to, -reach);
        }
      }
      // The gaps between the strings show the panel, not the ribbon below.
      ctx.globalCompositeOperation = "destination-out";
      ctx.globalAlpha = 0.96;
      ctx.beginPath();
      this.outline(ribbon, from, to);
      ctx.fill();
      ctx.globalCompositeOperation = "source-over";
    }
    const edge = band.light === -1 ? last : start;
    const inwards = band.light === -1 ? -columns : columns;
    const group = Math.ceil(rows / FALL.length);
    const thin = Math.max(band.weight ?? 2.7, this.hairline * 1.3);
    for (let span = 1; span < spans.length; span++) {
      const a = Math.max(from, spans[span - 1]);
      const b = Math.min(to, spans[span]);
      if (b <= a) continue;
      const paint = this.paints[index][span - 1];
      ctx.beginPath();
      this.outline(ribbon, a, b);
      ctx.fillStyle = solid ? paint.string : paint.film;
      ctx.globalAlpha = solid ? 1 : film + (0.95 - film) * glow;
      ctx.fill();
      if (solid) continue;
      ctx.strokeStyle = paint.string;
      ctx.lineWidth = thin;
      for (let part = 0; part * group < rows; part++) {
        ctx.beginPath();
        for (let row = part * group; row < Math.min(rows, (part + 1) * group); row++)
          this.row(edge + row * inwards, a, b, from, to);
        ctx.globalAlpha = FALL[part] + (1 - FALL[part]) * glow;
        ctx.stroke();
      }
      ctx.beginPath();
      this.row(edge, a, b, from, to);
      ctx.globalAlpha = 1;
      ctx.lineWidth = thin * 1.5;
      ctx.stroke();
      // A string that sounds catches more light than its neighbours.
      for (let row = 0; row < rows; row++) {
        const heat = this.strings.heat[index][row];
        if (heat < 0.04) continue;
        ctx.beginPath();
        this.row(start + row * columns, a, b, from, to);
        ctx.globalAlpha = heat;
        ctx.lineWidth = thin * (1 + 0.7 * heat);
        ctx.stroke();
      }
    }
    ctx.globalAlpha = 1;
  }

  /** The shade beside one edge. It fades towards both ends of the stretch. */
  private contact({ nx, ny }: Ribbon, first: number, from: number, to: number, reach: number) {
    const ctx = this.ctx!;
    const { px, py } = this.strings;
    ctx.beginPath();
    ctx.moveTo(px[first + from], py[first + from]);
    for (let i = from + 1; i <= to; i++) ctx.lineTo(px[first + i], py[first + i]);
    for (let i = to; i >= from; i--) {
      const size = reach * Math.min(1, (i - from) / 6, (to - i) / 6);
      ctx.lineTo(px[first + i] + nx[i] * size, py[first + i] + ny[i] * size);
    }
    ctx.fill();
  }

  /** Adds the surface between both edges to the current path, a little wider on request. */
  private outline({ start, rows, columns, nx, ny }: Ribbon, from: number, to: number, grow = 0) {
    const ctx = this.ctx!;
    const { px, py } = this.strings;
    const last = start + (rows - 1) * columns;
    ctx.moveTo(px[start + from] + nx[from] * grow, py[start + from] + ny[from] * grow);
    for (let i = from + 1; i <= to; i++) ctx.lineTo(px[start + i] + nx[i] * grow, py[start + i] + ny[i] * grow);
    for (let i = to; i >= from; i--) ctx.lineTo(px[last + i] - nx[i] * grow, py[last + i] - ny[i] * grow);
    ctx.closePath();
  }

  /** Adds one string to the current path. The points are the control points of
   * a smooth curve, and neighbouring spans meet halfway between two of them. */
  private row(first: number, a: number, b: number, from: number, to: number) {
    const ctx = this.ctx!;
    const { px, py } = this.strings;
    let i = first + a;
    if (a === from) ctx.moveTo(px[i], py[i]);
    else {
      // A hair of overlap hides the joint between two gradients.
      ctx.moveTo(px[i - 1] * 0.53 + px[i] * 0.47, py[i - 1] * 0.53 + py[i] * 0.47);
      i--;
    }
    const end = first + b - 1;
    while (++i <= end) ctx.quadraticCurveTo(px[i], py[i], (px[i] + px[i + 1]) / 2, (py[i] + py[i + 1]) / 2);
    if (b === to) ctx.lineTo(px[first + b], py[first + b]);
  }

  destroy() {
    if (this.frame) cancelAnimationFrame(this.frame);
    this.frame = 0;
    for (const release of this.release) release();
  }
}

const clamp = (value: number) => (value < 0 ? 0 : value > 1 ? 1 : value);

/** A color between two of the five steps of a ramp. */
function mix(ramp: string[], value: number) {
  const at = clamp(value) * (ramp.length - 1);
  const index = Math.min(ramp.length - 2, Math.floor(at));
  const share = Math.round((at - index) * 100);
  return share ? `color-mix(in oklab, ${ramp[index + 1]} ${share}%, ${ramp[index]})` : ramp[index];
}

function corePath({ radius, d }: Core) {
  if (d) return new Path2D(d);
  const path = new Path2D();
  path.arc(0, 0, radius ?? 100, 0, Math.PI * 2);
  return path;
}
