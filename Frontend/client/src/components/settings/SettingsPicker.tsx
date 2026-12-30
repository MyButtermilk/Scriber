import { useId, useRef, useState, type KeyboardEvent } from "react";
import { Check, ChevronDown, Star } from "lucide-react";
import { LanguageFlag } from "./SettingsPrimitives";
import { COHERE_TRANSCRIBE_2, spokenLanguageOption, transcriptionLanguageOptions } from "@/lib/transcription-options";
import type { SettingsController } from "./useSettingsController";

// Let people browse without saving every intermediate choice to the backend.
function browseChoices(event: KeyboardEvent<HTMLDivElement>) {
  const input = event.target;
  if (!(input instanceof HTMLInputElement) || input.type !== "radio") return;
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    if (!event.repeat) input.click();
    return;
  }
  if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  const radios = Array.from(event.currentTarget.querySelectorAll<HTMLInputElement>("input[type=radio]"));
  const direction = event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 1;
  radios[(radios.indexOf(input) + direction + radios.length) % radios.length]?.focus();
}

export function LanguagePicker({ ctrl }: { ctrl: SettingsController }) {
  const id = useId();
  const localModel = ctrl.transcriptionModel === "onnx_local" ? ctrl.onnxModel : undefined;
  const choices = transcriptionLanguageOptions(localModel, ctrl.selectedOnnxModel?.languages);
  const selected =
    localModel === COHERE_TRANSCRIBE_2.id
      ? (spokenLanguageOption(ctrl.language)?.value ?? ctrl.language)
      : ctrl.language;
  const options: { value: string; label: string }[] = choices.map(({ value, label }) => ({
    value,
    label: ctrl.t(label),
  }));
  // Other clients can store language tags outside the quick choices.
  if (!options.some(({ value }) => value === selected)) {
    options.push({ value: ctrl.language, label: ctrl.language });
  }
  return (
    <div className="settings-languages" onKeyDown={browseChoices}>
      {options.map(({ value, label }, index) => {
        const checked = selected === value;
        const choiceId = id + "-" + index;
        return (
          <div className="settings-picker-row" key={value}>
            <input
              id={choiceId}
              type="radio"
              name={id}
              className="sr-only"
              checked={checked}
              value={value}
              onChange={() => void ctrl.handleLanguageChange(value)}
            />
            <label htmlFor={choiceId}>
              <LanguageFlag value={value} />
              <span>{label}</span>
              {checked && <Check size={16} aria-hidden="true" />}
            </label>
          </div>
        );
      })}
    </div>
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
  const selected = ctrl.selectedDeviceId;
  const fallback =
    inputDevices === null
      ? t("Loading devices...")
      : !inputDevices.length
        ? t("No microphones available.")
        : t("Select a device...");
  const id = useId();
  const [expanded, setExpanded] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const selection = useRef(0);
  const current = options.find((option) => option.value === selected);
  const label = t("Select input device");
  function close(restoreFocus = true) {
    selection.current++;
    setExpanded(false);
    if (!restoreFocus) return;
    trigger.current?.focus({ preventScroll: true });
  }
  async function choose(value: string) {
    const revision = ++selection.current;
    const saved = selected === value || (await ctrl.handleMicDeviceSelectFromDropdown(value));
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
    browseChoices(event);
  }
  return (
    <>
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
              const starred = favoriteMic === value;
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
                    aria-label={t("Select microphone {{microphone}}", { microphone: label })}
                  />
                  <label htmlFor={choiceId}>
                    <span>{label}</span>
                    {checked && <Check size={16} aria-hidden="true" />}
                  </label>
                  <input
                    id={choiceId + "-star"}
                    type="checkbox"
                    checked={starred}
                    className="sr-only"
                    aria-label={starLabel}
                    onChange={() => void ctrl.handleSetFavoriteMic(value)}
                  />
                  <label htmlFor={choiceId + "-star"} title={starLabel}>
                    <Star size={16} aria-hidden="true" />
                  </label>
                </div>
              );
            })}
          </div>
        )}
      </div>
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
