import { useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Search, X } from "lucide-react";
import type { NavIconComponent } from "@/components/icons/NavIcons";
import { isTauriRuntime } from "@/lib/backend";
import { useWorkspaceShortcut } from "@/hooks/use-workspace-shortcut";
import { useI18n } from "@/i18n";
import {
  isSettingsSectionKey,
  SETTINGS_SECTION_IDS,
  SETTINGS_SECTION_KEYS,
  type SettingsSectionKey,
} from "@/lib/settings-presentation";
import { API_CREDENTIAL_SPECS, credentialAnchor } from "./settings-catalog";
import { SETTINGS_SECTION_ICONS } from "./settings-section-icons";

const sections = {
  transcription: { label: "Recording", icon: SETTINGS_SECTION_ICONS.transcription },
  providers: { label: "Speech-to-text", icon: SETTINGS_SECTION_ICONS.providers },
  cleanup: { label: "Vocabulary & cleanup", icon: SETTINGS_SECTION_ICONS.cleanup },
  meetings: { label: "Meetings", icon: SETTINGS_SECTION_ICONS.meetings },
  summarization: { label: "Summarization", icon: SETTINGS_SECTION_ICONS.summarization },
  apiKeys: { label: "API keys", icon: SETTINGS_SECTION_ICONS.apiKeys },
  language: { label: "Language", icon: SETTINGS_SECTION_ICONS.language },
  updates: { label: "App & updates", icon: SETTINGS_SECTION_ICONS.updates },
} satisfies Record<SettingsSectionKey, { label: string; icon: NavIconComponent }>;

type Navigate = (section: SettingsSectionKey, target?: string) => void;

export function SettingsNavigation({ active, onChoose }: { active: SettingsSectionKey; onChoose: Navigate }) {
  const { t } = useI18n();
  const label = t("Settings sections");
  return (
    <nav className="settings-nav" aria-label={label}>
      <select
        value={active}
        aria-label={label}
        onChange={(event) => {
          const section = event.currentTarget.value;
          if (isSettingsSectionKey(section)) onChoose(section);
        }}
      >
        {SETTINGS_SECTION_KEYS.map((section) => (
          <option key={section} value={section}>
            {t(sections[section].label)}
          </option>
        ))}
      </select>
      <div>
        {SETTINGS_SECTION_KEYS.map((section) => {
          const { label, icon: Icon } = sections[section];
          return (
            <a
              key={section}
              href={"#" + SETTINGS_SECTION_IDS[section]}
              aria-current={active === section ? "location" : undefined}
              data-settings-nav-section={section}
              onClick={(event) => {
                if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                onChoose(section);
              }}
            >
              <Icon aria-hidden="true" size={17} />
              {t(label)}
            </a>
          );
        })}
      </div>
    </nav>
  );
}

type Destination = [section: SettingsSectionKey, label: string, anchor: string, keywords?: string];

// The index contains only public display names. Never index the live settings,
// especially key values, microphone names, personal vocabulary or prompts.
const destinations: Destination[] = [
  ["transcription", "Microphone input", "setting-mic", "device mikrofon headset eingabe favorit webcam camera"],
  ["transcription", "Mic always on", "setting-warm", "prewarm leerlauf"],
  ["transcription", "Global hotkey", "setting-hotkey", "taste tastatur tastenkürzel shortcut diktat"],
  ["transcription", "Recording mode", "setting-mode", "toggle push to talk halten umschalten"],
  ["transcription", "Silero voice detection", "setting-silero", "pausen vad"],
  ["transcription", "Stop after silence", "setting-autostop", "automatisch auto stop dauer pause sekunden silence"],
  ["transcription", "Local dictation in Remote Desktop (experimental)", "setting-rdp", "remote desktop rdp mstsc"],
  [
    "transcription",
    "Overlay visualization",
    "setting-overlay",
    "popup live dictation bubble blue wave bars blaue welle balken flamme diktierblase",
  ],
  ["providers", "Speech-to-text provider", "setting-provider-filter", "transkription cloud modelle models stt"],
  [
    "providers",
    "ONNX model",
    "setting-onnx",
    "whisper canary parakeet cohere transcribe 2 q4 local lokal offline download quantization",
  ],
  ["cleanup", "Custom vocabulary", "setting-vocabulary", "fachbegriffe wörterbuch wortliste dictionary namen"],
  [
    "cleanup",
    "Live post-processing",
    "setting-cleanup",
    "glätten bereinigung prompt fallback hotkey tastenkürzel korrektur",
  ],
  ["meetings", "Transcription", "setting-meeting-recording", "sprecher diarization aufnahme"],
  [
    "meetings",
    "Summaries and storage",
    "setting-meeting-storage",
    "analyse speicher audio hotkey shortcut tastenkürzel",
  ],
  ["meetings", "Voice Library", "setting-voices", "speaker stimmen sprecher wiedererkennung"],
  ["meetings", "Outlook calendar", "setting-outlook", "termin microsoft kalender"],
  ["summarization", "Auto-summarize", "setting-autosummary", "automatisch"],
  ["summarization", "Summary models", "setting-summary-models", "modell openrouter"],
  ["summarization", "Summarization prompt", "setting-summary-prompt", "anweisung"],
  ["summarization", "YouTube captions first", "setting-captions", "untertitel"],
  ["summarization", "YouTube sign-in", "setting-youtube", "cookies login anmeldung"],
  ["language", "Interface language", "setting-interface", "app deutsch german english englisch"],
  [
    "language",
    "Transcription language",
    "setting-language",
    "preferred language bevorzugte sprache auto-detect automatisch erkennen transkription",
  ],
  ["updates", "Check for updates", "setting-updates", "aktualisieren version automatisch"],
  ["updates", "Start with Windows", "setting-system", "autostart"],
  ["updates", "Diagnostic logging", "setting-logs", "logs protokoll"],
];
function normalize(text: string) {
  return text
    .toLowerCase()
    .normalize("NFD")
    .replace(/\p{M}/gu, "")
    .replaceAll("ß", "ss")
    .replace(/([aou])e/g, "$1")
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

export function SettingsSearch({ onChoose }: { onChoose: Navigate }) {
  const { t } = useI18n();
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const shortcut = useWorkspaceShortcut("F", () => {
    input.current?.focus();
    input.current?.select();
  });
  const index = useMemo(() => {
    const entries = destinations
      .filter(([, , anchor]) => anchor !== "setting-rdp" || isTauriRuntime())
      .map(([section, label, anchor, keywords = ""]) => ({
        section,
        label: t(label),
        anchor,
        keywords: label + " " + keywords,
      }));
    for (const spec of API_CREDENTIAL_SPECS) {
      entries.push({
        section: "apiKeys",
        label: spec.provider,
        anchor: credentialAnchor(spec.credentialId),
        keywords: "api key credential zugang schlüssel " + spec.credentialId,
      });
    }
    return entries.map((item) => ({
      ...item,
      terms: normalize([item.label, t(sections[item.section].label), item.keywords].join(" ")),
    }));
  }, [t]);
  const words = normalize(query).split(" ");
  const results = query.trim() ? index.filter((item) => words.every((word) => item.terms.includes(word))) : [];
  const visible = Boolean(query.trim());
  const current = results[active];
  function change(text: string) {
    setQuery(text);
    setActive(0);
  }
  function choose(item: (typeof index)[number]) {
    change("");
    onChoose(item.section, item.anchor);
  }
  function handleKey(event: KeyboardEvent<HTMLInputElement>) {
    if (!visible || event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      change("");
    } else if (event.key === "Enter" && current) {
      event.preventDefault();
      choose(current);
    } else if (results.length && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      event.preventDefault();
      const next = (active + (event.key === "ArrowDown" ? 1 : -1) + results.length) % results.length;
      setActive(next);
      document.getElementById(id + next)?.scrollIntoView?.({ block: "nearest" });
    }
  }
  return (
    <div
      className="settings-search"
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) change("");
      }}
    >
      <Search aria-hidden="true" size={16} />
      <input
        ref={input}
        value={query}
        aria-label={t("Search settings")}
        placeholder={t("Search settings")}
        onKeyDown={handleKey}
        onChange={(event) => change(event.currentTarget.value)}
        autoComplete="off"
        spellCheck={false}
        role="combobox"
        aria-autocomplete="list"
        aria-expanded={visible}
        aria-activedescendant={current ? id + active : undefined}
        aria-controls={visible ? id : undefined}
      />
      {query ? (
        <button
          type="button"
          aria-label={t("Clear search")}
          onClick={() => {
            change("");
            input.current?.focus();
          }}
        >
          <X aria-hidden="true" size={15} />
        </button>
      ) : (
        <kbd>{shortcut}</kbd>
      )}
      {visible && (
        <div className="settings-results" id={id} role="listbox" aria-label={t("Search settings")}>
          {results.length ? (
            results.map((item, i) => (
              <div
                id={id + i}
                key={item.anchor}
                role="option"
                aria-selected={i === active}
                onMouseDown={(event) => event.preventDefault()}
                onClick={() => choose(item)}
              >
                <span>{item.label}</span>
                <small>{t(sections[item.section].label)}</small>
              </div>
            ))
          ) : (
            <p role="status">{t("No matching settings.")}</p>
          )}
        </div>
      )}
    </div>
  );
}
