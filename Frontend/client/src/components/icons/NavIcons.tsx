import { createLucideIcon } from "lucide-react";

// One family with the ribbon signs: a strong line, one or two finer strings
// beside it, and a real gap wherever one line passes under another. They keep
// the 24-unit grid, the props and the accessibility semantics of Lucide icons.
// The class names are the parts that NavIcons.css moves while the pointer rests
// on the surrounding link.
const STRING = { strokeWidth: "1", opacity: "0.5" };

export const MicrophoneIcon = createLucideIcon("scriber-microphone", [
  ["rect", { x: "8.25", y: "2.25", width: "7.5", height: "12", rx: "3.75", className: "icon-lift", key: "capsule" }],
  ["path", { d: "M12 5.75v5", ...STRING, className: "icon-lift", key: "string" }],
  ["path", { d: "M5 11a7 7 0 0 0 14 0M12 18v3.5M9 21.5h6", key: "stand" }],
]);

export const MeetingsIcon = createLucideIcon("scriber-meetings", [
  ["path", { d: "M14.01 7.96A6.75 6.75 0 1 1 9.45 5.3", className: "icon-from-left", key: "left" }],
  ["path", { d: "M9.99 16.04A6.75 6.75 0 1 1 14.55 18.7", className: "icon-from-right", key: "right" }],
  ["path", { d: "M7.18 15.9A4.15 4.15 0 0 1 7.18 8.1", ...STRING, className: "icon-from-left", key: "left-string" }],
  [
    "path",
    { d: "M16.82 8.1A4.15 4.15 0 0 1 16.82 15.9", ...STRING, className: "icon-from-right", key: "right-string" },
  ],
]);

export const FileIcon = createLucideIcon("scriber-file", [
  ["path", { d: "M4.75 9.8V5.5a3 3 0 0 1 3-3H13l6.25 6.25v9.75a3 3 0 0 1-3 3h-8.5a3 3 0 0 1-3-3v-.2", key: "page" }],
  ["path", { d: "M13 2.5v4.25a2 2 0 0 0 2 2h4.25", key: "fold" }],
  [
    "path",
    {
      d: "M1.5 13.25c2.6 0 3 2.25 5 2.25 2.7 0 2.9-3.75 5.2-3.75 1.9 0 2.1 1.8 3.8 2",
      className: "icon-shift",
      key: "wave",
    },
  ],
  ["path", { d: "M8.75 17.75h6.5", ...STRING, key: "string" }],
]);

export const YouTubeIcon = createLucideIcon("scriber-youtube", [
  ["rect", { x: "2.25", y: "4.75", width: "19.5", height: "14.5", rx: "4.5", key: "frame" }],
  ["path", { d: "M5 12.5v-3a2 2 0 0 1 2-2h2.5M19 11.5v3a2 2 0 0 1-2 2h-2.5", ...STRING, key: "string" }],
  [
    "path",
    { d: "M10.25 9.25v5.5L15 12Z", fill: "currentColor", strokeWidth: "1.25", className: "icon-swell", key: "play" },
  ],
]);

export const PodcastsIcon = createLucideIcon("scriber-podcasts", [
  ["path", { d: "M5.31 17.27A9 9 0 1 1 18.69 17.27", className: "icon-wave-far", key: "far" }],
  ["path", { d: "M7.06 14.84A6.1 6.1 0 1 1 16.94 14.84", ...STRING, className: "icon-wave-near", key: "string" }],
  ["circle", { cx: "12", cy: "11.25", r: "2.15", key: "source" }],
  ["path", { d: "M7.6 11a4.4 4.4 0 0 0 8.8 0M12 15.4v5.85M9.25 21.25h5.5", key: "stand" }],
]);

export const SettingsIcon = createLucideIcon("scriber-settings", [
  [
    "path",
    {
      d: "M10.48 3.2Q10.7 2.34 11.58 2.34L12.42 2.34Q13.3 2.34 13.52 3.2L13.73 4Q13.95 4.86 14.54 5.1L15.08 5.33Q15.67 5.57 16.43 5.12L17.15 4.7Q17.92 4.25 18.54 4.87L19.13 5.46Q19.75 6.08 19.3 6.85L18.88 7.57Q18.43 8.33 18.67 8.92L18.9 9.46Q19.14 10.05 20 10.27L20.8 10.48Q21.66 10.7 21.66 11.58L21.66 12.42Q21.66 13.3 20.8 13.52L20 13.73Q19.14 13.95 18.9 14.54L18.67 15.08Q18.43 15.67 18.88 16.43L19.3 17.15Q19.75 17.92 19.13 18.54L18.54 19.13Q17.92 19.75 17.15 19.3L16.43 18.88Q15.67 18.43 15.08 18.67L14.54 18.9Q13.95 19.14 13.73 20L13.52 20.8Q13.3 21.66 12.42 21.66L11.58 21.66Q10.7 21.66 10.48 20.8L10.27 20Q10.05 19.14 9.46 18.9L8.92 18.67Q8.33 18.43 7.57 18.88L6.85 19.3Q6.08 19.75 5.46 19.13L4.87 18.54Q4.25 17.92 4.7 17.15L5.12 16.43Q5.57 15.67 5.33 15.08L5.1 14.54Q4.86 13.95 4 13.73L3.2 13.52Q2.34 13.3 2.34 12.42L2.34 11.58Q2.34 10.7 3.2 10.48L4 10.27Q4.86 10.05 5.1 9.46L5.33 8.92Q5.57 8.33 5.12 7.57L4.7 6.85Q4.25 6.08 4.87 5.46L5.46 4.87Q6.08 4.25 6.85 4.7L7.57 5.12Q8.33 5.57 8.92 5.33L9.46 5.1Q10.05 4.86 10.27 4Z",
      className: "icon-turn",
      key: "gear",
    },
  ],
  [
    "path",
    {
      d: "M7.47 9.89A5 5 0 0 1 14.87 7.9M16.53 14.11A5 5 0 0 1 9.13 16.1",
      ...STRING,
      className: "icon-turn",
      key: "string",
    },
  ],
  ["circle", { cx: "12", cy: "12", r: "2.4", key: "hub" }],
]);

export const ConsoleIcon = createLucideIcon("scriber-console", [
  ["rect", { x: "2.75", y: "4", width: "18.5", height: "16", rx: "3.5", key: "frame" }],
  ["path", { d: "M6.5 7.4h11", ...STRING, key: "string" }],
  ["path", { d: "M7.25 11l2.9 2.6-2.9 2.6", className: "icon-shift", key: "prompt" }],
  ["path", { d: "M13 16.2h3.75", className: "icon-blink", key: "cursor" }],
]);

export const SearchIcon = createLucideIcon("scriber-search", [
  ["circle", { cx: "10.75", cy: "10.75", r: "7.25", key: "lens" }],
  ["path", { d: "M16 16l5.25 5.25", key: "handle" }],
  ["path", { d: "M6.31 11.94A4.6 4.6 0 0 1 11.94 6.31", ...STRING, key: "string" }],
]);

export const SpeechIcon = createLucideIcon("scriber-speech", [
  ["path", { d: "M3 10v4M9 5v14M15 6v12M21 10v4", className: "icon-bars", key: "bars" }],
  ["path", { d: "M6 8v8M12 3v18M18 7v10", ...STRING, className: "icon-bars-between", key: "strings" }],
]);

export const VocabularyIcon = createLucideIcon("scriber-vocabulary", [
  ["path", { d: "M3 5.5h13.5M3 11h7", key: "lines" }],
  ["path", { d: "M3 16.5h4", ...STRING, className: "icon-shift", key: "string" }],
  ["path", { d: "M10.25 15.75l4 4L21.5 9.25", className: "icon-lift", key: "check" }],
]);

export const MeetingControlsIcon = createLucideIcon("scriber-meeting-controls", [
  ["path", { d: "M2.5 7h10M19.5 7h2M2.5 17h2M11.5 17h10", key: "tracks" }],
  ["circle", { cx: "16", cy: "7", r: "3.25", className: "icon-from-right", key: "upper" }],
  ["circle", { cx: "8", cy: "17", r: "3.25", className: "icon-from-left", key: "lower" }],
]);

export const SummaryIcon = createLucideIcon("scriber-summary", [
  [
    "path",
    {
      d: "M12 2.5c.9 5.2 4.3 8.6 9.5 9.5-5.2.9-8.6 4.3-9.5 9.5-.9-5.2-4.3-8.6-9.5-9.5 5.2-.9 8.6-4.3 9.5-9.5Z",
      className: "icon-swell",
      key: "star",
    },
  ],
  ["path", { d: "M15.8 3.2c.7 2.5 2.5 4.3 5 5M8.2 20.8c-.7-2.5-2.5-4.3-5-5", ...STRING, key: "strings" }],
]);

export const KeyIcon = createLucideIcon("scriber-key", [
  ["circle", { cx: "8", cy: "16", r: "5.25", className: "icon-unlock", key: "bow" }],
  ["path", { d: "M11.75 12.25L20.75 3.25M17 7l3 3M13.75 10.25l2 2", className: "icon-unlock", key: "shaft" }],
  ["path", { d: "M8 18.6a2.6 2.6 0 0 1 0-5.2", ...STRING, className: "icon-unlock", key: "string" }],
]);

export const GlobeIcon = createLucideIcon("scriber-globe", [
  ["circle", { cx: "12", cy: "12", r: "9.4", key: "rim" }],
  ["path", { d: "M12 2.6c-4.7 5-4.7 13.8 0 18.8 4.7-5 4.7-13.8 0-18.8", className: "icon-spin", key: "meridian" }],
  ["path", { d: "M4.9 8.7c4.6 1.7 9.6 1.7 14.2 0M4.9 14.6c4.6 1.7 9.6 1.7 14.2 0", ...STRING, key: "strings" }],
]);

export const UpdateIcon = createLucideIcon("scriber-update", [
  [
    "path",
    {
      d: "M3.38 10.48A8.75 8.75 0 0 1 19.5 7.49M20.62 13.52A8.75 8.75 0 0 1 4.5 16.51",
      className: "icon-turn",
      key: "arcs",
    },
  ],
  ["path", { d: "M19.5 2.75v4.75h-4.75M4.5 21.25v-4.75h4.75", className: "icon-turn", key: "heads" }],
  [
    "path",
    {
      d: "M6.2 10.11A6.1 6.1 0 0 1 13.27 6.03M17.8 13.89A6.1 6.1 0 0 1 10.73 17.97",
      ...STRING,
      className: "icon-turn",
      key: "strings",
    },
  ],
]);
