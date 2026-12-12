import { useEffect, useState } from "react";

// A notebook-sized window and a maximized desktop can have different preferences.
const NARROW_SIDEBAR = "(max-width: 1079px)";

function storageKey(narrow: boolean) {
  return `scriber-sidebar-${narrow ? "narrow" : "wide"}`;
}

function readCollapsed(narrow: boolean) {
  try {
    const saved = localStorage.getItem(storageKey(narrow));
    if (saved === "collapsed" || saved === "expanded") return saved === "collapsed";
  } catch {
    // Storage can be disabled. Keep in-memory preferences in this window.
  }
  return narrow;
}

export function useSidebar() {
  const [narrow, setNarrow] = useState(() => window.matchMedia?.(NARROW_SIDEBAR)?.matches ?? false);
  const [preferences, setPreferences] = useState(() => ({
    narrow: readCollapsed(true),
    wide: readCollapsed(false),
  }));
  const size = narrow ? "narrow" : "wide";
  const collapsed = preferences[size];

  useEffect(() => {
    const query = window.matchMedia?.(NARROW_SIDEBAR);
    if (!query) return;
    const sync = () => setNarrow(query.matches);
    sync();
    query.addEventListener("change", sync);
    return () => query.removeEventListener("change", sync);
  }, []);

  function toggle() {
    setPreferences({ ...preferences, [size]: !collapsed });
    try {
      localStorage.setItem(storageKey(narrow), collapsed ? "expanded" : "collapsed");
    } catch {
      // The visible state is independent of persistence.
    }
  }

  return { collapsed, toggle };
}
