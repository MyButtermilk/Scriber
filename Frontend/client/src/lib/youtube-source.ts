import type { MouseEvent } from "react";
import { isTauriRuntime } from "@/lib/backend";

export function normalizeYoutubeSourceUrl(value: string | null | undefined): string {
  const rawValue = String(value || "").trim();
  if (!rawValue || /\s/.test(rawValue)) return "";

  let parsed: URL;
  try {
    parsed = new URL(rawValue);
  } catch {
    try {
      parsed = new URL(rawValue.startsWith("//") ? `https:${rawValue}` : `https://${rawValue}`);
    } catch {
      return "";
    }
  }

  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return "";
  if (parsed.username || parsed.password || parsed.port) return "";
  const hostname = parsed.hostname.toLowerCase().replace(/\.$/, "");
  const trustedHost =
    hostname === "youtu.be" ||
    hostname === "youtube.com" ||
    hostname.endsWith(".youtube.com") ||
    hostname === "youtube-nocookie.com" ||
    hostname.endsWith(".youtube-nocookie.com");
  return trustedHost ? parsed.toString() : "";
}

async function openYoutubeSourceUrl(url: string): Promise<void> {
  try {
    const { openUrl } = await import("@tauri-apps/plugin-opener");
    await openUrl(url);
  } catch {
    window.open(url, "_blank", "noopener,noreferrer");
  }
}

export function youtubeSourceLink(value: string | null | undefined) {
  const href = normalizeYoutubeSourceUrl(value);
  if (!href) return null;
  return {
    href,
    target: "_blank",
    rel: "noopener noreferrer",
    onClick: (event: MouseEvent<HTMLAnchorElement>) => {
      if (!isTauriRuntime()) return;
      event.preventDefault();
      void openYoutubeSourceUrl(href);
    },
  };
}
