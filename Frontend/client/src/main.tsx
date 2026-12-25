import { lazy, Suspense } from "react";
import { createRoot } from "react-dom/client";
import "@fontsource/inter/latin-400.css";
import "@fontsource/inter/latin-500.css";
import "@fontsource/inter/latin-600.css";
import "@carrot-kpi/switzer-font/latin-400.css";
import "@carrot-kpi/switzer-font/latin-600.css";
import "./index.css";
import { loadInitialBackendAccess } from "./lib/initial-backend-access";
import { startFrontendLongTaskObserver } from "./lib/frontend-performance";
import { initializeLocaleCatalog, LocaleProvider } from "./i18n";
import { ThemeProvider } from "./components/theme-provider";
import { preloadRouteChunk } from "./lib/route-preload";

// Ignore ResizeObserver loop error - this is a known harmless error that occurs
// with Radix UI components when elements resize during animations
const resizeObserverErr = (e: ErrorEvent) => {
  if (e.message === "ResizeObserver loop completed with undelivered notifications.") {
    e.stopImmediatePropagation();
  }
};
window.addEventListener("error", resizeObserverErr);

// Keep type rendering crisp across the WebView2 shell and browser smoke runs.
document.documentElement.classList.add("antialiased");

const isOverlayWindow = typeof window !== "undefined" && window.location.search.includes("overlay=1");
const isTrayWindow = typeof window !== "undefined" && window.location.search.includes("tray=1");

if (isOverlayWindow) {
  // Apply the transparent document surface before the lazy overlay bundle
  // mounts. This prevents the normal app background from becoming the first
  // committed WebView2 frame in the pre-created native overlay window.
  document.documentElement.dataset.scriberOverlayWindow = "true";
  document.body.dataset.scriberOverlayWindow = "true";
}

// Keep these in an object. The minifier folds a conditional between imports into
// one call with one dependency list, and the tray and the overlay then download
// the whole main app before their first frame.
const windowModules = {
  main: () => import("./App"),
  tray: () => import("./components/TrayPanel"),
  overlay: () => import("./components/NativeRecordingOverlay"),
};

async function renderApplication(): Promise<void> {
  const localeReady = (
    isTrayWindow || isOverlayWindow ? initializeLocaleCatalog("shell") : initializeLocaleCatalog("full", "start")
  ).catch((error) => {
    console.debug("Initial interface translation catalog could not be loaded.", error);
  });
  if (!isOverlayWindow) void loadInitialBackendAccess();
  if (!isTrayWindow && !isOverlayWindow) {
    // Include module evaluation in startup diagnostics, as the lazy import did.
    const stopLongTaskObserver = startFrontendLongTaskObserver();
    window.addEventListener("beforeunload", stopLongTaskObserver, { once: true });
  }
  // Fetch and evaluate only this window's module and the page it opens on while
  // its locale loads. The first React frame still waits for all of them,
  // preserving localized startup. App loads the other tabs after that frame.
  const windowModule = windowModules[isTrayWindow ? "tray" : isOverlayWindow ? "overlay" : "main"]();
  const pageModule = isTrayWindow || isOverlayWindow ? undefined : preloadRouteChunk(window.location.pathname);
  const errorBoundaryModule = !isTrayWindow && !isOverlayWindow ? import("./components/AppErrorBoundary") : null;
  // Observe an early module rejection immediately. MainApp's lazy boundary
  // below remains responsible for displaying the existing load-error UI.
  await Promise.all([
    localeReady,
    windowModule.catch(() => undefined),
    pageModule?.catch(() => undefined),
    errorBoundaryModule?.catch(() => undefined),
  ]);

  const root = createRoot(document.getElementById("root")!);
  if (isTrayWindow) {
    const { default: TrayPanel } = await windowModule;
    root.render(
      <LocaleProvider>
        {/* The tray shares the persisted theme but never owns the main window frame. */}
        <ThemeProvider defaultTheme="system" storageKey="scriber-theme" initializeWindowFrame={false}>
          <TrayPanel />
        </ThemeProvider>
      </LocaleProvider>,
    );
    return;
  }
  if (isOverlayWindow) {
    const { default: NativeRecordingOverlay } = await windowModule;
    root.render(
      <LocaleProvider>
        <NativeRecordingOverlay />
      </LocaleProvider>,
    );
    return;
  }

  const { AppErrorBoundary } = await errorBoundaryModule!;
  // Render the loaded module directly. React.lazy would suspend once even for a
  // settled import, and React then holds the real content back for 300 ms after
  // showing the fallback. A failed import still reaches the error boundary.
  const MainApp = await windowModule.then(
    (module) => module.default,
    () => lazy(() => windowModule),
  );
  root.render(
    <LocaleProvider>
      <AppErrorBoundary variant="root">
        <Suspense fallback={null}>
          <MainApp />
        </Suspense>
      </AppErrorBoundary>
    </LocaleProvider>,
  );
}

void renderApplication();
