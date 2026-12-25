import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AppLocale, TranslationValues } from "@/i18n/types";
import { dateFormatter, numberFormatter, resetDateFormatters } from "./formatters";

export type { AppLocale, TranslationValues } from "@/i18n/types";

export const LANGUAGE_STORAGE_KEY = "scriber-ui-locale";

/** Each catalog contains the ones before it. */
const CATALOG_SCOPES = ["start", "shell", "full"] as const;
export type LocaleCatalogScope = (typeof CATALOG_SCOPES)[number];

type TranslationCatalog = Readonly<Record<string, string>>;

let germanTranslations: TranslationCatalog | undefined;
let loadedGermanCatalogScope: LocaleCatalogScope | null = null;
let germanTranslationsPromise: Promise<void> | null = null;
let germanTranslationsPromiseScope: LocaleCatalogScope | null = null;
let preferredCatalogScope: LocaleCatalogScope = "full";

const LOCALE_TAGS: Record<AppLocale, string> = {
  de: "de-DE",
  en: "en-US",
};

function isAppLocale(value: unknown): value is AppLocale {
  return value === "de" || value === "en";
}

function readStoredLocale(): AppLocale | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    const stored = window.localStorage.getItem(LANGUAGE_STORAGE_KEY);
    return isAppLocale(stored) ? stored : null;
  } catch {
    return null;
  }
}

function writeStoredLocale(locale: AppLocale): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.localStorage.setItem(LANGUAGE_STORAGE_KEY, locale);
  } catch {
    // The active locale still applies for this session when storage is unavailable.
  }
}

async function syncDesktopLocale(locale: AppLocale): Promise<void> {
  if (typeof window === "undefined" || !("__TAURI_INTERNALS__" in window)) {
    return;
  }
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    if (locale === currentLocale) await invoke("set_ui_locale", { locale });
  } catch (error) {
    console.debug("Desktop interface locale update failed.", error);
  }
}

export function localeFromLanguages(languages: readonly string[]): AppLocale {
  for (const language of languages) {
    const normalized = language.toLowerCase();
    if (normalized.startsWith("de")) return "de";
    if (normalized.startsWith("en")) return "en";
  }
  return "en";
}

function preferredLocale(): AppLocale {
  if (typeof window === "undefined") {
    return "de";
  }
  const stored = readStoredLocale();
  if (stored) {
    return stored;
  }
  const browserLanguages = navigator.languages?.length ? navigator.languages : [navigator.language];
  return localeFromLanguages(browserLanguages);
}

let currentLocale: AppLocale = preferredLocale();

function hasGermanCatalog(scope: LocaleCatalogScope): boolean {
  return loadedGermanCatalogScope !== null && covers(loadedGermanCatalogScope, scope);
}

function covers(loaded: LocaleCatalogScope, wanted: LocaleCatalogScope): boolean {
  return CATALOG_SCOPES.indexOf(loaded) >= CATALOG_SCOPES.indexOf(wanted);
}

const catalogImporters: Record<LocaleCatalogScope, () => Promise<TranslationCatalog>> = {
  start: () => import("@/i18n/translations/de/start").then((module) => module.startTranslations),
  shell: () => import("@/i18n/translations/de/shell").then((module) => module.shellGermanTranslations),
  full: () => import("@/i18n/translations/de").then((module) => module.germanTranslations),
};

function loadLocaleCatalog(locale: AppLocale, scope: LocaleCatalogScope = preferredCatalogScope): Promise<void> {
  if (locale !== "de" || hasGermanCatalog(scope)) return Promise.resolve();
  if (germanTranslationsPromise && germanTranslationsPromiseScope && covers(germanTranslationsPromiseScope, scope)) {
    return germanTranslationsPromise;
  }
  const importPromise = catalogImporters[scope]().then((translations) => {
    if (hasGermanCatalog(scope)) return;
    germanTranslations = translations;
    loadedGermanCatalogScope = scope;
  });
  germanTranslationsPromiseScope = scope;
  const wrapped = importPromise.finally(() => {
    if (germanTranslationsPromise === wrapped) {
      germanTranslationsPromise = null;
      germanTranslationsPromiseScope = null;
    }
  });
  germanTranslationsPromise = wrapped;
  return wrapped;
}

// The app bootstrap awaits this for the initial locale. English starts
// immediately; German keeps the static boot shell visible until its local
// dictionary chunk is ready, avoiding both an English flash and a permanent
// dictionary cost on the English startup path. Auxiliary shell windows (tray
// and overlay) pass scope="shell" to avoid loading the full main-app catalog.
// The main window passes first="start": its first frame needs few strings, and
// LocaleProvider loads the full catalog right after it. See `localeReady`.
export function initializeLocaleCatalog(
  scope: LocaleCatalogScope = "full",
  first: LocaleCatalogScope = scope,
): Promise<void> {
  preferredCatalogScope = scope;
  return loadLocaleCatalog(currentLocale, first);
}

function interpolate(template: string, values?: TranslationValues): string {
  if (!values) {
    return template;
  }
  return template.replace(/\{\{([a-zA-Z0-9_]+)\}\}/g, (match, key: string) => {
    const value = values[key];
    return value === undefined ? match : String(value);
  });
}

export function translate(locale: AppLocale, source: string, values?: TranslationValues): string {
  const partProgress = /^Transcribing part (\d+) of (\d+)\.\.\.$/.exec(source);
  if (partProgress) {
    return translate(locale, "Transcribing part {{part}} of {{total}}...", {
      part: partProgress[1],
      total: partProgress[2],
    });
  }
  const template =
    locale === "de" && germanTranslations && Object.prototype.hasOwnProperty.call(germanTranslations, source)
      ? germanTranslations[source]
      : source;
  return interpolate(template, values);
}

export function localizeLegacyDateLabel(locale: AppLocale, value: string): string {
  const source = String(value || "").trim();
  const todayMatch = /^Today,\s*(.+)$/.exec(source);
  if (todayMatch) {
    return translate(locale, "Today at {{time}}", { time: todayMatch[1] });
  }
  const isoDateMatch = /^(\d{4})-(\d{2})-(\d{2})$/.exec(source);
  if (isoDateMatch) {
    const year = Number(isoDateMatch[1]);
    const month = Number(isoDateMatch[2]);
    const day = Number(isoDateMatch[3]);
    const date = new Date(year, month - 1, day);
    if (date.getFullYear() === year && date.getMonth() === month - 1 && date.getDate() === day) {
      return dateFormatter(LOCALE_TAGS[locale], { dateStyle: "medium" }).format(date);
    }
  }
  return translate(locale, source);
}

export interface RelativeDateOptions {
  /** Append the clock time (default true). */
  time?: boolean;
  /** Reference "now"; injectable for tests. */
  now?: Date;
}

function startOfLocalDay(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
}

/**
 * The single list/card date format used across the app:
 * "Today, 09:32" · "Yesterday, 18:04" · "17 Nov, 14:44" · "17 Nov 2025".
 * Older years drop the clock time; full timestamps belong in tooltips
 * (see formatFullDateTime).
 */
export function formatRelativeDateLabel(
  locale: AppLocale,
  value: Date | number | string,
  options: RelativeDateOptions = {},
): string {
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const tag = LOCALE_TAGS[locale];
  const now = options.now ?? new Date();
  const withTime = options.time !== false;
  // "7:49 PM" is how a 12-hour time is written; "07:49" keeps its two digits.
  const time = dateFormatter(tag, { hour: locale === "de" ? "2-digit" : "numeric", minute: "2-digit" }).format(date);
  const dayDelta = Math.round((startOfLocalDay(now) - startOfLocalDay(date)) / 86_400_000);
  if (dayDelta === 0 || dayDelta === 1 || dayDelta === -1) {
    // Tomorrow covers scheduled times such as the next update check.
    const day = translate(locale, dayDelta === 0 ? "Today" : dayDelta === 1 ? "Yesterday" : "Tomorrow");
    return withTime ? translate(locale, "{{day}}, {{time}}", { day, time }) : day;
  }
  if (date.getFullYear() === now.getFullYear()) {
    const day = dateFormatter(tag, { day: "numeric", month: "short" }).format(date);
    return withTime ? translate(locale, "{{day}}, {{time}}", { day, time }) : day;
  }
  return dateFormatter(tag, { day: "numeric", month: "short", year: "numeric" }).format(date);
}

/** Unambiguous timestamp for tooltips: "Friday, 20 November 2026 at 09:32". */
export function formatFullDateTimeLabel(locale: AppLocale, value: Date | number | string): string {
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return dateFormatter(LOCALE_TAGS[locale], { dateStyle: "full", timeStyle: "short" }).format(date);
}

export function translateNow(source: string, values?: TranslationValues): string {
  return translate(currentLocale, source, values);
}

export function getCurrentLocale(): AppLocale {
  return currentLocale;
}

export function getLocaleTag(locale: AppLocale = currentLocale): string {
  return LOCALE_TAGS[locale];
}

export function formatNumberNow(value: number, options?: Intl.NumberFormatOptions): string {
  return numberFormatter(getLocaleTag(), options).format(value);
}

interface I18nContextValue {
  locale: AppLocale;
  localeTag: string;
  setLocale: (locale: AppLocale) => void;
  localeLoadFailed: boolean;
  /** False while only the strings of the first frame are translated. Open nothing else until then. */
  localeReady: boolean;
  toggleLocale: () => void;
  t: (source: string, values?: TranslationValues) => string;
  formatDate: (value: Date | number | string, options?: Intl.DateTimeFormatOptions) => string;
  formatLegacyDate: (value: string) => string;
  formatRelativeDate: (value: Date | number | string, options?: RelativeDateOptions) => string;
  formatFullDateTime: (value: Date | number | string) => string;
  formatNumber: (value: number, options?: Intl.NumberFormatOptions) => string;
}

const I18nContext = createContext<I18nContextValue | null>(null);

export function LocaleProvider({ children }: { children: ReactNode }) {
  useEffect(() => {
    window.addEventListener("focus", resetDateFormatters);
    return () => window.removeEventListener("focus", resetDateFormatters);
  }, []);
  const [locale, setLocaleState] = useState<AppLocale>(() =>
    preferredLocale() === "de" && germanTranslations ? "de" : "en",
  );
  // The main, tray and overlay windows can all change language while the
  // dictionary is loading. Only the most recent choice may publish or persist.
  const [localeLoadFailed, setLocaleLoadFailed] = useState(false);
  const choice = useRef<{ locale: AppLocale } | null>(null);
  const [catalogLoaded, setCatalogLoaded] = useState(() => hasGermanCatalog(preferredCatalogScope));
  const localeReady = locale === "en" || catalogLoaded;
  const setLocale = useCallback((nextLocale: AppLocale, persist = true) => {
    const request = { locale: nextLocale };
    choice.current = request;
    setLocaleLoadFailed(false);
    function activate() {
      if (choice.current !== request) return;
      currentLocale = nextLocale;
      setLocaleState(nextLocale);
      setCatalogLoaded(hasGermanCatalog(preferredCatalogScope));
      if (persist) writeStoredLocale(nextLocale);
    }
    if (nextLocale === "de" && !hasGermanCatalog(preferredCatalogScope)) {
      void loadLocaleCatalog(nextLocale).then(activate, (error) => {
        if (choice.current !== request) return;
        choice.current = null;
        setLocaleLoadFailed(true);
        console.debug("Interface translation catalog could not be loaded.", error);
      });
    } else activate();
  }, []);

  const toggleLocale = useCallback(() => {
    setLocale((choice.current?.locale ?? locale) === "de" ? "en" : "de");
  }, [locale, setLocale]);

  useEffect(() => {
    currentLocale = locale;
    document.documentElement.lang = locale;
    void syncDesktopLocale(locale);
  }, [locale]);

  useEffect(() => {
    if (localeReady) return;
    let current = true;
    void loadLocaleCatalog("de").then(
      () => {
        if (current) setCatalogLoaded(true);
      },
      (error) => {
        if (!current) return;
        // English throughout is better than a half translated workspace.
        currentLocale = "en";
        setLocaleState("en");
        setLocaleLoadFailed(true);
        console.debug("Interface translation catalog could not be loaded.", error);
      },
    );
    return () => {
      current = false;
    };
  }, [localeReady]);

  useEffect(() => {
    const handleStorage = (event: StorageEvent) => {
      if (event.key === LANGUAGE_STORAGE_KEY && isAppLocale(event.newValue)) setLocale(event.newValue, false);
    };
    window.addEventListener("storage", handleStorage);
    // A second window may have changed the preference during bootstrap.
    const latest = preferredLocale();
    if (!choice.current && latest !== currentLocale) setLocale(latest, false);
    return () => {
      choice.current = null;
      window.removeEventListener("storage", handleStorage);
    };
  }, [setLocale]);

  const t = useCallback(
    (source: string, values?: TranslationValues) => {
      // The full catalog replaces the first one without a change of language.
      // Every consumer needs a new function then.
      void localeReady;
      return translate(locale, source, values);
    },
    [locale, localeReady],
  );

  const formatDate = useCallback(
    (value: Date | number | string, options?: Intl.DateTimeFormatOptions) => {
      const date = value instanceof Date ? value : new Date(value);
      return Number.isNaN(date.getTime()) ? "" : dateFormatter(LOCALE_TAGS[locale], options).format(date);
    },
    [locale],
  );

  const formatLegacyDate = useCallback((value: string) => localizeLegacyDateLabel(locale, value), [locale]);
  const formatRelativeDate = useCallback(
    (value: Date | number | string, options?: RelativeDateOptions) => formatRelativeDateLabel(locale, value, options),
    [locale],
  );
  const formatFullDateTime = useCallback(
    (value: Date | number | string) => formatFullDateTimeLabel(locale, value),
    [locale],
  );

  const formatNumber = useCallback(
    (value: number, options?: Intl.NumberFormatOptions) => numberFormatter(LOCALE_TAGS[locale], options).format(value),
    [locale],
  );

  const contextValue = useMemo<I18nContextValue>(
    () => ({
      locale,
      localeTag: LOCALE_TAGS[locale],
      localeLoadFailed,
      localeReady,
      setLocale,
      toggleLocale,
      t,
      formatDate,
      formatLegacyDate,
      formatRelativeDate,
      formatFullDateTime,
      formatNumber,
    }),
    [
      formatDate,
      formatFullDateTime,
      formatLegacyDate,
      formatNumber,
      formatRelativeDate,
      locale,
      localeLoadFailed,
      localeReady,
      setLocale,
      t,
      toggleLocale,
    ],
  );

  return <I18nContext.Provider value={contextValue}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nContextValue {
  const context = useContext(I18nContext);
  if (!context) {
    throw new Error("useI18n must be used within LocaleProvider");
  }
  return context;
}
