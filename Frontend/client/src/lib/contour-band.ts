type Point = [x: number, y: number];
type Cubic = [...Point, ...Point, ...Point];
type Curve = [...Point, ...Cubic, ...Cubic];

function curve([x, y, ...controls]: number[], start = "M") {
  return `${start}${x} ${y}C${controls.join(" ")}`;
}

/** Interpolate the fine lines between two Bézier contours once, at module load. */
export function contourBand(top: Curve, bottom: Curve, lines: number) {
  const edge = curve(top);
  const reverse: number[] = [];
  for (let i = bottom.length - 2; i >= 0; i -= 2) reverse.push(bottom[i], bottom[i + 1]);

  const face = `${edge}${curve(reverse, "L")}Z`;
  const engraving = Array.from({ length: lines }, (_, index) => {
    const t = (index + 1) / (lines + 1);
    return curve(top.map((value, i) => Math.round((value + t * (bottom[i] - value)) * 10) / 10));
  }).join("");
  return { face, edge, engraving };
}
