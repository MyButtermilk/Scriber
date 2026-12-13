// Both fans share one envelope. Stagger the control points along the ribbon
// so a syllable travels through the strands without moving the button.
export function ribbonPaths(level: number, phase: number) {
  const offset = (angle: number, amplitude: number) => Math.round(10 * level * Math.sin(angle) * amplitude) / 10;
  const left = offset(phase, 20);
  const right = offset(phase - 2.4, 19);
  const drift = offset(phase * 0.63, 12);
  const rise = offset(phase - 1.15, 10);

  // Bring every control point back to its own horizontal rail in silence.
  // Quantize subpixels so the path strings stay small at fractional levels.
  const y = (rail: number, peak: number) => Math.round((rail + level * (peak - rail)) * 10) / 10;
  const back = Array.from({ length: 10 }, (_, i) => {
    const rail = 75 + i * 0.1;
    return `M-8 ${y(rail, 36 + i * 3 - rise)} C43 ${y(rail, 150 - i * 3 - left)} 82 ${y(rail, 137 - i * 3 - rise)} 135 ${y(rail, 71)}
      S247 ${y(rail, 22)} 289 ${y(rail, 74 + i * 2 - right / 2)} S363 ${y(rail, 155 - i * 11 + rise)} 410 ${y(rail, 77)}`;
  });
  const front = Array.from({ length: 17 }, (_, i) => {
    const t = i / 16;
    const spread = t - 0.5;
    const rail = i < 10 ? 80 + t : 84 + t;
    return `M-6 ${y(rail, 89 + 31 * t + rise)}
      C36 ${y(rail, -6 + 149 * t + left + 14 * spread)} 66 ${y(rail, 42 + 62 * t + left)} ${98 + drift} ${y(rail, 76 + t * 7 + rise)}
      S164 ${y(rail, 141 - 129 * t - left - 14 * spread)} 207 ${y(rail, 79)}
      S264 ${y(rail, 18 + 123 * t + right + 8 * spread)} ${305 - drift} ${y(rail, 73 + t * 8 - rise)}
      S361 ${y(rail, 152 - 138 * t - right - 8 * spread)} 408 ${y(rail, 54 + 10 * t + right)}`;
  });
  return { back, front };
}

export const restingRibbon = ribbonPaths(0, 0);
