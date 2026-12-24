import type { Motion } from "./types";

const { PI, abs, atan2, hypot, max } = Math;
const QUARTER = PI / 2;

const unit = (value: number) => (value < 0 ? 0 : value > 1 ? 1 : value);
/** 0 before `from`, 1 after `to`, smooth in between. */
const ease = (from: number, to: number, value: number) => {
  const t = unit((value - from) / (to - from));
  return t * t * (3 - 2 * t);
};
const none = { rest: 0, reach: 0, swing: 0, spread: 1.5, speed: 0, speed2: 0 };

/** Live Mic: the ribbons lie slim and calm while Scriber listens. The voice
 * lifts and widens them, starting at the microphone and running outwards. */
export const voiceMotion: Motion = {
  rest: -0.62,
  reach: 1.12,
  swing: 18,
  spread: 1.7,
  speed: 8.5,
  speed2: 0,
  at(x, y, band, field) {
    const out = abs(x - 768);
    const near = ease(150, 330, out);
    const strand = band.ink === "spark";
    field.dx = 0;
    field.dy = 1;
    field.lift = (y - 512) * near;
    // The narrow strand is the level itself: its width at each point is the
    // loudness that left the microphone a moment ago.
    field.slim = -0.42 * near;
    field.full = (strand ? 4 : 0.95) * near;
    field.ripple = near * (band.ink === "far" ? -1 : 1) * (strand ? 0.5 : 1);
    field.phase = out / 74;
    field.delay = max(0, out - 150) / 1700;
    return true;
  },
};

/** Meetings: each ring is one source. The rings stay where they interlock. */
export const ringsMotion: Motion = {
  ...none,
  swing: 34,
  speed: 6,
  speed2: 8,
  at(x, y, band, field) {
    const right = band.part === "right";
    const fromX = x - (right ? 920 : 616);
    const fromY = y - 512;
    const radius = hypot(fromX, fromY) || 1;
    const angle = abs(atan2(fromY, right ? -fromX : fromX));
    const side = fromY > 0 ? 1 : -1;
    const strength = ease(1.1, 2, angle);
    const away = PI - angle;
    field.dx = fromX / radius;
    field.dy = fromY / radius;
    field.slim = -0.12 * strength;
    field.full = 0.55 * strength;
    field.ripple = strength * 0.62;
    field.phase = QUARTER - side * 6 * away;
    field.ripple2 = strength * 0.38;
    field.phase2 = QUARTER + side * 9 * away;
    field.delay = away * 0.09;
    return true;
  },
};

/** Ribbons that carry sound from left to right and calm down into text. */
export const flowMotion: Motion = {
  ...none,
  swing: 40,
  speed: 5.4,
  at(x, y, band, field) {
    if (band.part === "still") return false;
    if (band.part !== "sound") {
      // The page trembles along and holds still where its corner is folded.
      const fromX = x - 768;
      const fromY = y - 512;
      const radius = hypot(fromX, fromY) || 1;
      field.dx = fromX / radius;
      field.dy = fromY / radius;
      field.ripple = 0.42 * ease(120, 420, hypot(x - 1070, y - 170));
      field.phase = -atan2(fromY, fromX) * 5;
      field.delay = radius / 1800;
      return true;
    }
    field.dx = 0;
    field.dy = 1;
    field.ripple = 1 - ease(560, 940, x);
    field.full = 0.25 * field.ripple;
    field.phase = x / 90;
    field.delay = max(0, x) / 2600;
    return true;
  },
};

/** Frames and arcs breathe outwards from their centre. */
export const breathMotion: Motion = {
  ...none,
  swing: 22,
  spread: 2.2,
  speed: 5.6,
  at(x, y, band, field) {
    if (band.part === "still") return false;
    const fromX = x - 768;
    const fromY = y - 512;
    const radius = hypot(fromX, fromY) || 1;
    field.dx = fromX / radius;
    field.dy = fromY / radius;
    field.ripple = 1;
    field.full = 0.35;
    field.phase = atan2(fromY, fromX) * 4 + radius / 100;
    field.delay = radius / 1800;
    return true;
  },
};
