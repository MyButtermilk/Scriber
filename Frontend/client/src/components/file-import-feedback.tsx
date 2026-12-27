import { Link } from "wouter";
import { ToastAction } from "@/components/ui/toast";
import { toast } from "@/hooks/use-toast";
import { formatNumberNow, translateNow } from "@/i18n";
import {
  getFileUploadSnapshot,
  reviewFileImport,
  type FileImportNotice,
  type FileUploadBatchResult,
} from "@/lib/file-upload-store";
import { mayHaveStarted } from "@/lib/media-recovery";

type Navigate = (path: string) => void;

export function notifyClosedFileImports(notice: FileImportNotice) {
  const issues = [
    notice.failed === true && translateNow("File import unsuccessful"),
    notice.unconfirmed === true && translateNow("Upload not confirmed"),
    notice.duplicate === true && translateNow("Already in history"),
  ].filter(Boolean);
  if (!issues.length) return;
  const label = translateNow("Review in Files");
  toast({
    title: issues.join(" · "),
    description: translateNow("Check history first. Select the original file only if you need a new attempt."),
    duration: 15_000,
    action: (
      <ToastAction altText={label} asChild>
        <Link href="/file">{label}</Link>
      </ToastAction>
    ),
  });
}

function visible(element?: Element | null) {
  const box = element?.getBoundingClientRect();
  return box && box.top < window.innerHeight - 40 && box.bottom > 40;
}

export function reviewMatch(id: string, navigate: Navigate) {
  if (reviewFileImport(id) && window.location.pathname !== "/file") navigate("/file");
}

export function notifyFileMatches(ids: string[], navigate: Navigate) {
  const imports = new Set(ids);
  const matches = getFileUploadSnapshot().items.filter((item) => item.duplicate && imports.has(item.id));
  const first = matches[0];
  if (!first || visible(document.querySelector(`[data-import-id="${first.id}"] .media-duplicate`))) return;
  const label = translateNow("Review in Files");
  toast({
    title: translateNow("Already in history"),
    description:
      matches.length === 1
        ? translateNow("You can open the existing entry for “{{file}}”.", { file: first.fileName })
        : translateNow("{{count}} files already have entries. You can review each one.", {
            count: formatNumberNow(matches.length),
          }),
    duration: 8000,
    action: (
      <ToastAction altText={label} onClick={() => reviewMatch(first.id, navigate)}>
        {label}
      </ToastAction>
    ),
  });
}

export async function finishFileImport(batch: Promise<FileUploadBatchResult>, refresh: () => void, navigate: Navigate) {
  try {
    const result = await batch;
    if (!result.responses.length && !result.failures.length && !result.duplicateIds?.length) return;
    refresh();
    const failure = result.failures.find((entry) => mayHaveStarted(entry.recovery)) || result.failures[0];
    if (failure) {
      if (visible(document.querySelector("#file-import-list [role=alert]"))) return;
      const { recovery } = failure;
      toast({
        title: result.responses.length ? translateNow("Some uploads need attention") : translateNow(recovery.title),
        description: translateNow("{{file}}: {{error}}", {
          file: failure.fileName,
          error: translateNow(recovery.guidance),
        }),
        variant: mayHaveStarted(recovery) ? "default" : "destructive",
        duration: 8000,
      });
    } else if (result.duplicateIds?.length) {
      notifyFileMatches(result.duplicateIds, navigate);
    } else {
      const count = result.responses.length;
      toast({
        title: count === 1 ? translateNow("File uploaded") : translateNow("Files uploaded"),
        description:
          count === 1
            ? translateNow("Transcription started…")
            : translateNow("{{count}} transcriptions started…", { count: formatNumberNow(count) }),
        duration: 3000,
      });
    }
  } catch {
    toast({ title: translateNow("Upload failed"), variant: "destructive", duration: 5000 });
  }
}
