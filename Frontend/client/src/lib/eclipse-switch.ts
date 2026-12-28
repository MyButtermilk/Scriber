import {
  REST_CORONA,
  clamp,
  eclipseAllowed,
  paintEclipse,
  paintSwitch,
  ramp,
  restingView,
  rgba,
  seededRandom,
  smoothstep,
  type EclipseTrack,
  type EclipseView,
  type Rgb,
} from "./eclipse-art";

type Theme = "dark" | "light";
type Stops = readonly (readonly [number, Rgb])[];

/** Daylight left at each moon position. Most of it goes with the last third. */
const DAYLIGHT = [1, 1, 1, 0.97, 0.92, 0.85, 0.74, 0.56, 0.38, 0.2, 0] as const;
export function daylightAt(position: number) {
  const place = clamp(position) * (DAYLIGHT.length - 1);
  const index = Math.min(DAYLIGHT.length - 2, Math.floor(place));
  return DAYLIGHT[index]! + (DAYLIGHT[index + 1]! - DAYLIGHT[index]!) * (place - index);
}

const NIGHT: Rgb = [7, 16, 28];
const SHADE: Stops = [
  [0, NIGHT],
  [0.05, [20, 24, 38]],
  [0.12, [47, 54, 80]],
  [0.24, [77, 86, 117]],
  [0.4, [108, 115, 146]],
  [0.58, [151, 156, 186]],
  [0.76, [194, 196, 210]],
  [0.92, [230, 230, 234]],
  [1, [255, 255, 255]],
];
const SUNWARD: Stops = [
  [0, NIGHT],
  [0.05, [46, 34, 34]],
  [0.12, [98, 70, 66]],
  [0.24, [146, 106, 100]],
  [0.4, [196, 148, 136]],
  [0.58, [238, 202, 184]],
  [0.76, [255, 231, 212]],
  [0.92, [255, 246, 236]],
  [1, [255, 255, 255]],
];
/** A spark cools from gold to violet and ends as a pale star. */
const SPARK_AT_NIGHT: Stops = [
  [0, [255, 246, 196]],
  [0.12, [255, 206, 104]],
  [0.3, [255, 146, 78]],
  [0.46, [246, 104, 124]],
  [0.62, [206, 106, 204]],
  [0.78, [142, 128, 244]],
  [1, [222, 230, 255]],
];
const SPARK_BY_DAY: Stops = [
  [0, [246, 176, 62]],
  [0.2, [240, 126, 52]],
  [0.42, [234, 88, 74]],
  [0.62, [206, 84, 158]],
  [0.8, [134, 98, 216]],
  [1, [142, 150, 214]],
];

const SPARKS = 3400;
const HUES = 20;
const OUTWARD_SECONDS = 2.9;
const INWARD_SECONDS = 1.7;
const MAX_PIXEL_RATIO = 2;

type Spark = {
  angle: number;
  delay: number;
  reach: number;
  near: number;
  swirl: number;
  tint: number;
  star: boolean;
};
let sparkField: Spark[] | undefined;

function sparks(): Spark[] {
  const random = seededRandom(7);
  return Array.from({ length: SPARKS }, () => {
    let angle: number;
    do angle = random() * Math.PI * 2;
    while (random() > 0.62 + 0.22 * Math.sin(3 * angle + 0.6) + 0.16 * Math.sin(5 * angle + 2));
    // The sun throws them in flares, so whole bundles fly further than others.
    const flare =
      0.78 + 0.26 * Math.sin(2 * angle + 2.6) + 0.17 * Math.sin(5 * angle + 2) + 0.1 * Math.sin(11 * angle + 1);
    return {
      angle,
      // The first sparks leave where the sun is still open, on the right.
      delay: 0.07 * (0.5 - 0.5 * Math.cos(angle + 0.5)) + 0.3 * random() ** 1.7,
      // Dense near the switch and sparse towards the far corner of the window.
      reach: flare * (0.015 + 0.985 * random() ** 2.1),
      near: flare * (0.04 + 0.5 * random()),
      swirl: 1.5 + 0.9 * random(),
      tint: 0.2 * (random() - 0.5),
      star: random() < 0.07,
    };
  });
}

const approach = (value: number, target: number, seconds: number, elapsed: number) =>
  target + (value - target) * Math.exp(-elapsed / seconds);

type Overlay = {
  root: HTMLDivElement;
  shade: HTMLDivElement;
  cover: HTMLDivElement;
  canvas: HTMLCanvasElement;
  context: CanvasRenderingContext2D;
};

/**
 * Moves the moon and lets the window follow. While something moves, layers on
 * top of the page carry the dusk, the sparks and a copy of the switch. The page
 * changes its colours behind them during totality. At rest nothing remains.
 */
export class EclipseSwitch {
  private view: EclipseView;
  private speed = 0;
  private theme: Theme;
  private target: Theme;
  private cover = 0;
  private phase: number;
  private drift = 0;
  private dragging = false;
  private commit: (() => void) | undefined;
  private overlay: Overlay | undefined;
  private frame = 0;
  private last = 0;

  constructor(
    private readonly canvas: HTMLCanvasElement,
    private readonly onMove: (position: number) => void,
    private readonly onTheme: (theme: Theme) => void,
    theme: Theme,
  ) {
    this.theme = this.target = theme;
    this.view = restingView(theme);
    this.phase = theme === "dark" ? 1 : 0;
    document.addEventListener("visibilitychange", this.finishHidden);
  }

  get position() {
    return this.view.position;
  }

  /** Slides to `theme` and calls `commit` once the page may change unseen. */
  moveTo(theme: Theme, commit: () => void) {
    this.dragging = false;
    this.target = theme;
    this.commit = commit;
    if (this.motionAllowed()) this.wake();
    else this.settle();
  }

  drag(position: number) {
    this.dragging = true;
    const next = clamp(position);
    this.speed = 0;
    this.view.position = next;
    if (this.motionAllowed()) this.wake();
    else this.paint();
  }

  /** Returns the moon to its theme after a drag that did not go far enough. */
  release() {
    this.dragging = false;
    if (this.motionAllowed()) this.wake();
    else this.settle();
  }

  /** The theme changed elsewhere, for example in another window. */
  sync(theme: Theme) {
    if (theme === this.theme && theme === this.target) {
      if (!this.overlay) this.paint();
      return;
    }
    this.theme = this.target = theme;
    this.settle();
  }

  destroy() {
    document.removeEventListener("visibilitychange", this.finishHidden);
    this.settle();
  }

  private motionAllowed() {
    return eclipseAllowed(this.canvas);
  }

  private readonly finishHidden = () => {
    if (document.hidden && (this.overlay || this.commit)) this.settle();
  };

  private applyTheme() {
    const commit = this.commit;
    this.commit = undefined;
    commit?.();
    // Another window may have changed the theme meanwhile. Follow the page.
    this.theme = this.target = document.documentElement.classList.contains("dark") ? "dark" : "light";
    this.onTheme(this.theme);
  }

  private settle() {
    cancelAnimationFrame(this.frame);
    this.frame = 0;
    this.overlay?.root.remove();
    this.overlay = undefined;
    this.canvas.style.visibility = "";
    delete document.documentElement.dataset.themeRevealActive;
    this.dragging = false;
    this.cover = this.speed = this.drift = 0;
    if (this.commit) this.applyTheme();
    this.phase = this.theme === "dark" ? 1 : 0;
    this.view = restingView(this.theme);
    this.paint();
  }

  private wake() {
    if (this.frame) return;
    this.last = performance.now();
    this.frame = requestAnimationFrame(this.tick);
  }

  private readonly tick = (now: number) => {
    // The page repaints once during totality. Do not skip ahead over that gap.
    const elapsed = clamp((now - this.last) / 1000, 0.001, 0.034);
    this.last = now;
    const moving = this.advance(elapsed);
    if (!moving) {
      this.settle();
      return;
    }
    this.overlay ??= this.createOverlay();
    if (!this.overlay) {
      this.settle();
      return;
    }
    this.paintOverlay(this.overlay);
    this.frame = requestAnimationFrame(this.tick);
  };

  private advance(elapsed: number): boolean {
    const { view } = this;
    const dark = this.target === "dark";
    const goal = dark ? 1 : 0;
    const from = view.position;
    if (!this.dragging) {
      const stiffness = 10.5;
      this.speed += (stiffness * stiffness * (goal - view.position) - 2 * stiffness * this.speed) * elapsed;
      view.position = clamp(view.position + this.speed * elapsed);
      if (Math.abs(goal - view.position) < 0.004) {
        view.position = goal;
        this.speed = 0;
      }
    }
    const daylight = daylightAt(view.position);
    view.day = approach(view.day, daylight, daylight < view.day ? 0.05 : 0.38, elapsed);
    // On the way into the shadow the sun keeps its glare. It rises orange.
    if (view.position > 0.985) view.heat = 0;
    else if (daylight > view.heat) view.heat = approach(view.heat, daylight, 0.34, elapsed);
    if (view.position > 0.985 && from <= 0.985) view.corona = 1;
    view.corona = approach(
      view.corona,
      view.position > 0.9 ? REST_CORONA : 0,
      view.position > 0.9 ? 0.95 : 0.12,
      elapsed,
    );
    const rays = smoothstep(0.88, 0.96, view.position) * (1 - smoothstep(0.985, 1, view.position));
    view.flare = approach(view.flare, this.theme === "light" ? rays : 0, rays > view.flare ? 0.02 : 0.09, elapsed);

    let hidden: number;
    if (this.theme === "light") hidden = 1 - smoothstep(0.03, 0.24, view.day);
    else if (this.target === "light") hidden = 1;
    else hidden = 0.7 * smoothstep(0, 0.7, view.day);
    this.cover = approach(this.cover, hidden, hidden > this.cover ? 0.045 : 0.26, elapsed);
    if (this.theme !== this.target && this.cover > 0.985 && (!dark || view.position > 0.98)) {
      this.cover = 1;
      document.documentElement.dataset.themeRevealActive = "true";
      this.applyTheme();
    } else if (this.cover < 0.02 && this.theme === this.target) {
      delete document.documentElement.dataset.themeRevealActive;
    }

    let phaseGoal = this.phase;
    if (this.dragging) {
      phaseGoal = this.theme === "dark" ? 0.25 + 0.75 * view.position : 0.35 * smoothstep(0.68, 1, view.position);
    } else if (!dark) phaseGoal = 0;
    else if (view.position > 0.68) phaseGoal = 1;
    const step = elapsed / (phaseGoal > this.phase ? OUTWARD_SECONDS : INWARD_SECONDS);
    const travelled = clamp(phaseGoal - this.phase, -step, step);
    this.phase += travelled;
    this.drift = approach(this.drift, travelled / step, 0.08, elapsed);

    return (
      this.dragging ||
      this.theme !== this.target ||
      view.position !== goal ||
      this.phase !== goal ||
      this.cover > 0.004 ||
      Math.abs(view.day - (1 - goal)) > 0.004 ||
      Math.abs(view.corona - (dark ? REST_CORONA : 0)) > 0.02
    );
  }

  private createOverlay(): Overlay | undefined {
    const root = document.createElement("div");
    root.className = "theme-reveal-overlay";
    root.setAttribute("aria-hidden", "true");
    const shade = document.createElement("div");
    const cover = document.createElement("div");
    const canvas = document.createElement("canvas");
    shade.style.mixBlendMode = "multiply";
    const context = canvas.getContext("2d");
    if (!context) return undefined;
    root.append(shade, cover, canvas);
    document.body.append(root);
    this.canvas.style.visibility = "hidden";
    return { root, shade, cover, canvas, context };
  }

  private track(): EclipseTrack {
    const box = this.canvas.parentElement!.getBoundingClientRect();
    return { x: box.x, y: box.y, width: box.width, height: box.height };
  }

  private paintOverlay({ shade, cover, canvas, context }: Overlay) {
    const { view } = this;
    const track = this.track();
    const width = window.innerWidth;
    const height = window.innerHeight;
    const ratio = Math.min(MAX_PIXEL_RATIO, window.devicePixelRatio || 1);
    if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(height * ratio);
    }
    const sunX = track.x + track.width - track.height / 2;
    const sunY = track.y + track.height / 2;
    const far = rgba(ramp(SHADE, view.day));
    const light = `radial-gradient(circle ${Math.round(Math.max(420, width * 0.5))}px at ${sunX}px ${sunY}px,${rgba(
      ramp(SUNWARD, view.day),
    )},${far})`;
    shade.style.background = this.theme === "light" ? light : "none";
    cover.style.background = light;
    cover.style.opacity = this.cover.toFixed(3);

    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.clearRect(0, 0, width, height);
    paintEclipse(context, track, view, () => this.paintSparks(context, sunX, sunY, track.height, width, height));
    this.onMove(view.position);
  }

  private paintSparks(
    context: CanvasRenderingContext2D,
    x: number,
    y: number,
    size: number,
    width: number,
    height: number,
  ) {
    if (this.phase <= 0 || (this.phase >= 1 && Math.abs(this.drift) < 0.01)) return;
    sparkField ??= sparks();
    const range = Math.hypot(Math.max(x, width - x), Math.max(y, height - y));
    const start = size * 0.4;
    const bright = smoothstep(0.55, 0.9, this.view.day);
    const weight = 1.7 + size * 0.009;
    const trails = Array.from({ length: HUES }, () => new Path2D());
    const glows = Array.from({ length: HUES }, () => new Path2D());
    const stars = new Path2D();
    const at = (spark: Spark, time: number): [number, number] => {
      const life = clamp(time);
      const travelled = 1 - (1 - life) ** 2.4;
      const radius = start + (range * spark.reach + size * spark.near) * travelled;
      const angle = spark.angle - spark.swirl * (1 - (1 - life) ** 1.7);
      return [x + Math.cos(angle) * radius, y + Math.sin(angle) * radius];
    };
    for (const spark of sparkField) {
      const life = (this.phase - spark.delay) / (1 - spark.delay);
      if (life <= 0) continue;
      const [headX, headY] = at(spark, life);
      if (headX < -40 || headY < -40 || headX > width + 40 || headY > height + 40) continue;
      if (spark.star && life > 0.72) {
        stars.moveTo(headX, headY);
        stars.arc(headX, headY, 0.9, 0, Math.PI * 2);
        continue;
      }
      // Sparks burn out at different ages. The rest of the trail is motion.
      if (life > 0.7 + 0.3 * ((spark.swirl * 7.3) % 1)) continue;
      const [tailX, tailY] = at(spark, life - 0.022 * (1 + life) * this.drift);
      const length = Math.max(0.01, Math.hypot(headX - tailX, headY - tailY));
      const thick = (weight * (0.7 + 3 * Math.abs(spark.tint)) * (1 - 0.3 * life)) / 2;
      const hue = Math.floor(clamp(life + spark.tint * smoothstep(0, 0.2, life)) * (HUES - 1));
      for (const [trail, wide] of [
        [trails[hue]!, thick],
        [glows[hue]!, thick * 2.6],
      ] as const) {
        // A streak starts as a point and ends in a bright round head.
        const acrossX = (-(headY - tailY) / length) * wide;
        const acrossY = ((headX - tailX) / length) * wide;
        const turn = Math.atan2(acrossY, acrossX);
        trail.moveTo(tailX, tailY);
        trail.lineTo(headX - acrossX, headY - acrossY);
        trail.arc(headX, headY, wide, turn + Math.PI, turn, false);
      }
    }
    context.save();
    trails.forEach((trail, index) => {
      const life = (index + 0.5) / HUES;
      const night = ramp(SPARK_AT_NIGHT, life);
      const day = ramp(SPARK_BY_DAY, life);
      const color = [0, 1, 2].map((i) => night[i]! + (day[i]! - night[i]!) * bright) as unknown as Rgb;
      const strength = 1 - 0.55 * smoothstep(0.7, 1, life);
      if (bright < 1) {
        context.fillStyle = rgba(color, 0.2 * strength * (1 - bright));
        context.fill(glows[index]!);
      }
      context.fillStyle = rgba(color, 0.95 * strength);
      context.fill(trail);
    });
    context.fillStyle = rgba([226, 234, 255], 0.9 * (1 - smoothstep(0.9, 1, this.phase)) * (1 - bright));
    context.fill(stars);
    context.restore();
  }

  private paint() {
    this.onMove(this.view.position);
    paintSwitch(this.canvas, this.view);
  }

  /** Paints again after the size or the pixel density changed. */
  refresh() {
    if (!this.overlay) this.paint();
  }
}
