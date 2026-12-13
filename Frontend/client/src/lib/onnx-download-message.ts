import type { TranslationValues } from "@/i18n";
import { modelDownloadHelp } from "./local-polishing-help";

type Translate = (source: string, values?: TranslationValues) => string;
type FormatNumber = (value: number, options?: Intl.NumberFormatOptions) => string;

// Only known public artifacts may appear by name. Other transfers still show
// the progress bar and percentage, without echoing arbitrary service text.
const ONNX_FILENAME =
  /^(?:(?:encoder|decoder(?:_joint)?)[-_]model(?:[-_.](?:int8|fp16|fp32))?\.onnx(?:\.data)?|config\.json|vocab\.txt|parakeet-primeline-onnx-v1\.(?:zip(?:\.sha256)?|manifest\.json))$/;
const COHERE_FILES = new Set([
  "LICENSE",
  "generation_config.json",
  "processor_config.json",
  "special_tokens_map.json",
  "tokenizer_config.json",
  "tokenizer.json",
  "decoder_q4.onnx",
  "encoder_q4.onnx",
]);

function localizeByteLabel(value: string, formatNumber: FormatNumber): string | null {
  const match = /^(\d{1,14}(?:\.\d{1,3})?)\s*(B|KB|MB|GB)$/.exec(value.trim());
  if (!match) return null;

  const fractionDigits = match[1].includes(".") ? match[1].split(".")[1].length : 0;
  return `${formatNumber(Number(match[1]), {
    minimumFractionDigits: fractionDigits,
    maximumFractionDigits: fractionDigits,
  })} ${match[2]}`;
}

export function localizeOnnxDownloadMessage(
  value: string | null | undefined,
  t: Translate,
  formatNumber: FormatNumber,
): string {
  const source = typeof value === "string" ? value.trim() : "";

  const modelFilesMatch = /^Downloading model files \((int8|fp16|fp32|q4)\)\. This can take a while\.\.\.$/.exec(
    source,
  );
  if (modelFilesMatch) {
    return t("Downloading model files ({{quantization}}). This can take a while...", {
      quantization: modelFilesMatch[1],
    });
  }

  const fileCountMatch = /^Downloading files (\d{1,7})\/(\d{1,7})\.\.\.$/.exec(source);
  if (fileCountMatch) {
    return t("Downloading files {{current}}/{{total}}...", {
      current: formatNumber(Number(fileCountMatch[1])),
      total: formatNumber(Number(fileCountMatch[2])),
    });
  }

  const bytes = /^Downloading (?:onnx\/)?([\w.-]{1,100}) \(([^/]{1,24})\/([^)]{1,24})\)$/.exec(source);
  if (bytes && (ONNX_FILENAME.test(bytes[1]) || COHERE_FILES.has(bytes[1]))) {
    const downloaded = localizeByteLabel(bytes[2], formatNumber);
    const total = localizeByteLabel(bytes[3], formatNumber);
    if (downloaded && total)
      return t("Downloading {{file}} ({{downloaded}}/{{total}})", { file: bytes[1], downloaded, total });
  }

  if (source.startsWith("Download failed") || source.startsWith("Model verification failed."))
    return modelDownloadHelp(source, t);
  if (source === "Checking local files...") return t("Checking local files...");
  if (source === "Verifying model files...") return t("Verifying model files...");
  if (source === "Preparing local model package...") return t("Preparing local model package...");
  if (source === "Starting download...") return t("Starting download...");
  return t("Downloading...");
}
