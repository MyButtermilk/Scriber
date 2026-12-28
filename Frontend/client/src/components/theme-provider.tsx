import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { isTauriRuntime } from "@/lib/backend";
import type { FileImportNotice } from "@/lib/file-upload-store";

type Theme = "dark" | "light" | "system";
type ResolvedTheme = "dark" | "light";

type ThemeTransitionOptions = {
  /** Decides when the page changes its colours. The choice itself is saved at once. */
  present?: (commit: () => void) => void;
};

type ThemeProviderProps = {
  children: React.ReactNode;
  defaultTheme?: Theme;
  storageKey?: string;
  /**
   * Initialize the main desktop window frame once on startup. Secondary
   * WebViews such as the frameless tray popup must opt out.
   */
  initializeWindowFrame?: boolean;
};

type ThemeProviderState = {
  theme: Theme;
  setTheme: (theme: Theme | ((current: ResolvedTheme) => Theme), options?: ThemeTransitionOptions) => void;
  resolvedTheme: ResolvedTheme;
};

const initialState: ThemeProviderState = {
  theme: "system",
  setTheme: () => null,
  resolvedTheme: "dark",
};

const ThemeProviderContext = createContext<ThemeProviderState>(initialState);
const VALID_THEMES = new Set<Theme>(["dark", "light", "system"]);

function normalizeTheme(value: unknown, fallback: Theme = "system"): Theme {
  return typeof value === "string" && VALID_THEMES.has(value as Theme) ? (value as Theme) : fallback;
}

function readStoredTheme(storageKey: string, fallback: Theme): Theme {
  try {
    return normalizeTheme(window.localStorage.getItem(storageKey), fallback);
  } catch {
    return fallback;
  }
}

function writeStoredTheme(storageKey: string, theme: Theme) {
  try {
    window.localStorage.setItem(storageKey, theme);
  } catch (error) {
    console.debug("Theme preference could not be persisted.", error);
  }
}

function resolveEffectiveTheme(theme: Theme): ResolvedTheme {
  const normalizedTheme = normalizeTheme(theme);
  if (normalizedTheme === "system") {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  return normalizedTheme;
}

function applyThemeClass(theme: ResolvedTheme) {
  const root = window.document.documentElement;
  root.classList.remove("light", "dark");
  root.classList.add(theme);
  root.style.colorScheme = theme;
}

async function initializeDesktopWindowFrame() {
  if (!isTauriRuntime()) return;
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    const notice = await invoke<FileImportNotice | null>("initialize_desktop_window_frame");
    if (notice) {
      const { notifyClosedFileImports } = await import("./file-import-feedback");
      notifyClosedFileImports(notice);
    }
  } catch (error) {
    console.debug("Desktop window frame initialization failed.", error);
  }
}

export function ThemeProvider({
  children,
  defaultTheme = "system",
  storageKey = "scriber-theme",
  initializeWindowFrame = true,
  ...props
}: ThemeProviderProps) {
  const [theme, setTheme] = useState<Theme>(() => readStoredTheme(storageKey, normalizeTheme(defaultTheme)));
  // Resolve synchronously so the first committed frame already uses the
  // stored/system theme instead of flashing the context default.
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>(() => resolveEffectiveTheme(theme));
  const desktopFrameInitializedRef = useRef(false);
  const preference = useRef({ theme });

  useEffect(() => {
    const effectiveTheme = resolveEffectiveTheme(theme);
    applyThemeClass(effectiveTheme);
    setResolvedTheme(effectiveTheme);
    if (initializeWindowFrame && !desktopFrameInitializedRef.current) {
      desktopFrameInitializedRef.current = true;
      void initializeDesktopWindowFrame();
    }
  }, [initializeWindowFrame, theme]);

  // Another WebView of this app (for example the main window while the
  // pre-created tray popup stays alive) changed the persisted preference.
  useEffect(() => {
    const fallbackTheme = normalizeTheme(defaultTheme);
    const handleStorage = (event: StorageEvent) => {
      // `key === null` means the whole storage area was cleared.
      if (event.key !== null && event.key !== storageKey) return;
      const nextTheme = event.key === null ? fallbackTheme : normalizeTheme(event.newValue, fallbackTheme);
      preference.current = { theme: nextTheme };
      setTheme(nextTheme);
    };
    window.addEventListener("storage", handleStorage);
    return () => {
      window.removeEventListener("storage", handleStorage);
      preference.current = { theme: preference.current.theme };
    };
  }, [defaultTheme, storageKey]);

  // Listen for system theme changes
  useEffect(() => {
    if (theme !== "system") return;

    const mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
    const handleChange = (e: MediaQueryListEvent) => {
      const newTheme = e.matches ? "dark" : "light";
      applyThemeClass(newTheme);
      setResolvedTheme(newTheme);
    };

    mediaQuery.addEventListener("change", handleChange);
    return () => mediaQuery.removeEventListener("change", handleChange);
  }, [theme]);

  const updateTheme = useCallback<ThemeProviderState["setTheme"]>(
    (nextTheme, { present } = {}) => {
      // The page may still be waiting to change. Resolve a second press from
      // the latest choice.
      const selected =
        typeof nextTheme === "function" ? nextTheme(resolveEffectiveTheme(preference.current.theme)) : nextTheme;
      const choice = { theme: normalizeTheme(selected) };
      preference.current = choice;
      writeStoredTheme(storageKey, choice.theme);
      let committed = false;
      const commit = () => {
        if (committed || preference.current !== choice) return;
        committed = true;
        const effective = resolveEffectiveTheme(choice.theme);
        applyThemeClass(effective);
        setResolvedTheme(effective);
        setTheme(choice.theme);
      };
      if (present) present(commit);
      else commit();
    },
    [storageKey],
  );

  const value = useMemo(
    () => ({
      theme,
      setTheme: updateTheme,
      resolvedTheme,
    }),
    [theme, updateTheme, resolvedTheme],
  );

  return (
    <ThemeProviderContext.Provider {...props} value={value}>
      {children}
    </ThemeProviderContext.Provider>
  );
}

export const useTheme = () => {
  const context = useContext(ThemeProviderContext);

  if (context === undefined) throw new Error("useTheme must be used within a ThemeProvider");

  return context;
};
