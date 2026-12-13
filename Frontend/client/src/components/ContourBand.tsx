import type { contourBand } from "@/lib/contour-band";

type Props = {
  className: string;
  shape: ReturnType<typeof contourBand>;
  paint: string;
};

export function ContourBand({ className, shape, paint }: Props) {
  return (
    <g className={className}>
      <path d={shape.face} fill={`url(#${paint})`} />
      <path d={shape.engraving} stroke="currentColor" strokeWidth=".55" opacity=".53" />
      <path d={shape.edge} stroke="currentColor" strokeWidth="1.1" />
    </g>
  );
}
