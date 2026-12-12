import type {
  LocalPolishingModelInfo,
  LocalPolishingModelsResponse,
  LocalPolishingModelStatus,
  LocalPolishingVariant,
} from "@/lib/api-types";

export const LOCAL_POLISHING_VARIANTS = ["qad_q4_0"] as const satisfies readonly LocalPolishingVariant[];
export const LOCAL_POLISHING_MODEL_LABEL = "LFM2.5 350M · QAD Q4_0";

export interface LocalPolishingProgressUpdate {
  variant: LocalPolishingVariant;
  status: LocalPolishingModelStatus;
  operationId?: string;
  progress?: number;
  bytesReceived?: number;
  bytesTotal?: number;
  etaSeconds?: number;
  message?: string;
  errorCode?: string;
  installed?: boolean;
  active?: boolean;
  runtimeReady?: boolean;
  runtimeError?: string;
  code?: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function optionalString(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

function optionalNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function optionalBoolean(value: unknown): boolean | undefined {
  return typeof value === "boolean" ? value : undefined;
}

function isVariant(value: unknown): value is LocalPolishingVariant {
  return value === "qad_q4_0";
}

function normalizeStatus(value: unknown): LocalPolishingModelStatus {
  if (
    value === "downloading" ||
    value === "verifying" ||
    value === "cancelling" ||
    value === "cancelled" ||
    value === "ready" ||
    value === "unavailable" ||
    value === "error"
  ) {
    return value;
  }
  return "not_installed";
}

function normalizeProgress(value: unknown): number | undefined {
  const numeric = optionalNumber(value);
  return numeric === undefined ? undefined : Math.min(100, Math.max(0, numeric));
}

function normalizeModel(value: unknown): LocalPolishingModelInfo | null {
  if (!isRecord(value) || !isVariant(value.variant)) {
    return null;
  }
  const status = normalizeStatus(value.status);
  const eta = optionalNumber(value.etaSeconds);
  return {
    variant: value.variant,
    name: optionalString(value.name),
    description: optionalString(value.description),
    status,
    installed: optionalBoolean(value.installed) ?? status === "ready",
    active: optionalBoolean(value.active),
    runtimeReady: optionalBoolean(value.runtimeReady),
    runtimeError: optionalString(value.runtimeError),
    updateAvailable: optionalBoolean(value.updateAvailable),
    operationId:
      status === "downloading" || status === "verifying" || status === "cancelling"
        ? optionalString(value.operationId)
        : undefined,
    progress: normalizeProgress(value.progress),
    bytesReceived: optionalNumber(value.bytesReceived),
    bytesTotal: optionalNumber(value.bytesTotal),
    etaSeconds: status === "downloading" && eta !== undefined && eta > 0 ? eta : undefined,
    message: status === "error" ? optionalString(value.message) : undefined,
    errorCode: optionalString(value.errorCode) ?? optionalString(value.code),
    sizeBytes: optionalNumber(value.sizeBytes),
  };
}

export function normalizeLocalPolishingModelsResponse(value: unknown): LocalPolishingModelsResponse {
  if (!isRecord(value) || !Array.isArray(value.models)) {
    throw new Error("Local polishing model status is invalid.");
  }
  const models = value.models.map(normalizeModel).filter((model): model is LocalPolishingModelInfo => model !== null);
  return {
    available: value.available !== false,
    message: optionalString(value.message),
    currentVariant: isVariant(value.currentVariant) ? value.currentVariant : undefined,
    models,
  };
}

// Installing verifies the files. The explicit local selection starts the
// runtime in the settings service, so it can still be cold at this point.
export function canUseLocalPolishing(model?: LocalPolishingModelInfo) {
  return model?.status === "ready" && model.installed === true && !model.runtimeError;
}

export function mergeLocalPolishingProgress(
  current: LocalPolishingModelsResponse | null,
  update: LocalPolishingProgressUpdate,
): LocalPolishingModelsResponse | null {
  if (!current) {
    return current;
  }
  const existing = current.models.find((model) => model.variant === update.variant);
  // WebSocket events are snapshots, not patches. The server omits absent
  // fields (including old operation IDs, errors and estimates).
  const next = normalizeModel({
    name: existing?.name,
    description: existing?.description,
    sizeBytes: existing?.sizeBytes,
    updateAvailable: existing?.updateAvailable,
    ...update,
  });
  if (!next) return current;
  return {
    ...current,
    models: existing
      ? current.models.map((model) => (model.variant === update.variant ? next : model))
      : [...current.models, next],
  };
}
