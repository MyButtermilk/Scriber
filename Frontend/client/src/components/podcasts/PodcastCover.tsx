import { useLayoutEffect, useRef, useState } from "react";
import { mediaSeed } from "@/lib/media-art";
import { apiUrl } from "@/lib/backend";
import { cn } from "@/lib/utils";

export type PodcastCoverSize = "rail" | "result" | "header" | "hero";

// Remember covers that already decoded in this session so switching back to
// Podcasts renders cached artwork immediately without a fallback-icon flash.
const MAX_CACHED_COVER_URLS = 256;
const loadedCoverUrls = new Set<string>();

function rememberLoadedCover(url: string) {
  if (!url) return;
  if (loadedCoverUrls.size >= MAX_CACHED_COVER_URLS && !loadedCoverUrls.has(url)) {
    const oldest = loadedCoverUrls.values().next().value;
    if (oldest) loadedCoverUrls.delete(oldest);
  }
  loadedCoverUrls.add(url);
}

interface PodcastCoverProps {
  /** Subscription or search-result ID; both resolve through the same artwork route. */
  id?: string;
  title?: string;
  /** False when the backend knows there is no cover, so no request is made. */
  hasArtwork?: boolean;
  /** Cover version from the backend; versioned URLs may be cached by the browser. */
  version?: string;
  size?: PodcastCoverSize;
  className?: string;
}

const inks = [
  ["#183954", "#f0ac75", "#f5e8ce"],
  ["#25413e", "#c5e488", "#70b3a5"],
  ["#523664", "#fdb6aa", "#cbb7e6"],
  ["#86453c", "#eaa456", "#ffddd7"],
  ["#10505e", "#9ddec6", "#f8bc65"],
  ["#384482", "#a6caec", "#f4d791"],
] as const;

function CoverArt({ seed }: { seed: number }) {
  const [ink, paper, accent] = inks[seed % inks.length];
  const motif = (seed >>> 8) % 4;
  return (
    <svg viewBox="0 0 64 64" aria-hidden="true" className="podcast-cover__mark">
      <path fill={ink} d="M0 0h64v64H0z" />
      {motif === 0 ? (
        <>
          <circle fill={accent} cx="48" cy="14" r="8" />
          <path fill={paper} d="M0 48 10 32l11 6 16-18 27 15v29H0Z" />
          <path fill={ink} d="m0 63 18-21 11 8 15-12 20 18v8H0Z" />
        </>
      ) : motif === 1 ? (
        <>
          <circle cx="8" cy="14" r="34" fill={paper} />
          <path d="M18 64V27a20 20 0 0 1 40 0v37Z" fill={accent} />
          <circle cx="38" cy="27" r="11" fill={ink} />
          <path d="M27 27v18q11 13 22 0V27" fill="none" stroke={ink} strokeWidth="3" />
        </>
      ) : motif === 2 ? (
        <>
          <circle fill={accent} cx="47" cy="44" r="32" />
          <path fill={paper} d="M0 9h43v27H21L9 49V36H0Z" />
          <path stroke={ink} strokeWidth="3" strokeLinecap="round" d="M10 21v4m6-10v14m6-10v7m6-9v11m6-7v3" />
        </>
      ) : (
        <>
          <circle fill={paper} cx="11" cy="59" r="24" />
          <g fill="none" stroke={accent} strokeWidth="3">
            <circle cx="50" cy="10" r="45" />
            <circle cx="50" cy="10" r="34" />
            <circle cx="50" cy="10" r="23" />
          </g>
          <circle fill={paper} cx="50" cy="10" r="11" />
        </>
      )}
    </svg>
  );
}

/**
 * Podcast cover artwork served by the local backend, with local illustrations as
 * fallback while loading, when no cover is known, or when it fails to load.
 * Decorative: the podcast title is always rendered next to it.
 */
export function PodcastCover({ id, title, hasArtwork = true, version, size = "rail", className }: PodcastCoverProps) {
  const query = version ? `?v=${encodeURIComponent(version)}` : "";
  const src = id && hasArtwork ? apiUrl(`/api/podcasts/artwork/${encodeURIComponent(id)}${query}`) : "";
  const imgRef = useRef<HTMLImageElement | null>(null);
  const [failedSrc, setFailedSrc] = useState("");
  const [loadedSrc, setLoadedSrc] = useState(() => (src && loadedCoverUrls.has(src) ? src : ""));
  const [instantSrc, setInstantSrc] = useState(loadedSrc);

  useLayoutEffect(() => {
    if (!src) return;
    if (loadedCoverUrls.has(src)) {
      setLoadedSrc(src);
      setInstantSrc(src);
      return;
    }
    const img = imgRef.current;
    if (img && img.complete && img.naturalWidth > 0) {
      rememberLoadedCover(src);
      setLoadedSrc(src);
      setInstantSrc(src);
    }
  }, [src]);

  const showImage = Boolean(src) && failedSrc !== src;
  const isLoaded = showImage && (loadedSrc === src || loadedCoverUrls.has(src));
  const isInstant = isLoaded && instantSrc === src;

  return (
    <span
      className={cn("podcast-cover", `podcast-cover--${size}`, className)}
      data-cover-state={showImage ? (isLoaded ? "image" : "loading") : "fallback"}
      data-cover-instant={isInstant ? "true" : "false"}
      aria-hidden="true"
    >
      {!isLoaded && <CoverArt seed={mediaSeed(title || id || "Scriber")} />}
      {showImage ? (
        <img
          ref={imgRef}
          src={src}
          alt=""
          loading={size === "result" ? "lazy" : "eager"}
          decoding="async"
          draggable={false}
          className="podcast-cover__image"
          onLoad={() => {
            rememberLoadedCover(src);
            setLoadedSrc(src);
          }}
          onError={() => setFailedSrc(src)}
        />
      ) : null}
    </span>
  );
}
