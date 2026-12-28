import type { SignGeometry } from "./ribbon";
import type { Core } from "./types";

const DURATION = 270;

/** A quick attack and a soft, monotone release. Maximum is 1 at a quarter of the stroke. */
export function pulse(phase: number, delay = 0) {
  const t = (phase - delay) / (1 - delay);
  return t > 0 && t < 1 ? (256 / 27) * t * (1 - t) ** 3 : 0;
}

/** One pass over a detail gives one response, even if the pointer lingers there. */
class Accent {
  phase = 1;
  inside = false;

  touch(hit: boolean, inside: boolean) {
    const play = hit && !this.inside && this.phase === 1;
    this.inside = inside;
    if (play) this.phase = 0;
    return play;
  }
}

/** A control only moves the engraved parts attached to it. Its contact area
 * stays in the resting position, so it can't retrigger under the pointer. */
class Control extends Accent {
  constructor(readonly core: Core) {
    super();
  }

  get offset() {
    if (this.core.response !== "slider") return 0;
    return (this.core.x < 768 ? 18 : -18) * pulse(this.phase);
  }

  move(ctx: CanvasRenderingContext2D, bandX: number) {
    const { response, x, y } = this.core;
    if (response === "slider") {
      ctx.translate(this.offset, 0);
      return;
    }
    ctx.translate(x, y);
    if (response === "meter") {
      // One wave runs outwards from the middle bar, then the meter is still.
      const delay = Math.min(0.46, Math.abs(bandX - x) / 1100);
      ctx.scale(1, 1 + 0.07 * pulse(this.phase, delay));
    } else if (response === "meridian") {
      ctx.scale(1 - 0.17 * pulse(this.phase), 1);
    } else if (response === "key" || response === "turn") {
      ctx.rotate((response === "key" ? -0.035 : 0.095) * pulse(this.phase));
    }
    ctx.translate(-x, -y);
  }

  /** Draw in local coordinates around the dot, leaving its outline in place. */
  highlight(ctx: CanvasRenderingContext2D, light: string, hairline: number) {
    const { response, radius = 100, ring = radius } = this.core;
    const strength = pulse(this.phase);
    if (!strength) return;
    if (response === "pulse" || response === "spark") {
      const travel = 1 - (1 - this.phase) ** 2;
      ctx.beginPath();
      if (response === "pulse") {
        ctx.arc(0, 0, radius + 58 * travel, 0, Math.PI * 2);
      } else {
        // Four short rays echo the points of the summary sign.
        const inner = ring + 10 + 44 * travel;
        const outer = inner + 34 * strength;
        ctx.moveTo(-outer, 0);
        ctx.lineTo(-inner, 0);
        ctx.moveTo(inner, 0);
        ctx.lineTo(outer, 0);
        ctx.moveTo(0, -outer);
        ctx.lineTo(0, -inner);
        ctx.moveTo(0, inner);
        ctx.lineTo(0, outer);
      }
      ctx.strokeStyle = light;
      ctx.lineWidth = hairline * 1.8;
      ctx.globalAlpha = strength * 0.8;
      ctx.stroke();
      ctx.globalAlpha = 1;
    }
    ctx.scale(1 + 0.24 * strength, 1 + 0.24 * strength);
  }
}

class Thread extends Accent {
  point = 0;
  direction = 0;
  private resting?: Path2D;
  private readonly step: number;

  constructor(readonly path: Float32Array) {
    super();
    // The points are evenly spaced, including on the curved parts.
    this.step = Math.hypot(path[2] - path[0], path[3] - path[1]);
  }

  /** Smooth the joins just like the strings. Audio frames reuse the resting curve. */
  private curve(bend: number) {
    if (!bend && this.resting) return this.resting;
    const { path } = this;
    const spread = 26 + 56 * this.phase;
    const curve = new Path2D();
    let px = path[0];
    let py = path[1];
    curve.moveTo(px, py);
    for (let i = 2; i < path.length - 2; i += 2) {
      let x = path[i];
      let y = path[i + 1];
      const distance = Math.abs(i - this.point) / spread;
      if (bend && distance < 1) {
        const weight = (1 - distance * distance) ** 3;
        const dx = path[i + 2] - path[i - 2];
        const dy = path[i + 3] - path[i - 1];
        const step = (bend * weight * Math.min(1, i / 12, (path.length - 2 - i) / 12)) / (Math.hypot(dx, dy) || 1);
        x += dy * step;
        y -= dx * step;
      }
      curve.quadraticCurveTo(px, py, (px + x) / 2, (py + y) / 2);
      px = x;
      py = y;
    }
    curve.quadraticCurveTo(px, py, path[path.length - 2], path[path.length - 1]);
    if (!bend) this.resting = curve;
    return curve;
  }

  /** A shallow bend follows the stroke. Light travels away in both directions. */
  draw(ctx: CanvasRenderingContext2D, hairline: number, gold: string, light: string) {
    const t = this.phase;
    const energy = pulse(t);
    const curve = this.curve(this.direction * hairline * 3 * energy);
    ctx.globalAlpha = 0.72;
    ctx.lineWidth = Math.max(2, hairline * 1.25);
    ctx.strokeStyle = gold;
    ctx.stroke(curve);
    ctx.globalAlpha = 1;
    if (!energy) return;
    // Layer short strokes for a soft highlight without compiling a new gradient
    // on first contact. The long gap keeps each dash from repeating on the arc.
    const from = (this.point / 2) * this.step;
    const distance = 280 * (1 - (1 - t) ** 2);
    const gap = (this.path.length / 2) * this.step + distance;
    ctx.strokeStyle = light;
    ctx.lineWidth = hairline * 2.7;
    ctx.globalAlpha = energy * 0.27;
    for (const width of [168, 118, 80, 52, 28]) {
      ctx.setLineDash([width, gap]);
      ctx.lineDashOffset = width / 2 - from + distance;
      ctx.stroke(curve);
      ctx.lineDashOffset = width / 2 - from - distance;
      ctx.stroke(curve);
    }
    ctx.lineDashOffset = 0;
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;
  }
}

class Line extends Accent {
  /** Last column that has actually been written, or -1 while hidden. */
  end = -1;

  /** Read just the ink on the page, without adding length to the job progress. */
  draw(ctx: CanvasRenderingContext2D, from: number, to: number, y: number, light: string) {
    const t = this.phase;
    if (t >= 1) return;
    const at = from + (to - from) * (1 - (1 - t) ** 1.5);
    ctx.strokeStyle = light;
    ctx.globalAlpha = 1.2 * t * (1 - t);
    ctx.lineWidth = 10;
    for (const length of [84, 62, 44, 28, 14]) {
      ctx.beginPath();
      ctx.moveTo(Math.max(from, at - length), y);
      ctx.lineTo(Math.min(to, at + length / 2), y);
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }
}

/** Contact with brass details is independent of audio, progress and the strings' spring. */
export class SignAccents {
  readonly threads: Thread[];
  readonly cores: Control[];
  readonly lines: Line[] = [];
  private readonly all: Accent[];

  constructor(geometry: SignGeometry) {
    this.threads = geometry.threads.map((path) => new Thread(path));
    this.cores = (geometry.sign.art.cores ?? []).map((core) => new Control(core));
    for (const { band } of geometry.ribbons) {
      if (band.line !== undefined) this.lines[band.line] = new Line();
    }
    this.all = [...this.threads, ...this.cores, ...this.lines];
  }

  leave() {
    for (const accent of this.all) accent.inside = false;
  }

  still() {
    this.leave();
    for (const accent of this.all) accent.phase = 1;
  }

  advance(delta: number) {
    let moving = false;
    for (const accent of this.all) {
      if (accent.phase === 1) continue;
      // The first frame after a pause should still show the attack.
      const elapsed = accent.phase === 0 ? Math.min(delta, 17) : delta;
      accent.phase = Math.min(1, accent.phase + elapsed / DURATION);
      moving ||= accent.phase < 1;
    }
    return moving;
  }

  /** Sweep the whole pointer segment, so even a fast stroke catches a hairline.
   * The hit radius spans the gaps between samples and about one CSS pixel. */
  brush(geometry: SignGeometry, ax: number, ay: number, bx: number, by: number, unit: number) {
    const dx = bx - ax;
    const dy = by - ay;
    const length2 = dx * dx + dy * dy;
    if (!length2) return false;
    const distance2 = (x: number, y: number) => {
      const t = Math.max(0, Math.min(1, ((x - ax) * dx + (y - ay) * dy) / length2));
      return (x - ax - t * dx) ** 2 + (y - ay - t * dy) ** 2;
    };
    const { fade, cores } = geometry.sign.art;
    const reach = Math.max(4, unit * 1.35) ** 2;
    let touched = false;
    for (const thread of this.threads) {
      const { path } = thread;
      let best = reach;
      let point = -1;
      let inside = false;
      for (let i = 0; i < path.length; i += 2) {
        const x = path[i];
        const y = path[i + 1];
        if (fade && (x - fade[0]) ** 2 + (y - fade[1]) ** 2 < fade[2] ** 2) continue;
        inside ||= (x - bx) ** 2 + (y - by) ** 2 <= reach;
        const d = distance2(x, y);
        if (d <= best) {
          best = d;
          point = i;
        }
      }
      if (!thread.touch(point >= 0, inside)) continue;
      thread.point = point;
      const i = Math.max(0, point - 2);
      const j = Math.min(path.length - 2, point + 2);
      thread.direction = Math.sign(dx * (path[j + 1] - path[i + 1]) - dy * (path[j] - path[i]));
      touched = true;
    }
    cores?.forEach(({ x, y, response, ring, radius }, i) => {
      if (!response) return;
      const r2 = (ring ?? radius ?? 0) ** 2;
      if (this.cores[i].touch(distance2(x, y) <= r2, (x - bx) ** 2 + (y - by) ** 2 <= r2)) touched = true;
    });
    if (this.lines.length) {
      for (const { band, x, y } of geometry.ribbons) {
        if (band.line === undefined) continue;
        const line = this.lines[band.line];
        let hit = false;
        let inside = false;
        for (let i = 0; i <= line.end; i++) {
          inside ||= (x[i] - bx) ** 2 + (y[i] - by) ** 2 <= reach;
          hit ||= distance2(x[i], y[i]) <= reach;
        }
        if (line.touch(hit, inside)) touched = true;
      }
    }
    return touched;
  }
}
