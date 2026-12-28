export type Matrix = readonly [number, number, number, number, number, number];
export type Ink = "near" | "far" | "spark" | "core";
/** Values along a ribbon: position from 0 to 1, then the value there. */
export type Profile = readonly (readonly [number, number])[];

/** One ribbon: a surface between two edges, engraved with parallel strings. */
export interface Band {
  ink: Ink;
  /** The middle of the ribbon with its width, or both edges drawn by hand. */
  center?: string;
  width?: number | Profile;
  edges?: readonly [string, string];
  /** The part of the width that is visible, from the first to the second edge.
   * Two faces that share a boundary read as one ribbon turning over. */
  slice?: readonly [Profile, Profile];
  /** The stretch of the middle line that exists, from 0 to 1. A closed line may
   * continue past 1 into its beginning. */
  range?: readonly [number, number];
  at?: Matrix;
  /** Engraved strings between the two edges. */
  strings: number;
  /** Thickness of the strings. */
  weight?: number;
  /** Brightness along the ribbon. Without it the light follows the bends. */
  shade?: Profile;
  /** Which edge catches the light: 1 the first, -1 the second. */
  light?: 1 | -1;
  part?: string;
  /** Written in this order while a job reports progress. */
  line?: number;
  /** Index of the gold detail that moves this part when brushed. */
  control?: number;
}

/** A stretch of a band that passes over other bands although it is drawn before
 * them. It is drawn once more, but only where the other bands lie. */
export type Crossing = readonly [band: number, from: number, to: number, ...under: number[]];

export interface Core {
  x: number;
  y: number;
  /** A disc, or the outline of another simple shape around x and y. Zero leaves only the ring. */
  radius?: number;
  d?: string;
  /** Number of nested contours that draw the shape instead of a solid fill. */
  shells?: number;
  /** One short response when the pointer brushes this symbol. */
  response?: "pulse" | "play" | "microphone" | "meter" | "spark" | "slider" | "key" | "meridian" | "turn";
  /** Radius of the ring around it, which fills up with the progress of a job. */
  ring?: number;
}

/** A sign in a 1536 x 1024 space. */
export interface SignArt {
  bands: readonly Band[];
  over?: readonly Crossing[];
  /** Loose hairlines around the ribbons. */
  threads?: string;
  cores?: readonly Core[];
  /** The ribbons dissolve towards this point: x, y, inner and outer radius. */
  fade?: readonly [number, number, number, number];
}

/** How one point of a ribbon answers to sound. The engine evaluates every sign
 * with the same formula:
 *
 *   offset = open * (lift * (rest + reach * level) + swing * level * wave)
 *   width  = 1 + open * (slim + full * level)
 *
 * `level` is the loudness that has travelled `delay` seconds from the source,
 * so the ribbon shows the recent past of the voice instead of a loop. The wave
 * reaches every string of a ribbon at a slightly different moment (`spread`),
 * which lets the strings part and cross while there is sound. */
export interface Field {
  dx: number;
  dy: number;
  lift: number;
  ripple: number;
  phase: number;
  ripple2: number;
  phase2: number;
  slim: number;
  full: number;
  delay: number;
}

export interface Motion {
  rest: number;
  reach: number;
  swing: number;
  /** How far the strings of a ribbon run apart, in radians from edge to edge. */
  spread: number;
  /** Radians per second of the two ripples. */
  speed: number;
  speed2: number;
  /** Returns false when the ribbon stays still. */
  at(x: number, y: number, band: Band, field: Field): boolean;
}

export interface Sign {
  name: string;
  art: SignArt;
  motion?: Motion;
  /** The part that listens to the second channel, the sound of the others. */
  others?: string;
}
