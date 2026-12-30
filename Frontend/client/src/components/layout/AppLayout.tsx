import { SettingsConfirmation } from "@/components/SettingsConfirmation";
import { Link, useLocation } from "wouter";
import { Menu, PanelLeftClose, PanelLeftOpen, type LucideIcon } from "lucide-react";
import {
  ConsoleIcon,
  FileIcon,
  MeetingsIcon,
  MicrophoneIcon,
  PodcastsIcon,
  SearchIcon,
  SettingsIcon,
  YouTubeIcon,
} from "@/components/icons/NavIcons";
import { cn } from "@/lib/utils";
import { SidebarSearch } from "@/components/ui/sidebar-search";
import { ThemeToggle } from "@/components/theme-toggle";
import { BackendOfflineBanner, StartingScriber } from "@/components/BackendOfflineBanner";
import { AppWindowFrame } from "./AppWindowFrame";
import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import {
  lazy,
  memo,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentProps,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { pageAccent, workspacePath } from "@/lib/route-titles";
import { PageAccentContext } from "@/contexts/PageAccentContext";
import { ReaderOriginContext } from "@/contexts/ReaderOriginContext";
import { loadedCommandPalette, preloadCommandPalette, preloadRouteChunk } from "@/lib/route-preload";
import { preloadRouteData } from "@/lib/tab-data-preload";
import { PODCAST_LIBRARY_KEY, type PodcastLibrary } from "@/lib/podcast-types";
import { BrandMark } from "@/components/BrandMark";
import { MeetingControlsContext } from "@/contexts/MeetingControlsContext";
import { PodcastPlayback } from "@/components/podcasts/PodcastPlayback";
import { HeldDictationBar } from "@/components/live-mic/HeldDictation";
import { ActiveDictationBar } from "@/components/live-mic/ActiveDictationBar";
import { ActiveMeetingPill } from "@/components/meeting/ActiveMeetingPill";
import { LanguageToggle } from "@/components/language-toggle";
import { useI18n } from "@/i18n";
import { AppScrollContainerContext } from "@/contexts/AppScrollContainerContext";
import { AppOverlayScrollbar } from "@/components/layout/AppOverlayScrollbar";
import { useHistoryNavigation } from "@/hooks/use-history-navigation";
import { useSidebar } from "@/hooks/use-sidebar";

// A lazy component suspends on its first render even with its code already
// loaded, and React then keeps the empty fallback for up to 300 ms.
const LazyCommandPalette = lazy(preloadCommandPalette);
function CommandPalette(props: ComponentProps<typeof LazyCommandPalette>) {
  const [Palette] = useState(() => loadedCommandPalette() ?? LazyCommandPalette);
  return <Palette {...props} />;
}

interface AppLayoutProps {
  children: React.ReactNode;
  path?: string;
}

type NavigationItem = {
  href: string;
  icon: LucideIcon;
  label: string;
};

/** Episodes that are new or ready but unread; podcast events refresh it immediately. */
function PodcastAttentionBadge({ collapsed }: { collapsed: boolean }) {
  const { t, formatNumber } = useI18n();
  const { data } = useQuery<PodcastLibrary, Error, Pick<PodcastLibrary, "attentionCount" | "newCount" | "unreadCount">>(
    {
      queryKey: PODCAST_LIBRARY_KEY,
      select: (library) => ({
        attentionCount: library.attentionCount ?? 0,
        newCount: library.newCount ?? 0,
        unreadCount: library.unreadCount ?? 0,
      }),
      staleTime: 60_000,
      refetchInterval: 5 * 60_000,
      refetchIntervalInBackground: false,
    },
  );
  const count = data?.attentionCount ?? 0;
  if (!count) return null;
  const label =
    count === 1
      ? t("1 new or unread podcast episode")
      : t("{{count}} new or unread podcast episodes", { count: formatNumber(count) });
  const details = t("{{newCount}} new · {{unreadCount}} not read or listened", {
    newCount: formatNumber(data?.newCount ?? 0),
    unreadCount: formatNumber(data?.unreadCount ?? 0),
  });
  return (
    <span
      className={cn(
        "neu-nav-count rounded-full text-center text-[11px] font-semibold leading-4 tabular-nums",
        collapsed ? "absolute -right-0.5 top-0 min-w-4 px-1 ring-2 ring-sidebar" : "ml-auto min-w-5 px-1.5 py-0.5",
      )}
      aria-label={label}
      aria-description={details}
      title={details}
    >
      {count > 99 ? "99+" : formatNumber(count)}
    </span>
  );
}

function Brand() {
  return (
    <div className="flex items-center gap-1.5">
      <BrandMark className="size-9" />
      <span className="font-heading text-[1.375rem] font-semibold tracking-[-0.035em]">Scriber</span>
    </div>
  );
}

interface NavigationProps {
  currentPath: string;
  reading: boolean;
  collapsed?: boolean;
  onToggle?: () => void;
  onNavigate?: () => void;
  /** Both need the local service. Without them only the pages can be chosen. */
  onSearch?: () => void;
  onPreload?: (href: string) => void;
}

function sidebarClass(collapsed: boolean) {
  return cn(
    "workspace-sidebar hidden shrink-0 flex-col overflow-x-hidden overflow-y-auto pb-4 md:flex",
    collapsed ? "w-[72px] px-3" : "w-[222px] px-3.5",
  );
}

const Navigation = memo(function Navigation({
  currentPath,
  reading,
  collapsed = false,
  onToggle,
  onNavigate,
  onSearch,
  onPreload,
}: NavigationProps) {
  const { t } = useI18n();
  const toggleLabel = collapsed ? t("Expand sidebar") : t("Collapse sidebar");
  const ToggleIcon = collapsed ? PanelLeftOpen : PanelLeftClose;

  function item({ href, icon: Icon, label }: NavigationItem, className?: string) {
    const active = currentPath === href || (href === "/meetings" && /^\/meetings\/[^/]+$/.test(currentPath));
    const preload = onPreload && (() => onPreload(href));
    return (
      <li className={className}>
        <Link
          href={href}
          onPointerEnter={preload}
          onPointerDown={preload}
          onFocus={preload}
          onClick={onNavigate}
          title={collapsed ? label : undefined}
          aria-current={active ? (reading ? "location" : "page") : undefined}
          data-active={active}
          data-page-accent={pageAccent(href)}
          className={cn(
            "neu-nav-item relative flex min-h-11 items-center gap-3 rounded-[10px] text-sm font-medium no-underline",
            collapsed ? "justify-center" : "px-3",
            active ? "neu-nav-active font-semibold" : "text-muted-foreground",
          )}
        >
          <Icon className="size-[18px] shrink-0" strokeWidth={active ? 1.85 : 1.65} aria-hidden="true" />
          <span className={collapsed ? "sr-only" : "min-w-0 truncate"}>{label}</span>
          {href === "/podcasts" && onPreload && <PodcastAttentionBadge collapsed={collapsed} />}
        </Link>
      </li>
    );
  }

  function section(label: string) {
    return (
      <li
        aria-hidden="true"
        className={
          collapsed ? "mx-2 my-3 border-t border-border" : "px-3 pb-1 pt-5 text-xs font-medium text-muted-foreground"
        }
      >
        {!collapsed && label}
      </li>
    );
  }

  return (
    <>
      <div
        className={cn(
          "flex min-h-[var(--workspace-header-height)] shrink-0 items-center",
          collapsed ? "justify-center" : "justify-between pl-1",
        )}
      >
        {!collapsed && <Brand />}
        {onToggle && (
          <button
            type="button"
            aria-expanded={!collapsed}
            aria-label={toggleLabel}
            title={toggleLabel}
            onClick={onToggle}
            className="ui-hit-target grid place-items-center rounded-lg text-muted-foreground hover:bg-foreground/5 hover:text-foreground"
          >
            <ToggleIcon className="size-[18px]" strokeWidth={1.7} aria-hidden="true" />
          </button>
        )}
      </div>
      <SidebarSearch compact={collapsed} onOpenCommandPalette={onSearch} />
      <nav className="flex flex-1 flex-col" aria-label={t("Main navigation")}>
        <ul className="flex flex-1 flex-col gap-0.5">
          {section(t("Recordings"))}
          {item({ href: "/", icon: MicrophoneIcon, label: t("Live Mic") })}
          {item({ href: "/meetings", icon: MeetingsIcon, label: t("Meetings") })}
          {section(t("Media"))}
          {item({ href: "/file", icon: FileIcon, label: t("File") })}
          {item({ href: "/youtube", icon: YouTubeIcon, label: t("YouTube") })}
          {item({ href: "/podcasts", icon: PodcastsIcon, label: t("Podcasts") })}
          {item({ href: "/settings", icon: SettingsIcon, label: t("Settings") }, "mt-auto pt-5")}
        </ul>
        <ul className="mt-0.5">{item({ href: "/debug", icon: ConsoleIcon, label: t("Console") })}</ul>
      </nav>
      <div
        className={cn(
          "sidebar-controls mt-3 flex shrink-0 items-center gap-2 border-t border-border pt-4",
          collapsed && "flex-col",
        )}
      >
        <LanguageToggle compact={collapsed} />
        <ThemeToggle />
      </div>
    </>
  );
});

export function AppLayout({ children, path }: AppLayoutProps) {
  const [location] = useLocation();
  const currentKey = workspacePath(path || location);
  // Only the narrow reader uses document scrolling. All histories stay bounded.
  return (
    <AppWindowFrame documentScroll={currentKey.startsWith("/transcript/")}>
      <BackendOfflineBanner starting={<StartingWorkspace />}>
        <Workspace currentKey={currentKey}>{children}</Workspace>
      </BackendOfflineBanner>
    </AppWindowFrame>
  );
}

/**
 * The real frame while the local service starts. Choosing a page works at
 * once and that page opens as soon as the service is ready. Nothing here may
 * request data, open the socket or mount a page.
 */
export function StartingWorkspace() {
  const [location] = useLocation();
  const path = workspacePath(location);
  const { collapsed, toggle } = useSidebar();
  return (
    <div className="flex min-h-0 flex-1">
      <aside data-collapsed={collapsed} className={sidebarClass(collapsed)}>
        <Navigation currentPath={path} reading={false} collapsed={collapsed} onToggle={toggle} />
      </aside>
      <main data-page-accent={pageAccent(path)} className="flex min-h-0 min-w-0 flex-1 flex-col">
        <StartingScriber />
      </main>
    </div>
  );
}

function focusMainContent() {
  document.getElementById("main-content")?.focus({ preventScroll: true });
}

// The palette has several launchers and no single Radix DialogTrigger.
function rememberCommandFocus(target: Element | null, page: string) {
  const field = target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement ? target : null;
  const start = field?.selectionStart;
  const end = field?.selectionEnd;
  const direction = field?.selectionDirection;
  return (currentPage: string) => {
    if (
      page === currentPage &&
      target instanceof HTMLElement &&
      target.isConnected &&
      !target.closest("[hidden], [inert]")
    ) {
      target.focus({ preventScroll: true });
      if (field && start != null && end != null && field.selectionStart != null) {
        field.setSelectionRange(start, end, direction ?? undefined);
      }
    }
    if (document.activeElement === document.body) focusMainContent();
  };
}

function Workspace({ children, currentKey }: { children: React.ReactNode; currentKey: string }) {
  useHistoryNavigation();
  const { t } = useI18n();
  const reader = currentKey.startsWith("/transcript/");
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const captureBars = useRef<HTMLDivElement>(null);
  const [inlineMeeting, setInlineMeeting] = useState("");
  const [readerOrigin, setReaderOrigin] = useState("");
  const currentPath = reader ? readerOrigin : currentKey;
  const [commandOpen, setCommandOpen] = useState(false);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const menuButton = useRef<HTMLButtonElement>(null);
  const focusAfterCommand = useRef<((page: string) => void) | null>(null);
  const { collapsed, toggle } = useSidebar();
  const queryClient = useQueryClient();
  const preload = useCallback(
    (href: string) => {
      void preloadRouteChunk(href)?.catch(() => undefined);
      preloadRouteData(queryClient, href);
    },
    [queryClient],
  );

  const handleOpenCommandPalette = useCallback(() => {
    focusAfterCommand.current = rememberCommandFocus(
      mobileNavOpen ? menuButton.current : document.activeElement,
      currentKey,
    );
    setMobileNavOpen(false);
    setCommandOpen(true);
  }, [currentKey, mobileNavOpen]);

  useEffect(() => {
    if (commandOpen || !focusAfterCommand.current) return;
    const focus = focusAfterCommand.current;
    focusAfterCommand.current = null;
    // Let a destination that already moved focus keep it.
    if (document.activeElement === document.body) focus(currentKey);
  }, [commandOpen, currentKey]);

  useEffect(() => {
    const down = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.altKey || e.shiftKey) return;
      if (e.key.toLowerCase() !== "k" || !(e.metaKey || e.ctrlKey)) return;
      if (
        !commandOpen &&
        !mobileNavOpen &&
        (document.body.dataset.modalOpen || document.querySelector('[aria-modal="true"], dialog[open]'))
      ) {
        return;
      }
      e.preventDefault();
      if (e.repeat) return;
      if (commandOpen) setCommandOpen(false);
      else handleOpenCommandPalette();
    };
    // Only intercept before cmdk's Ctrl+K (previous option) inside the palette.
    // Elsewhere let the focused control or shortcut recorder handle the key first.
    document.addEventListener("keydown", down, commandOpen);
    return () => document.removeEventListener("keydown", down, commandOpen);
  }, [commandOpen, handleOpenCommandPalette, mobileNavOpen]);

  useLayoutEffect(() => {
    // The narrow reader scrolls the document. Its sticky toolbar must clear
    // meeting controls and notices, including when a meeting title wraps.
    const bars = captureBars.current;
    const frame = bars?.parentElement;
    if (!reader || !bars || !frame || typeof ResizeObserver === "undefined") return;
    // Every element inherits this property, so a write restyles the whole
    // transcript. The stylesheet already falls back to zero without bars.
    let height = 0;
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.height === height) return;
      height = entry.contentRect.height;
      frame.style.setProperty("--capture-bar-height", height + "px");
    });
    observer.observe(bars);
    return () => {
      observer.disconnect();
      frame.style.removeProperty("--capture-bar-height");
    };
  }, [reader]);

  useLayoutEffect(() => {
    scrollContainerRef.current?.scrollTo({ top: 0, left: 0, behavior: "auto" });
  }, [currentKey]);

  return (
    <>
      <a
        href="#main-content"
        onClick={(event) => {
          event.preventDefault();
          focusMainContent();
        }}
        className={cn(
          "sr-only focus:not-sr-only focus:absolute focus:left-3 focus:top-3 focus:z-[60]",
          "rounded-md bg-background px-3 py-2 text-sm text-foreground shadow-md",
        )}
      >
        {t("Skip to main content")}
      </a>

      <div ref={captureBars} className="sticky top-0 z-40 shrink-0">
        <ActiveMeetingPill inlineMeeting={inlineMeeting} />
        <HeldDictationBar />
        <SettingsConfirmation />
      </div>

      <div className="flex min-h-0 flex-1 flex-col md:flex-row md:overflow-hidden">
        <header className="sticky top-0 z-30 flex shrink-0 items-center justify-between border-b border-border bg-background px-2 py-1 md:hidden">
          <div className="flex min-w-0 items-center gap-1.5">
            <Sheet open={mobileNavOpen} onOpenChange={setMobileNavOpen}>
              <SheetTrigger asChild>
                <Button
                  ref={menuButton}
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="min-h-[44px] min-w-[44px]"
                  aria-label={t("Open navigation")}
                >
                  <Menu className="h-5 w-5" />
                </Button>
              </SheetTrigger>
              <SheetContent
                side="left"
                aria-describedby={undefined}
                onCloseAutoFocus={(event) => {
                  if (document.activeElement !== document.body) event.preventDefault();
                }}
                className="flex h-full w-[280px] flex-col gap-0 overflow-y-auto border-r border-border bg-sidebar px-4 pb-5 pt-1"
              >
                <SheetTitle className="sr-only">{t("Main navigation")}</SheetTitle>
                <Navigation
                  currentPath={currentPath}
                  reading={reader}
                  onNavigate={() => setMobileNavOpen(false)}
                  onSearch={handleOpenCommandPalette}
                  onPreload={preload}
                />
              </SheetContent>
            </Sheet>
            <div className="peer empty:hidden" id="mobile-recording-control" />
            <div className="hidden peer-empty:flex">
              <Brand />
            </div>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="min-h-[44px] min-w-[44px]"
            onClick={handleOpenCommandPalette}
            aria-label={t("Open command palette")}
          >
            <SearchIcon className="h-[18px] w-[18px]" />
          </Button>
        </header>

        <aside data-collapsed={collapsed} className={sidebarClass(collapsed)}>
          <Navigation
            currentPath={currentPath}
            reading={reader}
            collapsed={collapsed}
            onToggle={toggle}
            onSearch={handleOpenCommandPalette}
            onPreload={preload}
          />
        </aside>

        <main id="main-content" tabIndex={-1} className="flex min-h-0 min-w-0 flex-1 flex-col outline-none">
          <PodcastPlayback path={currentKey}>
            <div
              className={cn(
                "relative min-h-0 min-w-0 flex-1 bg-background",
                reader ? "md:overflow-hidden" : "overflow-hidden",
              )}
            >
              <div
                ref={scrollContainerRef}
                className={cn(
                  "app-scroll-viewport h-full min-w-0",
                  reader ? "md:overflow-x-hidden md:overflow-y-auto" : "overflow-x-hidden overflow-y-auto",
                )}
                data-app-scroll-container="true"
              >
                <div className="app-scroll-content min-h-full min-w-0 bg-background">
                  <AppScrollContainerContext.Provider value={scrollContainerRef}>
                    <MeetingControlsContext.Provider value={setInlineMeeting}>
                      <ReaderOriginContext.Provider value={setReaderOrigin}>
                        <PageAccentContext.Provider value={pageAccent(currentPath)}>
                          {children}
                        </PageAccentContext.Provider>
                      </ReaderOriginContext.Provider>
                    </MeetingControlsContext.Provider>
                  </AppScrollContainerContext.Provider>
                </div>
              </div>
              <AppOverlayScrollbar scrollContainerRef={scrollContainerRef} />
              {currentKey !== "/" && <ActiveDictationBar />}
            </div>
          </PodcastPlayback>
        </main>
      </div>

      <Suspense fallback={null}>
        {commandOpen && (
          <CommandPalette
            open={commandOpen}
            onOpenChange={(open, reason) => {
              if (reason === "navigate") focusAfterCommand.current = focusMainContent;
              setCommandOpen(open);
            }}
          />
        )}
      </Suspense>
    </>
  );
}
