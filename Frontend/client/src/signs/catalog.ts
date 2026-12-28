import { breathMotion, flowMotion, ringsMotion, voiceMotion } from "./motion";
import { arc, coil, ellipse, frame, twist } from "./shapes";
import type { Band, Ink, Matrix, Sign } from "./types";

const HALF_TURN: Matrix = [-1, 0, 0, -1, 1536, 1024];
const voiceBands: Band[] = [
  {
    ink: "near",
    strings: 13,
    edges: ["M-77 540C111 639 192 261 396 360S500 497 649 512", "M-77 636C184 785 238 394 434 469S572 512 649 512"],
    shade: [
      [0, 0.36],
      [0.34, 0.8],
      [0.62, 0.6],
      [1, 1],
    ],
  },
  {
    ink: "far",
    strings: 15,
    edges: ["M-77 360C154 245 230 583 426 546S545 493 649 512", "M-77 521C100 413 230 775 465 599S580 518 649 512"],
    shade: [
      [0, 0.72],
      [0.3, 0.68],
      [0.58, 0.36],
      [0.84, 0.68],
      [1, 0.95],
    ],
  },
  {
    ink: "spark",
    strings: 3,
    edges: ["M-77 689C161 707 223 475 453 490S572 506 649 512", "M-77 734C200 731 238 494 453 508S572 510 649 512"],
    shade: [
      [0, 0.32],
      [0.6, 0.62],
      [1, 1],
    ],
  },
];

export const liveSign: Sign = {
  name: "live",
  motion: voiceMotion,
  art: {
    bands: [...voiceBands, ...voiceBands.map((band) => ({ ...band, at: HALF_TURN }))],
    threads:
      "M-58 602C169 608 196 258 399 329S480 487 676 515M-77 543C200 549 269 199 495 326S584 487 699 518" +
      "M872 518C1133 410 1225 779 1609 670M906 518C1237 496 1213 822 1624 707",
    fade: [768, 512, 196, 262],
    // The microphone button lies on top. Its ring swells with the voice.
    cores: [{ x: 768, y: 512, radius: 0, ring: 198 }],
  },
};

// Every loop shows its bright front where it lies towards the viewer and its
// dark back where it turns away.
const ring = (x: number, start: number, ink: Ink, part: string): Band[] =>
  coil(
    {
      strings: 14,
      center: arc(x, 512, 268, start, start + 360),
      width: [
        [0, 128],
        [0.18, 58],
        [0.42, 176],
        [0.7, 54],
        [0.88, 120],
        [1, 128],
      ],
    },
    {
      ink,
      part,
      opens: [0.09, 0.26],
      fold: [0.61, 0.78],
      shade: [
        [0.09, 0.5],
        [0.3, 0.95],
        [0.5, 0.8],
        [0.78, 0.5],
      ],
    },
    {
      ink,
      part,
      light: -1,
      shade: [
        [0.61, 0.08],
        [0.84, 0.36],
        [1, 0.3],
        [1.26, 0.12],
      ],
    },
  );

export const meetingsSign: Sign = {
  name: "meetings",
  motion: ringsMotion,
  others: "right",
  art: {
    bands: [...ring(616, 90, "near", "left"), ...ring(920, 270, "far", "right")],
    // The left ring passes over the right one below and under it above.
    over: [[0, 0.276, 0.7, 2, 3]],
    threads: arc(590, 420, 330, 150, 318) + arc(960, 600, 330, -32, 140),
    cores: [{ x: 768, y: 512, radius: 32, ring: 50, response: "pulse" }],
  },
};

const page = "M1070 330V796A108 108 0 0 1 962 904H578A108 108 0 0 1 470 796V228A108 108 0 0 1 578 120H884";
export const fileSign: Sign = {
  name: "file",
  motion: flowMotion,
  art: {
    bands: [
      ...twist(
        {
          strings: 9,
          center: page,
          width: [
            [0, 58],
            [0.16, 50],
            [0.38, 138],
            [0.62, 44],
            [0.86, 118],
            [1, 78],
          ],
        },
        [
          {
            ink: "near",
            light: -1,
            fold: [0.12, 0.27],
            flip: true,
            shade: [
              [0, 0.5],
              [0.26, 0.2],
            ],
          },
          {
            ink: "near",
            fold: [0.55, 0.7],
            shade: [
              [0.12, 0.4],
              [0.32, 0.92],
              [0.46, 0.7],
              [0.7, 0.4],
            ],
          },
          {
            ink: "near",
            light: -1,
            shade: [
              [0.55, 0.16],
              [0.74, 0.4],
              [0.86, 0.86],
              [1, 0.6],
            ],
          },
        ],
      ),
      {
        ink: "far",
        strings: 12,
        light: -1,
        edges: ["M868 70L1120 346", "M868 70V254A92 92 0 0 0 960 346H1120"],
        shade: [
          [0, 1],
          [0.5, 0.86],
          [1, 0.6],
        ],
        part: "still",
      },
      ...twist(
        {
          strings: 13,
          center: "M20 566C70 566 110 462 190 462S300 668 404 668S500 396 594 396S690 560 772 560",
          width: [
            [0, 0],
            [0.2, 96],
            [0.4, 44],
            [0.55, 110],
            [0.7, 58],
            [0.86, 46],
            [1, 4],
          ],
        },
        [
          {
            ink: "core",
            part: "sound",
            fold: [0.28, 0.44],
            shade: [
              [0, 0.4],
              [0.2, 0.86],
              [0.44, 0.5],
            ],
          },
          {
            ink: "core",
            part: "sound",
            light: -1,
            fold: [0.58, 0.72],
            flip: true,
            shade: [
              [0.28, 0.1],
              [0.5, 0.42],
              [0.72, 0.24],
            ],
          },
          {
            ink: "core",
            part: "sound",
            shade: [
              [0.58, 0.5],
              [0.78, 0.92],
              [1, 0.8],
            ],
          },
        ],
      ),
      ...[470, 530, 590, 650].map((y, line): Band => ({
        ink: "core",
        strings: 0,
        line,
        part: "still",
        center: `M772 ${y}H${[966, 966, 930, 884][line]}`,
        width: 7,
        shade: [
          [0, 0.8],
          [1, 0.5],
        ],
      })),
    ],
    threads: arc(640, 330, 300, 170, 300) + arc(950, 720, 300, -40, 120),
  },
};

// Two halves meet in opposite corners and swell around the other two.
const loop = (center: string, wide: number, first: Ink, second: Ink, strings = 12): Band[] =>
  coil(
    {
      strings,
      center,
      width: [
        [0, wide * 0.72],
        [0.15, wide],
        [0.35, wide * 0.36],
        [0.65, wide],
        [0.85, wide * 0.36],
        [1, wide * 0.72],
      ],
    },
    {
      ink: second,
      light: -1,
      opens: [0.27, 0.43],
      fold: [0.77, 0.93],
      flip: true,
      shade: [
        [0.27, 0.2],
        [0.5, 0.56],
        [0.66, 0.92],
        [0.8, 0.5],
        [0.93, 0.34],
      ],
    },
    {
      ink: first,
      shade: [
        [0.77, 0.24],
        [0.93, 0.6],
        [1, 0.8],
        [1.12, 0.96],
        [1.26, 0.5],
        [1.43, 0.34],
      ],
    },
  );

export const youtubeSign: Sign = {
  name: "youtube",
  motion: breathMotion,
  art: {
    bands: loop(frame(768, 512, 424, 296, 210), 156, "far", "near"),
    threads: arc(520, 370, 300, 150, 300) + arc(1020, 660, 300, -30, 120),
    cores: [
      {
        x: 768,
        y: 512,
        radius: 120,
        ring: 162,
        shells: 4,
        response: "play",
        d: "M-73 -106A28 28 0 0 1 -31 -131L123 -28A33 33 0 0 1 123 28L-31 131A28 28 0 0 1 -73 106Z",
      },
    ],
  },
};

const wave = (radius: number, from: number, to: number, width: number, ink: Ink, strings: number): Band[] =>
  twist(
    {
      strings,
      center: arc(768, 548, radius, from, to),
      width: [
        [0, 0],
        [0.13, width * 0.62],
        [0.27, width * 0.34],
        [0.5, width * 1.24],
        [0.73, width * 0.34],
        [0.87, width * 0.62],
        [1, 0],
      ],
    },
    [
      {
        ink,
        light: -1,
        fold: [0.19, 0.35],
        flip: true,
        shade: [
          [0, 0.6],
          [0.12, 0.44],
          [0.35, 0.14],
        ],
      },
      {
        ink,
        fold: [0.65, 0.81],
        shade: [
          [0.19, 0.34],
          [0.42, 0.95],
          [0.6, 0.8],
          [0.81, 0.4],
        ],
      },
      {
        ink,
        light: -1,
        shade: [
          [0.65, 0.14],
          [0.88, 0.44],
          [1, 0.6],
        ],
      },
    ],
  );

const brass = { ink: "near", part: "still", strings: 0 } as const;
const pedestal = (top: number, base: number, radius: number, width: number): Band[] => [
  {
    ...brass,
    center: `M768 ${top}V${base}`,
    width,
    shade: [
      [0, 0.42],
      [0.5, 0.76],
      [1, 0.55],
    ],
  },
  { ...brass, center: `M${768 - radius} ${base}H${768 + radius}`, width: width - 2 },
];

// The yoke meets the progress ring at two pivots.
const podcastStand: Band[] = [
  ...pedestal(708, 900, 96, 18),
  { ...brass, center: "M608 536V548A160 160 0 0 0 928 548V536", width: 14 },
  { ...brass, center: "M608 548H640", width: 12 },
  { ...brass, center: "M896 548H928", width: 12 },
];

export const podcastsSign: Sign = {
  name: "podcasts",
  motion: breathMotion,
  art: {
    bands: [...podcastStand, ...wave(410, 148, 392, 112, "near", 12), ...wave(262, 142, 398, 90, "far", 9)],
    threads: arc(560, 400, 340, 160, 310) + arc(1000, 600, 320, -60, 90),
    cores: [{ x: 768, y: 548, radius: 84, ring: 128, shells: 4, response: "microphone" }],
  },
};

export const consoleSign: Sign = {
  name: "console",
  motion: breathMotion,
  art: {
    bands: [
      {
        ink: "near",
        part: "still",
        strings: 7,
        center: "M530 370L728 486A32 32 0 0 1 728 538L530 654",
        width: [
          [0, 6],
          [0.24, 58],
          [0.5, 66],
          [0.76, 58],
          [1, 6],
        ],
        shade: [
          [0, 0.7],
          [0.3, 1],
          [0.5, 0.6],
          [0.7, 0.8],
          [1, 0.6],
        ],
      },
      ...loop(frame(768, 512, 456, 268, 112), 132, "far", "near"),
    ],
    threads: arc(520, 370, 310, 150, 300) + arc(1020, 660, 310, -30, 120),
    cores: [{ x: 930, y: 512, radius: 100, d: "M-9 -92A9 9 0 0 1 9 -92V92A9 9 0 0 1 -9 92Z" }],
  },
};

const microphoneSign: Sign = {
  name: "transcription",
  motion: breathMotion,
  art: {
    bands: [
      ...pedestal(790, 926, 132, 28),
      { ...brass, center: "M460 444H580", width: 20 },
      { ...brass, center: "M956 444H1076", width: 20 },
      {
        ink: "far",
        strings: 4,
        center: "M460 406V482A308 308 0 0 0 1076 482V406",
        width: [
          [0, 26],
          [0.24, 50],
          [0.5, 36],
          [0.76, 50],
          [1, 26],
        ],
      },
      ...loop(frame(768, 398, 172, 274, 172), 118, "near", "near"),
    ],
    threads: arc(560, 400, 330, 160, 300) + arc(1000, 620, 320, -60, 80),
    cores: [{ x: 768, y: 398, radius: 26, ring: 44, response: "pulse" }],
  },
};

const BARS = [150, 330, 560, 400, 720, 860, 620, 740, 440, 280, 130];
const providersSign: Sign = {
  name: "providers",
  motion: breathMotion,
  art: {
    bands: BARS.map((height, index): Band => {
      const x = 768 + (index - 5) * 98;
      return {
        ink: index % 2 ? "far" : "near",
        control: 0,
        strings: 5,
        center: `M${x} ${512 - height / 2}V${512 + height / 2}`,
        width: [
          [0, 0],
          [0.5, 66],
          [1, 0],
        ],
        light: index % 2 ? 1 : -1,
        shade: [
          [0, 0.4],
          [0.5, index % 2 ? 0.7 : 0.98],
          [1, 0.4],
        ],
      };
    }),
    threads: arc(534, 444, 362, 157, 280) + arc(1002, 580, 362, -23, 100),
    cores: [{ x: 768, y: 512, radius: 24, ring: 44, response: "meter" }],
  },
};

const wordsSign: Sign = {
  name: "cleanup",
  motion: breathMotion,
  art: {
    bands: [
      ...[300, 440, 580, 720].map((y, index): Band => ({
        ink: "core",
        line: index,
        part: "still",
        strings: 0,
        center: `M330 ${y}H${[900, 780, 620, 700][index]}`,
        width: 8,
        shade: [
          [0, 0.75],
          [1, 0.4],
        ],
      })),
      ...twist(
        {
          strings: 10,
          center: "M584 500C660 540 736 620 770 718C846 520 1010 344 1236 226",
          width: [
            [0, 0],
            [0.18, 76],
            [0.33, 48],
            [0.62, 116],
            [1, 0],
          ],
        },
        [
          {
            ink: "far",
            light: -1,
            fold: [0.24, 0.42],
            flip: true,
            shade: [
              [0, 0.5],
              [0.18, 0.86],
              [0.42, 0.2],
            ],
          },
          {
            ink: "near",
            shade: [
              [0.24, 0.3],
              [0.6, 0.96],
              [0.82, 0.6],
              [1, 1],
            ],
          },
        ],
      ),
    ],
    threads: arc(560, 460, 360, 150, 290) + arc(960, 580, 360, -30, 100),
    cores: [{ x: 1258, y: 210, radius: 20, ring: 38, response: "spark" }],
  },
};

const summarizationSign: Sign = {
  name: "summarization",
  motion: breathMotion,
  art: {
    bands: twist(
      {
        strings: 17,
        center:
          "M768 96C786 330 950 494 1184 512C950 530 786 694 768 928C750 694 586 530 352 512C586 494 750 330 768 96",
        width: [
          [0, 0],
          [0.125, 132],
          [0.25, 0],
          [0.375, 132],
          [0.5, 0],
          [0.625, 132],
          [0.75, 0],
          [0.875, 132],
          [1, 0],
        ],
      },
      [
        {
          ink: "near",
          fold: [0.24, 0.26],
          shade: [
            [0, 0.8],
            [0.12, 0.96],
            [0.26, 0.5],
          ],
        },
        {
          ink: "far",
          light: -1,
          fold: [0.49, 0.51],
          shade: [
            [0.24, 0.6],
            [0.38, 0.7],
            [0.51, 0.4],
          ],
        },
        {
          ink: "near",
          light: -1,
          fold: [0.74, 0.76],
          shade: [
            [0.49, 0.5],
            [0.62, 0.84],
            [0.76, 0.5],
          ],
        },
        {
          ink: "far",
          shade: [
            [0.74, 0.6],
            [0.88, 0.94],
            [1, 0.8],
          ],
        },
      ],
    ),
    threads: arc(620, 380, 330, 150, 290) + arc(920, 640, 330, -30, 110),
    cores: [{ x: 768, y: 512, radius: 34, ring: 58, response: "spark" }],
  },
};

const keysSign: Sign = {
  name: "api-keys",
  motion: breathMotion,
  art: {
    bands: [
      {
        ink: "far",
        part: "still",
        control: 0,
        strings: 13,
        center: "M690 512H1290",
        width: [
          [0, 104],
          [0.5, 64],
          [1, 0],
        ],
        shade: [
          [0, 0.3],
          [0.3, 0.95],
          [0.6, 0.6],
          [1, 0.9],
        ],
      },
      ...[1000, 1096, 1192].map((x, index): Band => ({
        ink: "near",
        part: "still",
        control: 0,
        strings: 4,
        center: `M${x} 516V${[680, 628, 662][index]}`,
        width: [
          [0, 48],
          [1, 30],
        ],
        shade: [
          [0, 0.4],
          [0.5, 0.95],
          [1, 0.7],
        ],
      })),
      ...loop(ellipse(520, 512, 210, 210), 140, "near", "far"),
    ],
    threads: arc(440, 420, 310, 140, 290) + arc(900, 420, 340, 220, 350),
    cores: [{ x: 520, y: 512, radius: 30, ring: 52, response: "key" }],
  },
};

const languageSign: Sign = {
  name: "language",
  motion: breathMotion,
  art: {
    bands: [
      {
        ink: "far",
        strings: 13,
        center: "M426 372C600 412 936 412 1110 372",
        width: [
          [0, 0],
          [0.3, 60],
          [0.5, 34],
          [0.7, 60],
          [1, 0],
        ],
        shade: [
          [0, 0.4],
          [0.3, 0.8],
          [0.5, 0.4],
          [0.7, 0.9],
          [1, 0.5],
        ],
      },
      {
        ink: "far",
        strings: 13,
        center: "M426 652C600 612 936 612 1110 652",
        width: [
          [0, 0],
          [0.3, 60],
          [0.5, 34],
          [0.7, 60],
          [1, 0],
        ],
        shade: [
          [0, 0.4],
          [0.3, 0.8],
          [0.5, 0.4],
          [0.7, 0.9],
          [1, 0.5],
        ],
      },
      ...loop(ellipse(768, 512, 152, 346), 84, "far", "near", 8).map((band) => ({ ...band, control: 0 })),
      ...loop(ellipse(768, 512, 366, 366), 140, "near", "far"),
    ],
    threads: arc(560, 370, 330, 150, 290) + arc(980, 660, 330, -30, 110),
    cores: [{ x: 768, y: 512, radius: 28, ring: 48, response: "meridian" }],
  },
};

const turn = (from: number, ink: Ink): Band[] => [
  ...twist(
    {
      strings: 7,
      center: arc(768, 512, 320, from, from + 128),
      width: [
        [0, 0],
        [0.3, 84],
        [0.56, 60],
        [0.86, 84],
        [1, 64],
      ],
    },
    [
      {
        ink,
        light: -1,
        fold: [0.4, 0.6],
        flip: true,
        shade: [
          [0, 0.6],
          [0.28, 0.6],
          [0.6, 0.2],
        ],
      },
      {
        ink,
        shade: [
          [0.4, 0.4],
          [0.8, 0.9],
          [1, 0.4],
        ],
      },
    ],
  ),
  {
    ink,
    strings: 9,
    center: arc(768, 512, 320, from + 126, from + 154),
    width: [
      [0, 168],
      [1, 0],
    ],
    shade: [
      [0, 0.8],
      [0.5, 1],
      [1, 0.8],
    ],
  },
];
const updatesSign: Sign = {
  name: "updates",
  motion: breathMotion,
  art: {
    bands: [...turn(192, "near"), ...turn(12, "far")].map((band) => ({ ...band, control: 0 })),
    threads: arc(600, 400, 340, 150, 290) + arc(940, 630, 340, -30, 110),
    cores: [{ x: 768, y: 512, radius: 30, ring: 52, response: "turn" }],
  },
};

/** A slider: the lane runs under its ring on the left and over it on the right. */
const slider = (x: number, y: number, ink: Ink, ring: Ink, control: number): Band[] => {
  const at = (x - 290) / 956;
  const [under, over] = twist(
    {
      strings: 9,
      center: `M290 ${y}H1246`,
      width: [
        [0, 0],
        [at * 0.5, 76],
        [at, 34],
        [(1 + at) / 2, 76],
        [1, 0],
      ],
    },
    [
      {
        ink,
        fold: [at - 0.03, at + 0.03],
        shade: [
          [0, 0.85],
          [at * 0.6, 0.6],
          [at + 0.03, 0.3],
        ],
      },
      {
        ink,
        light: -1,
        shade: [
          [at - 0.03, 0.3],
          [(1 + at) / 2, 0.95],
          [1, 0.7],
        ],
      },
    ],
  );
  const knob = loop(ellipse(x, y, 118, 118), 78, ring, ring, 7);
  return [under, ...knob.map((band) => ({ ...band, control })), over];
};
const meetingSettingsSign: Sign = {
  name: "meeting-settings",
  motion: breathMotion,
  art: {
    bands: [...slider(944, 356, "near", "far", 0), ...slider(592, 668, "far", "near", 1)],
    threads: arc(560, 420, 350, 150, 280) + arc(980, 610, 350, -30, 100),
    cores: [
      { x: 944, y: 356, radius: 20, ring: 36, response: "slider" },
      { x: 592, y: 668, radius: 20, ring: 36, response: "slider" },
    ],
  },
};

/** The areas of the settings. Recording and meetings keep the colors of their section. */
export const settingsSigns = {
  transcription: microphoneSign,
  providers: providersSign,
  cleanup: wordsSign,
  meetings: meetingSettingsSign,
  summarization: summarizationSign,
  apiKeys: keysSign,
  language: languageSign,
  updates: updatesSign,
} satisfies Record<string, Sign>;
