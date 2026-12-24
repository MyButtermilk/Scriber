import type { Ribbon, SignGeometry } from "./ribbon";

// A string under tension, in points and seconds. The spring term brings every
// line home at the same pace; the tension lets the pluck run along it and
// return from both ends, as on a guitar.
const TENSION = 26_000;
const SPRING = 1_100;
const DAMPING = 4.5;
/** Friction between neighbouring points. Sharp ripples die first and leave a clean tone. */
const FRICTION = 32;
const MAX_STEP = 1 / 240;
/** How quickly a held string follows the fingertip. */
const FOLLOW = 160;
const SLACK = 3;
/** The speed with which a freed string leaves, for each unit it was bent. */
const SNAP = 26;
/** A struck string starts to move over a good length at once. A narrow blow
 * would run apart into ripples too small to see. */
const REACH = 22;
const TOUCH = Float32Array.from({ length: REACH * 2 + 1 }, (_, k) => Math.exp(-((k - REACH) ** 2) / 110));
/** The shape of a string at the moment it slips off. */
const BEND = 16;
const BENT = Float32Array.from({ length: BEND * 2 + 1 }, (_, k) => Math.exp((3 - Math.hypot(k - BEND, 3)) / 5));

/** A string that the pointer has caught and takes along. */
interface Grip {
  index: number;
  row: number;
  column: number;
  /** The direction in which the string was caught, along its normal. */
  side: number;
  /** How far the pointer holds it away from its place. */
  pull: number;
}

/** The moving state of one mounted sign. */
export class SignStrings {
  /** Position of every string point, row by row for each ribbon. */
  readonly px: Float32Array;
  readonly py: Float32Array;
  /** False while no string moves, so that no frame is scheduled. A string that
   * is held still is bent, but it does not ring. */
  ringing = false;
  /** How far a string gives way before it slips off, in sign units. A narrow
   * ribbon allows less. */
  limit = 40;
  /** How strongly each string of each ribbon sounds, from 0 to 1. */
  readonly heat: Float32Array[];
  private readonly swing: Float32Array;
  private readonly velocity: Float32Array;
  private readonly rings: boolean[];
  private readonly bent: boolean[];
  private grips: Grip[] = [];

  constructor(readonly geometry: SignGeometry) {
    this.px = new Float32Array(geometry.points);
    this.py = new Float32Array(geometry.points);
    this.swing = new Float32Array(geometry.points);
    this.velocity = new Float32Array(geometry.points);
    this.heat = geometry.ribbons.map(({ rows }) => new Float32Array(rows));
    this.rings = geometry.ribbons.map(() => false);
    this.bent = geometry.ribbons.map(() => false);
    const silence = new Float32Array(64);
    this.update(0, 0, silence, silence, 0, true);
  }

  /** The pointer moved from a to b, in sign units. It catches every string it
   * crosses and takes it along until the string slips off and rings. A stroke
   * that is too fast to hold a string strikes it. Returns how many strings the
   * pointer caught, struck or moved. */
  strum(ax: number, ay: number, bx: number, by: number): number {
    const moveX = bx - ax;
    const moveY = by - ay;
    if (!moveX && !moveY) return 0;
    const { px, py, swing } = this;
    const left = Math.min(ax, bx);
    const right = Math.max(ax, bx);
    const top = Math.min(ay, by);
    const bottom = Math.max(ay, by);
    const fade = this.geometry.sign.art.fade;
    // A held string stays in front of the pointer, so this stroke cannot cross
    // it, not even when the pointer goes back and leaves the string behind.
    const held = this.grips;
    this.grips = held.filter((grip) => this.follow(grip, bx, by));
    let hits = held.length;
    this.geometry.ribbons.forEach((ribbon, index) => {
      const { band, start, rows, columns, nx, ny, give } = ribbon;
      if (!band.strings) return;
      for (let row = 0; row < rows; row++) {
        if (held.some((grip) => grip.index === index && grip.row === row)) continue;
        const from = start + row * columns;
        // The place of the string counts, not its swing. Otherwise a ringing
        // string would run into the pointer that has just let it go.
        let x1 = px[from];
        let y1 = py[from];
        for (let column = 1; column < columns; column++) {
          const i = from + column;
          const x0 = x1;
          const y0 = y1;
          const bend = swing[i] * give[column];
          x1 = px[i] - nx[column] * bend;
          y1 = py[i] - ny[column] * bend;
          if ((x0 < left && x1 < left) || (x0 > right && x1 > right)) continue;
          if ((y0 < top && y1 < top) || (y0 > bottom && y1 > bottom)) continue;
          const side0 = moveX * (y0 - ay) - moveY * (x0 - ax);
          const side1 = moveX * (y1 - ay) - moveY * (x1 - ax);
          if (side0 > 0 === side1 > 0) continue;
          const alongX = x1 - x0;
          const alongY = y1 - y0;
          if (alongX * (ay - y0) - alongY * (ax - x0) > 0 === alongX * (by - y0) - alongY * (bx - x0) > 0) continue;
          if (fade) {
            // Strings that have dissolved cannot be touched.
            const t = side0 / (side0 - side1);
            if ((x0 + alongX * t - fade[0]) ** 2 + (y0 + alongY * t - fade[1]) ** 2 < fade[2] ** 2) continue;
          }
          const side = moveX * nx[column] + moveY * ny[column] < 0 ? -1 : 1;
          const grip = { index, row, column: Math.min(column, columns - 2), side, pull: 0 };
          if (this.follow(grip, bx, by)) this.grips.push(grip);
          hits++;
          break;
        }
      }
    });
    return hits;
  }

  /** Lets go of every string. They swing back and ring. */
  release(): boolean {
    if (!this.grips.length) return false;
    for (const { index, row, column, pull } of this.grips) {
      this.strike(this.geometry.ribbons[index], row, column, -pull * SNAP);
      this.excite(index);
    }
    this.grips = [];
    return true;
  }

  /** Takes a string along to x and y. Returns false when it is free again. */
  private follow(grip: Grip, x: number, y: number): boolean {
    const { px, py, swing } = this;
    const ribbon = this.geometry.ribbons[grip.index];
    const { start, columns, nx, ny, give } = ribbon;
    const from = start + grip.row * columns;
    let nearest = Infinity;
    let across = 0;
    // The fingertip slides along the string.
    const last = Math.min(columns - 2, grip.column + 4);
    for (let column = Math.max(1, grip.column - 4); column <= last; column++) {
      const i = from + column;
      const bend = swing[i] * give[column];
      const offX = x - px[i] + nx[column] * bend;
      const offY = y - py[i] + ny[column] * bend;
      const distance = offX * offX + offY * offY;
      if (distance >= nearest) continue;
      nearest = distance;
      grip.column = column;
      across = offX * nx[column] + offY * ny[column];
    }
    this.excite(grip.index);
    // The pointer went back and left the string behind. Between two points of a
    // bend the crossing and the normal can disagree by a hair.
    if (across * grip.side < -SLACK) return false;
    const limit = this.reach(ribbon);
    if (nearest > limit ** 2) {
      this.slip(from, columns, grip, limit);
      this.strike(ribbon, grip.row, grip.column, -grip.side * limit * SNAP);
      return false;
    }
    grip.pull = Math.max(0, across * grip.side) * grip.side;
    return true;
  }

  /** The string gives way as far as it can and is free. */
  private slip(from: number, columns: number, { column, side }: Grip, limit: number) {
    const { swing, velocity } = this;
    const last = Math.min(columns - 2, column + BEND);
    for (let k = Math.max(1, column - BEND); k <= last; k++) {
      const share = BENT[k - column + BEND];
      swing[from + k] += (side * limit - swing[from + k]) * share;
      velocity[from + k] *= 1 - share;
    }
  }

  private reach({ room }: Ribbon) {
    return Math.min(this.limit, room);
  }

  private excite(index: number) {
    this.rings[index] = this.bent[index] = this.ringing = true;
  }

  /** Strikes all ribbons at the point closest to x and y. */
  burst(x: number, y: number, energy: number) {
    this.geometry.ribbons.forEach((ribbon, index) => {
      let nearest = 0;
      let best = Infinity;
      for (let i = 0; i < ribbon.columns; i++) {
        const distance = (ribbon.x[i] - x) ** 2 + (ribbon.y[i] - y) ** 2;
        if (distance < best) {
          best = distance;
          nearest = i;
        }
      }
      const power = (energy * this.reach(ribbon) * 3.6) / (1 + Math.sqrt(best) / 500);
      for (let row = 0; row < ribbon.rows; row++)
        this.strike(ribbon, row, nearest, power * (1 - (0.7 * row) / ribbon.rows));
      this.excite(index);
    });
  }

  private strike({ start, columns, rows }: Ribbon, row: number, column: number, power: number) {
    // The impulse spreads over a few points like a fingertip. The edges carry
    // the surface and answer more firmly than the strings between them.
    const edge = row === 0 || row === rows - 1 ? 0.55 : 1;
    const at = start + row * columns;
    const to = Math.min(columns - 2, column + REACH);
    for (let i = Math.max(1, column - REACH); i <= to; i++)
      this.velocity[at + i] += edge * power * TOUCH[i - column + REACH];
  }

  still() {
    this.swing.fill(0);
    this.velocity.fill(0);
    this.rings.fill(false);
    this.bent.fill(false);
    for (const row of this.heat) row.fill(0);
    this.grips = [];
    this.ringing = false;
  }

  private vibrate(seconds: number) {
    if (seconds <= 0) return;
    const { swing, velocity } = this;
    const steps = Math.max(1, Math.ceil(seconds / MAX_STEP));
    const dt = seconds / steps;
    const keep = Math.exp(-DAMPING * dt);
    const near = 1 - Math.exp(-FOLLOW * dt);
    let any = false;
    this.geometry.ribbons.forEach((ribbon, index) => {
      if (!this.rings[index]) return;
      const { start, rows, columns } = ribbon;
      const limit = this.reach(ribbon);
      const most = limit * 1.15;
      const grips = this.grips.filter((grip) => grip.index === index);
      let unrest = 0;
      for (let row = 0; row < rows; row++) {
        const from = start + row * columns + 1;
        const to = from + columns - 2;
        const grip = grips.find((one) => one.row === row);
        const hold = grip ? from - 1 + grip.column : -1;
        for (let step = 0; step < steps; step++) {
          let before = 0;
          let speed = 0;
          for (let i = from; i < to; i++) {
            const here = swing[i];
            const now = velocity[i];
            const force = TENSION * (before - 2 * here + swing[i + 1]) - SPRING * here;
            velocity[i] = (now + (force + FRICTION * (speed - 2 * now + velocity[i + 1])) * dt) * keep;
            before = here;
            speed = now;
          }
          if (grip) velocity[hold] = 0;
          for (let i = from; i < to; i++) {
            const next = swing[i] + velocity[i] * dt;
            if (next > most || next < -most) {
              swing[i] = next > 0 ? most : -most;
              velocity[i] *= 0.4;
            } else swing[i] = next;
          }
          if (grip) swing[hold] += (grip.pull - swing[hold]) * near;
        }
        let peak = 0;
        let before = 0;
        for (let i = from; i < to; i++) {
          const here = swing[i];
          // A string is quiet when it neither moves nor is about to.
          const force =
            i === hold ? SPRING * (grip!.pull - here) : TENSION * (before - 2 * here + swing[i + 1]) - SPRING * here;
          unrest = Math.max(unrest, Math.abs(velocity[i]) * 0.03 + Math.abs(force) / SPRING);
          peak = Math.max(peak, Math.abs(here) + Math.abs(velocity[i]) * 0.02);
          before = here;
        }
        this.heat[index][row] = Math.min(1, peak / (0.7 * limit));
      }
      if (unrest > limit / 50) {
        any = true;
        return;
      }
      this.rings[index] = false;
      if (grips.length) return;
      swing.fill(0, start, start + rows * columns);
      velocity.fill(0, start, start + rows * columns);
      this.heat[index].fill(0);
      this.bent[index] = false;
    });
    this.ringing = any;
  }

  /** Writes the shape for this frame into `px` and `py`. */
  update(open: number, time: number, voice: Float32Array, others: Float32Array, deltaSeconds: number, calm: boolean) {
    const { ribbons, sign } = this.geometry;
    const { px, py, swing } = this;
    if (this.ringing) this.vibrate(Math.min(0.05, deltaSeconds));
    const motion = open > 0 ? sign.motion : undefined;
    const a = motion && !calm ? motion.speed * time : 0;
    const b = motion && !calm ? motion.speed2 * time : 0;
    const sinTa = Math.sin(a);
    const cosTa = Math.cos(a);
    const sinTb = Math.sin(b);
    const cosTb = Math.cos(b);
    for (let index = 0; index < ribbons.length; index++) {
      const ribbon = ribbons[index];
      const { start, rows, columns, x, y, hx, hy, gx, gy, nx, ny, give, dx, dy, turnSin, turnCos } = ribbon;
      const levels = ribbon.others ? others : voice;
      const bent = this.bent[index];
      for (let column = 0; column < columns; column++) {
        let middleX = x[column];
        let middleY = y[column];
        let size = 1;
        let sine = 0;
        let cosine = 0;
        if (motion && ribbon.moving) {
          // Reduced motion shows the level as light, never as a new position.
          const level = calm ? 0 : levels[ribbon.slot[column]];
          if (!calm) {
            const { sinA, cosA, sinB, cosB } = ribbon;
            const power = open * motion.swing * level;
            sine = power * (sinA[column] * cosTa - cosA[column] * sinTa + sinB[column] * cosTb - cosB[column] * sinTb);
            cosine =
              power * (cosA[column] * cosTa + sinA[column] * sinTa + cosB[column] * cosTb + sinB[column] * sinTb);
          }
          const offset = open * ribbon.lift[column] * (motion.rest + motion.reach * level);
          size = 1 + open * (ribbon.slim[column] + ribbon.full[column] * level);
          middleX += ribbon.dx[column] * offset;
          middleY += ribbon.dy[column] * offset;
        }
        const stepX = gx[column] * size;
        const stepY = gy[column] * size;
        let atX = middleX + hx[column] * size;
        let atY = middleY + hy[column] * size;
        for (let k = column, end = rows * columns; k < end; k += columns) {
          const i = start + k;
          const wave = sine * turnCos[k] + cosine * turnSin[k];
          px[i] = atX + dx[column] * wave;
          py[i] = atY + dy[column] * wave;
          if (bent) {
            const bend = swing[i] * give[column];
            px[i] += nx[column] * bend;
            py[i] += ny[column] * bend;
          }
          atX += stepX;
          atY += stepY;
        }
      }
    }
  }
}
