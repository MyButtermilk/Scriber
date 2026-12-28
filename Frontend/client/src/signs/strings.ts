import type { Ribbon, SignGeometry } from "./ribbon";

// A brush excites the string at its crossing, without pulling it out of place.
// Tension carries the wave along the string. The first return is much quieter
// than the attack, and the ripple dies within a quarter of a second.
const TENSION = 26_000;
const SPRING = 1_100;
const DAMPING = 32;
const FRICTION = 32;
const MAX_STEP = 1 / 240;
const IMPULSE = 60;
const REACH = 10;
const TOUCH = Float32Array.from({ length: REACH * 2 + 1 }, (_, k) => Math.exp(-((k - REACH) ** 2) / 25));

/** The moving state of one mounted sign. */
export class SignStrings {
  /** Position of every string point, row by row for each ribbon. */
  readonly px: Float32Array;
  readonly py: Float32Array;
  /** False at rest, so that no frame is scheduled. */
  ringing = false;
  /** Maximum displacement in sign units, set from the width of the canvas. */
  limit = 8;
  /** How strongly each string of each ribbon sounds, from 0 to 1. */
  readonly heat: Float32Array[];
  private readonly swing: Float32Array;
  private readonly velocity: Float32Array;
  private readonly rings: boolean[];

  constructor(readonly geometry: SignGeometry) {
    this.px = new Float32Array(geometry.points);
    this.py = new Float32Array(geometry.points);
    this.swing = new Float32Array(geometry.points);
    this.velocity = new Float32Array(geometry.points);
    this.heat = geometry.ribbons.map(({ rows }) => new Float32Array(rows));
    this.rings = geometry.ribbons.map(() => false);
    const silence = new Float32Array(64);
    this.update(0, 0, silence, silence, 0, true);
  }

  /** Pluck each crossed string once, in the direction across it. A glancing
   * stroke has less energy than a perpendicular one. */
  strum(ax: number, ay: number, bx: number, by: number): number {
    const moveX = bx - ax;
    const moveY = by - ay;
    const length = Math.hypot(moveX, moveY);
    if (!length) return 0;
    const { px, py, swing } = this;
    const left = Math.min(ax, bx);
    const right = Math.max(ax, bx);
    const top = Math.min(ay, by);
    const bottom = Math.max(ay, by);
    const fade = this.geometry.sign.art.fade;
    let hits = 0;
    this.geometry.ribbons.forEach((ribbon, index) => {
      const { band, start, rows, columns, nx, ny, give } = ribbon;
      if (!band.strings) return;
      for (let row = 0; row < rows; row++) {
        const from = start + row * columns;
        // Subtract the last pluck but keep any live audio displacement. A
        // ringing string must not run back into a slowly moving pointer.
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
          const across = (moveX * nx[column] + moveY * ny[column]) / length;
          this.strike(ribbon, row, column, across * this.reach(ribbon) * IMPULSE);
          this.excite(index);
          hits++;
          break;
        }
      }
    });
    return hits;
  }

  private reach({ room }: Ribbon) {
    return Math.min(this.limit, room);
  }

  private excite(index: number) {
    this.rings[index] = this.ringing = true;
  }

  /** Strike the strings near x and y. Solid parts such as the stand stay rigid. */
  burst(x: number, y: number, energy: number) {
    this.geometry.ribbons.forEach((ribbon, index) => {
      if (!ribbon.band.strings) return;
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
    for (const row of this.heat) row.fill(0);
    this.ringing = false;
  }

  private vibrate(seconds: number) {
    if (seconds <= 0) return;
    const { swing, velocity } = this;
    const steps = Math.max(1, Math.ceil(seconds / MAX_STEP));
    const dt = seconds / steps;
    const keep = Math.exp(-DAMPING * dt);
    let any = false;
    this.geometry.ribbons.forEach((ribbon, index) => {
      if (!this.rings[index]) return;
      const { start, rows, columns } = ribbon;
      const limit = this.reach(ribbon);
      let ringing = false;
      for (let row = 0; row < rows; row++) {
        const from = start + row * columns + 1;
        const to = from + columns - 2;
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
          for (let i = from; i < to; i++) {
            const next = swing[i] + velocity[i] * dt;
            if (next > limit || next < -limit) {
              swing[i] = next > 0 ? limit : -limit;
              velocity[i] *= 0.4;
            } else swing[i] = next;
          }
        }
        // Estimate the amplitude from displacement and velocity together.
        // The glint fades smoothly even as the string crosses its rest position.
        let energy = 0;
        for (let i = from; i < to; i++) {
          energy = Math.max(energy, swing[i] * swing[i] + (velocity[i] * velocity[i]) / SPRING);
        }
        const amplitude = Math.sqrt(energy) / limit;
        this.heat[index][row] = Math.min(0.55, 0.5 * amplitude);
        if (amplitude > 0.04) ringing = true;
      }
      if (ringing) {
        any = true;
        return;
      }
      this.rings[index] = false;
      swing.fill(0, start, start + rows * columns);
      velocity.fill(0, start, start + rows * columns);
      this.heat[index].fill(0);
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
      const bent = this.rings[index];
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
