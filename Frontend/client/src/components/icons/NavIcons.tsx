import { createLucideIcon } from "lucide-react";

// Use the same 24-unit viewBox, stroke defaults and accessibility semantics as
// the other navigation icons. A solid play mark stays legible at sidebar size.
export const YouTubeIcon = createLucideIcon("youtube", [
  ["rect", { x: "2", y: "4.5", width: "20", height: "15", rx: "4", key: "frame" }],
  ["path", { d: "M9.75 8.5 16 12l-6.25 3.5Z", fill: "currentColor", stroke: "none", key: "play" }],
]);

// Stop the calendar edges short of the dial so the strokes never touch.
export const MeetingsIcon = createLucideIcon("meetings", [
  ["path", { d: "M8 2v4m7-4v4M3 9h17M9 20H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h13a2 2 0 0 1 2 2v3.5", key: "calendar" }],
  ["circle", { cx: "17", cy: "17", r: "5", key: "dial" }],
  ["path", { d: "M17 14.5V17l1.75 1", strokeWidth: "1.65", key: "hands" }],
]);
