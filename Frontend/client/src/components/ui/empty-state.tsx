import { Mic, Youtube, UploadCloud, FileText } from "lucide-react";
import { useI18n } from "@/i18n";

interface EmptyStateProps {
  type: "mic" | "youtube" | "file" | "transcript";
  title?: string;
  description?: string;
}

const iconMap = {
  mic: Mic,
  youtube: Youtube,
  file: UploadCloud,
  transcript: FileText,
};

const defaultContent = {
  mic: {
    title: "No recordings yet",
    description: "Use the microphone button to record your first transcript.",
  },
  youtube: {
    title: "No videos transcribed",
    description: "Search for a YouTube video or paste a URL to get started.",
  },
  file: {
    title: "No files uploaded",
    description: "Choose an audio or video file above to create a transcript.",
  },
  transcript: {
    title: "Transcript not found",
    description: "This transcript may have been deleted or doesn't exist.",
  },
};

export function EmptyState({ type, title, description }: EmptyStateProps) {
  const { t } = useI18n();
  const Icon = iconMap[type];
  const content = defaultContent[type];

  return (
    <div className="empty-state-container">
      <Icon aria-hidden="true" className="size-6 shrink-0 text-muted-foreground" />
      <div>
        <h3 className="font-semibold text-balance">{t(title || content.title)}</h3>
        <p className="mt-1 text-muted-foreground text-pretty">{t(description || content.description)}</p>
      </div>
    </div>
  );
}
