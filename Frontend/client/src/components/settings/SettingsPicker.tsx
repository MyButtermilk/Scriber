import { useId, useRef, useState, type KeyboardEvent } from "react";
import { Check, ChevronDown, Star } from "lucide-react";
import { useI18n } from "@/i18n";
import { LanguageFlag } from "./SettingsPrimitives";
import { LANGUAGE_OPTIONS } from "./settings-catalog";
import type { SettingsController } from "./useSettingsController";

interface Choice {
  label: string;
  value: string;
}

interface PickerProps {
  options: Choice[];
  selected: string;
  fallback?: string;
  onSelect: (value: string) => Promise<boolean>;
  favorite?: { value: string; toggle: (value: string) => void };
}

function Picker({ options, selected, fallback, onSelect, favorite }: PickerProps) {
  const { t } = useI18n();
  const id = useId();
  const [expanded, setExpanded] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const selection = useRef(0);
  const language = !favorite;
  const current = options.find((option) => option.value === selected);
  const label = language ? t("Select default transcription language") : t("Select input device");
  function close(restoreFocus = true) {
    selection.current++;
    setExpanded(false);
    if (!restoreFocus) return;
    trigger.current?.focus({ preventScroll: true });
  }
  async function choose(value: string) {
    const revision = ++selection.current;
    const saved = selected === value || (await onSelect(value));
    if (saved && revision === selection.current && trigger.current?.isConnected) close();
  }
  function handleKeys(event: KeyboardEvent<HTMLDivElement>) {
    if (!expanded) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    const input = event.target;
    if (!(input instanceof HTMLInputElement) || input.type !== "radio") return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      const current = options[Number(input.value)];
      if (current) choose(current.value);
      return;
    }
    // Browse without writing every intermediate choice to the backend.
    if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    const radios = Array.from(event.currentTarget.querySelectorAll<HTMLInputElement>("input[type=radio]"));
    const direction = event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 1;
    radios[(radios.indexOf(input) + direction + radios.length) % radios.length]?.focus();
  }
  return (
    <div
      className="settings-picker"
      onKeyDown={handleKeys}
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) close(false);
      }}
    >
      <button
        ref={trigger}
        type="button"
        aria-label={label}
        aria-describedby={id + "-selection"}
        aria-expanded={expanded}
        aria-controls={expanded ? id : undefined}
        disabled={!options.length}
        onClick={() => (expanded ? close() : setExpanded(true))}
      >
        {language && current && <LanguageFlag value={current.value} />}
        <span id={id + "-selection"}>{current?.label || fallback}</span>
        <ChevronDown size={16} aria-hidden="true" />
      </button>
      {expanded && (
        <div
          id={id}
          role="group"
          aria-label={label}
          className="settings-picker-list"
          onMouseDown={(event) => {
            // Keep focus inside until the label activates its radio or star.
            // Otherwise a focusable ancestor can dismiss the list before click.
            if (event.target instanceof Element && event.target.closest("label")) event.preventDefault();
          }}
        >
          {options.map(({ value, label }, index) => {
            const checked = selected === value;
            const starred = favorite?.value === value;
            const choiceId = id + "-" + index;
            const starLabel = starred
              ? t("Remove {{microphone}} from favorites", { microphone: label })
              : t("Set {{microphone}} as favorite", { microphone: label });
            return (
              <div key={value} className="settings-picker-row">
                <input
                  type="radio"
                  name={id}
                  id={choiceId}
                  className="sr-only"
                  checked={checked}
                  value={index}
                  onChange={() => choose(value)}
                  onClick={() => {
                    if (checked) close();
                  }}
                  aria-label={
                    language
                      ? t("Select {{language}} as default transcription language", { language: label })
                      : t("Select microphone {{microphone}}", { microphone: label })
                  }
                />
                <label htmlFor={choiceId}>
                  {language && <LanguageFlag value={value} />}
                  <span>{label}</span>
                  {checked && <Check size={16} aria-hidden="true" />}
                </label>
                {favorite && (
                  <>
                    <input
                      id={choiceId + "-star"}
                      type="checkbox"
                      checked={starred}
                      className="sr-only"
                      aria-label={starLabel}
                      onChange={() => favorite.toggle(value)}
                    />
                    <label htmlFor={choiceId + "-star"} title={starLabel}>
                      <Star size={16} aria-hidden="true" />
                    </label>
                  </>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function LanguagePicker({ ctrl }: { ctrl: SettingsController }) {
  const options = LANGUAGE_OPTIONS.map(({ value, label }) => ({ value, label: ctrl.t(label) }));
  return (
    <Picker options={options} selected={ctrl.language} fallback={ctrl.language} onSelect={ctrl.handleLanguageChange} />
  );
}

export function MicrophonePicker({ ctrl }: { ctrl: SettingsController }) {
  const { t, inputDevices, formatNumber, favoriteMic } = ctrl;
  const options = (inputDevices ?? []).map((device, index) => ({
    value: device.deviceId || "device-" + index,
    label:
      device.deviceId === "default"
        ? t("Default microphone")
        : device.label || t("Device {{number}}", { number: formatNumber(index + 1) }),
  }));
  const missingFavorite = favoriteMic && inputDevices && !options.some((option) => option.value === favoriteMic);
  return (
    <>
      <Picker
        options={options}
        selected={ctrl.selectedDeviceId}
        fallback={
          inputDevices === null
            ? t("Loading devices...")
            : !inputDevices.length
              ? t("No microphones available.")
              : t("Select a device...")
        }
        onSelect={ctrl.handleMicDeviceSelectFromDropdown}
        favorite={{ value: favoriteMic, toggle: ctrl.handleSetFavoriteMic }}
      />
      {favoriteMic && inputDevices && (
        <p className="settings-favorite" role="status">
          <Star size={14} fill="currentColor" aria-hidden="true" />
          <span>
            {missingFavorite
              ? t("Your favorite microphone is unavailable. It stays saved for the next connection.")
              : t("Favorite microphone is used automatically when connected.")}
            {missingFavorite && (
              <button type="button" onClick={() => void ctrl.handleSetFavoriteMic(favoriteMic)}>
                {t("Clear favorite")}
              </button>
            )}
          </span>
        </p>
      )}
    </>
  );
}
