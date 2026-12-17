import { useState, useEffect, useLayoutEffect, useCallback, useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "@/hooks/use-toast";
import { apiUrl } from "@/lib/backend";
import { getCachedSettingsSnapshot, loadSettingsBootstrapResources } from "@/lib/settings-bootstrap";
import { publishMicrophoneState } from "@/lib/microphone-state";
import { settingsWriterFor, useCleanupState, useSpeechState } from "@/lib/settings-writer";
import { useTextDraftStore } from "@/lib/text-draft-store";
import { fetchJsonWithTimeout, fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { ApiRequestError } from "@/lib/request-errors";
import type {
  DiarizationComponentStatus,
  LocalPolishingModelsResponse,
  LocalPolishingVariant,
  MicrophoneDevice,
  MicrophonesResponse,
  MeetingTranscriptionMode,
  OnnxModelInfo,
  OnnxModelsResponse,
  OverlayVisualizerStyle,
  SettingsResponse,
  SettingsUpdatePayload,
} from "@/lib/api-types";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useSettingsQueries } from "./useSettingsQueries";
import {
  initialDesktopUpdateStatus,
  subscribeDesktopUpdateStatus,
  type DesktopUpdateProgress,
  type DesktopUpdateStatus,
} from "@/lib/desktop-updates";
import {
  DEFAULT_OVERLAY_VISUALIZER_STYLE,
  DEFAULT_VISUALIZER_BAR_COUNT,
  normalizeOverlayVisualizerStyle,
  normalizeVisualizerBarCount,
} from "@/lib/visualizer-settings";
import {
  mergeLocalPolishingProgress,
  normalizeLocalPolishingModelsResponse,
  type LocalPolishingProgressUpdate,
} from "@/lib/local-polishing";
import { getCurrentLocale, translateNow, useI18n } from "@/i18n";
import {
  defaultPostProcessingPrompt,
  fixedEstimateExchangeRateLabel,
  isDefaultPostProcessingPrompt,
} from "@/lib/settings-presentation";
import { SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";
import { useSettingsNavigation } from "./useSettingsNavigation";
import {
  API_CREDENTIAL_SPECS,
  API_CREDENTIAL_SPEC_BY_ID,
  DEFAULT_AZURE_MAI_MODEL,
  DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
  DEFAULT_POST_PROCESSING_MODEL,
  DEFAULT_SUMMARIZATION_MODEL,
  MEETING_FINAL_STT_OPTIONS,
  MISSING_CREDENTIAL_CTA,
  POST_PROCESSING_FALLBACK_MODEL_VALUES,
  TRANSCRIPTION_MODEL_OPTIONS,
  createPostProcessingModelOptions,
  createProviderModelOptions,
  createSummarizationModelOptions,
  formatSettingsTimestamp,
  hasValue,
  isRemoteCredentialDialogProvider,
  localizedSettingsErrorNow,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
  selectedCustomOpenRouterModelCode,
  sortProviderOptionsByErrorRate,
  uniqueCredentialRequirements,
  type CredentialRequirement,
  type CredentialStatus,
  type SettingsTimestamp,
  type SummarizationModelOption,
} from "./settings-catalog";

function availableMicrophone(devices: MicrophoneDevice[] | null, id: string) {
  return !devices || id === "default" || devices.some((device) => device.deviceId === id) ? id : "default";
}

type ModelSection = "providers" | "cleanup";
type OnnxProgress = Extract<ScriberWebSocketMessage, { type: "onnx_download_progress" }>;
interface CatalogRead {
  controller: AbortController;
  interrupted?: boolean;
  polishing?: LocalPolishingProgressUpdate;
  onnx: Map<string, OnnxProgress>;
}

function withOnnxProgress(model: OnnxModelInfo, event: OnnxProgress): OnnxModelInfo {
  return {
    ...model,
    status: event.status,
    downloaded: event.status === "ready",
    progress: Number.isFinite(event.progress) ? Math.min(100, Math.max(0, event.progress)) : 0,
    message: event.message,
  };
}

export function useSettingsState() {
  const { t, locale, localeTag, formatDate, formatNumber, formatRelativeDate, formatFullDateTime } = useI18n();
  const [transcriptionProviderModels, setTranscriptionProviderModels] = useState<Record<string, string>>({});
  const summarizationModelOptions = useMemo(() => createSummarizationModelOptions(localeTag, t), [localeTag, t]);
  const postProcessingModelOptions = useMemo(() => createPostProcessingModelOptions(localeTag, t), [localeTag, t]);
  // Bootstrap runs once. Model codes are locale-invariant even though their
  // rendered labels and price details are rebuilt when the locale changes.
  const summarizationModelOptionsAtBootstrapRef = useRef(summarizationModelOptions);
  const postProcessingModelOptionsAtBootstrapRef = useRef(postProcessingModelOptions);
  const postProcessingFallbackModelOptions = useMemo(
    () =>
      postProcessingModelOptions.filter(
        (option) => option.group === "openrouter" && POST_PROCESSING_FALLBACK_MODEL_VALUES.has(option.value),
      ),
    [postProcessingModelOptions],
  );
  const estimateExchangeRateLabel = useMemo(() => fixedEstimateExchangeRateLabel(localeTag), [localeTag]);
  const queryClient = useQueryClient();
  const initialSettings =
    getCachedSettingsSnapshot() ?? queryClient.getQueryData<SettingsResponse>(["/api/settings"]) ?? null;
  const [apiKeyValues, setApiKeyValues] = useState<Record<string, string>>({});
  const [showApiKeys, setShowApiKeys] = useState<Record<string, boolean>>({});
  const [sonioxRegion, setSonioxRegion] = useState<"us" | "eu">(
    initialSettings?.sonioxRegion === "eu" ? "eu" : "us",
  );
  const [azureMaiRegion, setAzureMaiRegion] = useState("northeurope");
  const [azureMaiModel, setAzureMaiModel] = useState(DEFAULT_AZURE_MAI_MODEL);
  // Long typed values live in draft stores: a keystroke re-renders only its
  // field, while saves and resets read or write the latest text explicitly.
  const customVocabularyStore = useTextDraftStore(() => initialSettings?.customVocab || "");
  const savedCustomVocabularyRef = useRef(initialSettings?.customVocab || "");
  const pendingCustomVocabularyRef = useRef<string | null>(null);
  const customVocabularySaveInFlightRef = useRef<Promise<void> | null>(null);
  const writer = settingsWriterFor(queryClient);
  const summarizationPromptStore = useTextDraftStore(() => initialSettings?.summarizationPrompt || "");
  const postProcessingPromptStore = useTextDraftStore(
    () => initialSettings?.postProcessingPrompt || defaultPostProcessingPrompt(locale),
  );
  const [hotkey, setHotkey] = useState(initialSettings?.hotkey || initialSettings?.hotkeyRaw || "Ctrl + Shift + D");
  const [postProcessingHotkey, setPostProcessingHotkey] = useState(
    initialSettings?.postProcessingHotkey || initialSettings?.postProcessingHotkeyRaw || "Ctrl + Shift + F",
  );
  const [meetingHotkey, setMeetingHotkey] = useState(
    initialSettings?.meetingHotkey || initialSettings?.meetingHotkeyRaw || "Ctrl + Shift + M",
  );
  const [remoteDesktopHotkeys, setRemoteDesktopHotkeys] = useState(initialSettings?.remoteDesktopHotkeys === true);
  const [remoteDesktopHotkeysSaving, setRemoteDesktopHotkeysSaving] = useState(false);
  const [sonioxRealtimeModel, setSonioxRealtimeModel] = useState(initialSettings?.sonioxRealtimeModel || "stt-rt-v6");
  const [meetingTranscriptionMode, setMeetingTranscriptionMode] = useState<MeetingTranscriptionMode>(
    initialSettings?.meetingTranscriptionMode === "final_only" ? "final_only" : "live_final",
  );
  const [meetingFinalProvider, setMeetingFinalProvider] = useState(
    initialSettings?.meetingFinalProvider || "soniox_async",
  );
  const [meetingAnalysisModel, setMeetingAnalysisModel] = useState(
    initialSettings?.meetingAnalysisModel || initialSettings?.summarizationModel || DEFAULT_SUMMARIZATION_MODEL,
  );
  const [meetingSmartTurnEnabled, setMeetingSmartTurnEnabled] = useState(
    initialSettings?.meetingSmartTurnEnabled !== false,
  );
  const [meetingAutoAnalyze, setMeetingAutoAnalyze] = useState(initialSettings?.meetingAutoAnalyze !== false);
  const [meetingAecEnabled, setMeetingAecEnabled] = useState(initialSettings?.meetingAecEnabled !== false);
  const [meetingAudioRetentionDays, setMeetingAudioRetentionDays] = useState(
    initialSettings?.meetingAudioRetentionDays ?? 0,
  );
  const [speakerDiarizationFallbackEnabled, setSpeakerDiarizationFallbackEnabled] = useState(
    initialSettings?.speakerDiarizationFallbackEnabled !== false,
  );
  const [diarizationComponent, setDiarizationComponent] = useState<DiarizationComponentStatus | null>(null);
  const [diarizationComponentPending, setDiarizationComponentPending] = useState(false);
  const [recordingMode, setRecordingMode] = useState(
    initialSettings ? (initialSettings.mode === "push_to_talk" ? "press_hold" : "start_stop") : "press_hold",
  );
  const [isRecordingHotkey, setIsRecordingHotkey] = useState(false);
  const [isRecordingPostProcessingHotkey, setIsRecordingPostProcessingHotkey] = useState(false);
  const [isRecordingMeetingHotkey, setIsRecordingMeetingHotkey] = useState(false);
  const hotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const postProcessingHotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const meetingHotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const [credentialStatus, setCredentialStatus] = useState<Record<string, CredentialStatus>>({});
  const savingCredentials = useRef(new Map<string, symbol>());
  const [credentialDialogProvider, setCredentialDialogProvider] = useState<string | null>(null);
  const [showReadyProvidersOnly, setShowReadyProvidersOnly] = useState(false);
  const credentialOrigin = useRef<HTMLElement | null>(null);

  const [inputDevices, setInputDevices] = useState<MicrophoneDevice[] | null>(null);
  // A device event or focus refresh supersedes the shared startup snapshot.
  const currentDevices = useRef<MicrophoneDevice[] | null>(null);
  const deviceRefresh = useRef<AbortController | null>(null);
  const micUserEditedRef = useRef(false);
  const favoriteUserEditedRef = useRef(false);
  const resolvedMicrophonesRef = useRef<{ resolvedMicDevice?: string; resolvedFavoriteMic?: string } | null>(null);
  const [selectedDeviceId, setSelectedDeviceIdRaw] = useState("default");
  const setSelectedDeviceId = useCallback((value: string) => {
    micUserEditedRef.current = true;
    setSelectedDeviceIdRaw(value);
  }, []);
  const { model: transcriptionModel, phase: speechPhase } = useSpeechState();
  const [summarizationModel, setSummarizationModel] = useState(
    initialSettings?.summarizationModel || DEFAULT_SUMMARIZATION_MODEL,
  );
  const customSummarizationModelStore = useTextDraftStore();
  const [customSummarizationModelInvalid, setCustomSummarizationModelInvalid] = useState(false);
  const [postProcessingModel, setPostProcessingModel] = useState(
    initialSettings?.postProcessingModel || DEFAULT_POST_PROCESSING_MODEL,
  );
  const customPostProcessingModelStore = useTextDraftStore();
  const [customPostProcessingModelInvalid, setCustomPostProcessingModelInvalid] = useState(false);
  const [postProcessingFallbackModel, setPostProcessingFallbackModel] = useState(
    initialSettings?.postProcessingFallbackModel || DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
  );
  const [autoSummarize, setAutoSummarize] = useState(initialSettings?.autoSummarize === true);
  const [youtubePreferCaptions, setYoutubePreferCaptions] = useState(initialSettings?.youtubePreferCaptions !== false);
  const [voiceprintLibraryOptIn, setVoiceprintLibraryOptIn] = useState(initialSettings?.voiceprintLibraryOptIn === true);
  const cleanup = useCleanupState();
  const postProcessingEnabled = cleanup.enabled;
  const postProcessingEngine = cleanup.engine;
  const localPolishingVariant: LocalPolishingVariant = "qad_q4_0";
  const [language, setLanguage] = useState(initialSettings?.language || "auto");
  const [visualizerBarCount, setVisualizerBarCount] = useState(
    initialSettings ? normalizeVisualizerBarCount(initialSettings.visualizerBarCount) : DEFAULT_VISUALIZER_BAR_COUNT,
  );
  const [overlayVisualizerStyle, setOverlayVisualizerStyle] = useState<OverlayVisualizerStyle>(
    initialSettings
      ? normalizeOverlayVisualizerStyle(initialSettings.overlayVisualizerStyle)
      : DEFAULT_OVERLAY_VISUALIZER_STYLE,
  );
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [autostartAvailable, setAutostartAvailable] = useState(false);
  const [diagnosticLoggingEnabled, setDiagnosticLoggingEnabled] = useState(
    initialSettings?.diagnosticLoggingEnabled !== false,
  );
  const [diagnosticLoggingSaving, setDiagnosticLoggingSaving] = useState(false);
  const diagnosticLoggingSavingRef = useRef(false);
  const [settingsLoaded, setSettingsLoaded] = useState(Boolean(initialSettings));
  const { activeSettingsSection, requestSettingsSection } = useSettingsNavigation(settingsLoaded);
  const [settingsError, setSettingsError] = useState("");
  const [desktopUpdate, setDesktopUpdate] = useState<DesktopUpdateStatus>(initialDesktopUpdateStatus);
  const [desktopUpdateProgress, setDesktopUpdateProgress] = useState<DesktopUpdateProgress | null>(null);
  const [isCheckingDesktopUpdate, setIsCheckingDesktopUpdate] = useState(false);
  const [isInstallingDesktopUpdate, setIsInstallingDesktopUpdate] = useState(false);
  const [micAlwaysOn, setMicAlwaysOn] = useState(initialSettings?.micAlwaysOn === true);
  const [micAutoStopEnabled, setMicAutoStopEnabled] = useState(initialSettings?.micAutoStopEnabled === true);
  const [micAutoStopSilenceSeconds, setMicAutoStopSilenceSeconds] = useState(
    initialSettings?.micAutoStopSilenceSeconds ?? 5,
  );
  const [micAutoStopSaving, setMicAutoStopSaving] = useState(false);
  const [segmentSpeechWithVad, setSegmentSpeechWithVad] = useState(initialSettings?.segmentSpeechWithVad === true);
  const [segmentSpeechWithVadSaving, setSegmentSpeechWithVadSaving] = useState(false);
  const [favoriteMic, setFavoriteMicRaw] = useState(initialSettings?.favoriteMic || "");
  const setFavoriteMic = useCallback((value: string) => {
    favoriteUserEditedRef.current = true;
    setFavoriteMicRaw(value);
  }, []);
  const [voiceLibraryDeleteOpen, setVoiceLibraryDeleteOpen] = useState(false);
  const [voiceLibraryDeletePending, setVoiceLibraryDeletePending] = useState(false);
  const [playingSpeakerProfileId, setPlayingSpeakerProfileId] = useState("");
  const speakerPreviewAudioRef = useRef<HTMLAudioElement | null>(null);

  const [onnxAvailable, setOnnxAvailable] = useState<boolean | null>(null);
  const [onnxMessage, setOnnxMessage] = useState("");
  const [onnxModels, setOnnxModels] = useState<OnnxModelInfo[]>([]);
  const [onnxModel, setOnnxModel] = useState("");
  const [onnxQuantization, setOnnxQuantization] = useState("int8");
  const [onnxSelectionPending, setOnnxSelectionPending] = useState(false);
  const onnxModelActionInFlightRef = useRef<Set<string>>(new Set());
  const [localPolishingCatalog, setLocalPolishingCatalog] = useState<LocalPolishingModelsResponse | null>(null);
  const [localPolishingLoading, setLocalPolishingLoading] = useState(false);
  const [localPolishingError, setLocalPolishingError] = useState("");
  const localPolishingActionInFlightRef = useRef<Set<string>>(new Set());
  const modelSection =
    settingsLoaded && !settingsError && (activeSettingsSection === "cleanup" || activeSettingsSection === "providers")
      ? activeSettingsSection
      : null;
  const visibleModelSection = useRef<ModelSection | null>(null);
  const modelRead = useRef<CatalogRead | null>(null);

  const queries = useSettingsQueries(activeSettingsSection === "meetings" && settingsLoaded && !settingsError);
  const { speakerProfilesQuery, meetingProfilesQuery } = queries;

  useEffect(() => {
    return subscribeDesktopUpdateStatus(setDesktopUpdate);
  }, []);

  useEffect(() => {
    const openRequestedCredential = (provider: string) => {
      if (!isRemoteCredentialDialogProvider(provider)) {
        return;
      }
      requestSettingsSection("apiKeys");
      setCredentialDialogProvider(provider);
    };

    const consumeRequestedCredential = () => {
      let provider: string;
      try {
        provider = window.sessionStorage.getItem(SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY) || "";
        if (provider) {
          window.sessionStorage.removeItem(SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY);
        }
      } catch {
        return;
      }
      openRequestedCredential(provider);
    };

    const handleCredentialRequest = (event: Event) => {
      const provider = String((event as CustomEvent<{ provider?: string }>).detail?.provider || "");
      openRequestedCredential(provider);
    };

    consumeRequestedCredential();
    const retryTimer = window.setTimeout(consumeRequestedCredential, 120);
    window.addEventListener("scriber-open-settings-credential", handleCredentialRequest);
    return () => {
      window.clearTimeout(retryTimer);
      window.removeEventListener("scriber-open-settings-credential", handleCredentialRequest);
    };
  }, [requestSettingsSection]);

  const returnToOrigin = useCallback((event: Event) => {
    const trigger = credentialOrigin.current;
    credentialOrigin.current = null;
    if (trigger?.isConnected) {
      event.preventDefault();
      trigger.focus({ preventScroll: true });
    }
  }, []);

  const openCredentialDialog = useCallback((requirement: CredentialRequirement | null) => {
    if (!requirement) {
      return;
    }
    credentialOrigin.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setCredentialDialogProvider(requirement.provider);
  }, []);

  const credentialDialogProps = (credentialId: string) => ({
    open: credentialDialogProvider === credentialId,
    onOpenChange: (open: boolean) => {
      if (open) {
        credentialOrigin.current = null;
      } else {
        setShowApiKeys((shown) => (shown[credentialId] ? { ...shown, [credentialId]: false } : shown));
      }
      setCredentialDialogProvider((current) => {
        if (open) {
          return credentialId;
        }
        return current === credentialId ? null : current;
      });
    },
    onCloseAutoFocus: returnToOrigin,
  });

  const isCredentialReady = useCallback(
    (requirement: CredentialRequirement | null) => {
      if (!requirement) return true;
      const id = API_CREDENTIAL_SPEC_BY_ID[requirement.provider]?.credentialId;
      return Boolean(
        id &&
        credentialStatus[id] === "saved" &&
        hasValue(apiKeyValues[id]) &&
        (id !== "Azure" || hasValue(azureMaiRegion)),
      );
    },
    [apiKeyValues, azureMaiRegion, credentialStatus],
  );

  const missingCredentialReason = useCallback(
    (requirement: CredentialRequirement | null) =>
      isCredentialReady(requirement) ? undefined : t(MISSING_CREDENTIAL_CTA),
    [isCredentialReady, t],
  );

  const missingCredential = (requirement: CredentialRequirement | null) =>
    isCredentialReady(requirement) ? null : requirement;
  const missingSelectedCredentialRequirement = missingCredential(
    requiredCredentialForTranscriptionModel(transcriptionModel),
  );
  const missingSummarizationCredentialRequirement = missingCredential(
    requiredCredentialForLanguageModel(summarizationModel),
  );
  const missingPostProcessingCredentialRequirement = missingCredential(
    requiredCredentialForLanguageModel(postProcessingModel),
  );
  const missingPostProcessingFallbackCredentialRequirement = missingCredential(
    requiredCredentialForLanguageModel(postProcessingFallbackModel),
  );
  const selectedCustomSummarizationModel = selectedCustomOpenRouterModelCode(
    summarizationModel,
    summarizationModelOptions,
  );
  const selectedCustomPostProcessingModel = selectedCustomOpenRouterModelCode(
    postProcessingModel,
    postProcessingModelOptions,
  );
  const selectedCustomMeetingAnalysisModel = selectedCustomOpenRouterModelCode(
    meetingAnalysisModel,
    summarizationModelOptions,
  );
  const customLanguageModelOption = useCallback(
    (value: string): SummarizationModelOption => ({
      value,
      label: t("Custom OpenRouter model"),
      detail: t("Nitro route · {{model}}", { model: value }),
      group: "openrouter",
      icon: "openrouter",
    }),
    [t],
  );
  const selectedPostProcessingModelOption =
    postProcessingModelOptions.find((option) => option.value === postProcessingModel) ??
    (selectedCustomPostProcessingModel ? customLanguageModelOption(selectedCustomPostProcessingModel) : null);
  const selectedPostProcessingFallbackModelOption =
    postProcessingFallbackModelOptions.find((option) => option.value === postProcessingFallbackModel) ?? null;
  const meetingAnalysisModelOptions = selectedCustomMeetingAnalysisModel
    ? [...summarizationModelOptions, customLanguageModelOption(selectedCustomMeetingAnalysisModel)]
    : summarizationModelOptions;
  const selectedMeetingFinalOption =
    MEETING_FINAL_STT_OPTIONS.find((option) => option.value === meetingFinalProvider) ?? MEETING_FINAL_STT_OPTIONS[0];
  const selectedMeetingProfile =
    meetingProfilesQuery.data?.profiles.find((profile) => profile.finalProvider === meetingFinalProvider) ??
    meetingProfilesQuery.data?.profiles[0];
  const meetingCostEstimate = selectedMeetingProfile?.costEstimate;
  const finalOnlyHourlyCost = meetingCostEstimate?.finalPerMeetingHour;
  const liveAndFinalHourlyCost =
    finalOnlyHourlyCost == null ? null : finalOnlyHourlyCost + (meetingCostEstimate?.livePreviewPerMeetingHour ?? 0.24);
  const missingActiveCredentialRequirements = uniqueCredentialRequirements([
    missingSelectedCredentialRequirement,
    missingSummarizationCredentialRequirement,
    postProcessingEngine === "cloud" ? missingPostProcessingCredentialRequirement : null,
    postProcessingEngine === "cloud" ? missingPostProcessingFallbackCredentialRequirement : null,
  ]);

  const hasAnyManagedCloudSttCredential = API_CREDENTIAL_SPECS.some(
    (spec) =>
      spec.isCloudStt && credentialStatus[spec.credentialId] === "saved" && hasValue(apiKeyValues[spec.credentialId]),
  );

  function markCredentialChanged(provider: string) {
    savingCredentials.current.delete(provider);
    setCredentialStatus((previous) =>
      previous[provider] === "draft" ? previous : { ...previous, [provider]: "draft" },
    );
  }

  const setApiKeyValue = (provider: string, value: string) => {
    markCredentialChanged(provider);
    setApiKeyValues((prev) => ({ ...prev, [provider]: value }));
  };

  function beginCredentialSave(provider: string) {
    const pending = savingCredentials.current;
    if (pending.has(provider)) return;
    // Changes to the key, model or region invalidate the acknowledgement of an older save.
    const token = Symbol();
    pending.set(provider, token);
    setCredentialStatus((previous) => ({ ...previous, [provider]: "saving" }));
    return (success: boolean) => {
      if (pending.get(provider) !== token) return false;
      pending.delete(provider);
      setCredentialStatus((previous) => ({ ...previous, [provider]: success ? "saved" : "draft" }));
      return true;
    };
  }

  const setShowApiKey = (credentialId: string, show: boolean) => {
    setShowApiKeys((prev) => ({ ...prev, [credentialId]: show }));
  };

  // Only the visible panel can read its catalog, including after an async
  // action finishes. Focus and socket notifications share the same request.
  const loadModels = useCallback(
    async (section: ModelSection, reason: "read" | "changed" = "read") => {
      if (visibleModelSection.current !== section) return;
      if (modelRead.current) {
        if (reason === "read") return;
        // An earlier snapshot cannot confirm an action that just completed.
        modelRead.current.controller.abort();
      }
      const request: CatalogRead = { controller: new AbortController(), onnx: new Map() };
      modelRead.current = request;
      const init = { credentials: "include" as const, signal: request.controller.signal };
      if (section === "cleanup") setLocalPolishingLoading(true);
      try {
        if (section === "cleanup") {
          const catalog = normalizeLocalPolishingModelsResponse(
            await fetchJsonWithTimeout(apiUrl("/api/local-polishing/models"), init, 30_000),
          );
          if (init.signal.aborted) return;
          // A newer WebSocket snapshot wins over a delayed GET.
          setLocalPolishingCatalog(
            request.polishing ? mergeLocalPolishingProgress(catalog, request.polishing) : catalog,
          );
          setLocalPolishingError("");
          return;
        }
        const data = await fetchJsonWithTimeout<OnnxModelsResponse>(apiUrl("/api/onnx/models"), init, 30_000);
        if (init.signal.aborted) return;
        if (!Array.isArray(data?.models)) throw new Error("Invalid model list");
        const available = data.available !== false;
        const quantization = data.quantization || "int8";
        const models = data.models.map((model) => {
          const event = request.onnx.get(`${model.id}:${quantization}`);
          return event ? withOnnxProgress(model, event) : model;
        });
        setOnnxAvailable(available);
        setOnnxMessage(available ? "" : t("ONNX is unavailable. Check your Scriber installation, then try again."));
        setOnnxModels(models);

        const current = data.currentModel || "";
        const selected = models.find((m) => m.id === current) ? current : models[0]?.id || "";
        setOnnxModel(selected);
        setOnnxQuantization(quantization);
      } catch (error) {
        if (init.signal.aborted) return;
        const message =
          error instanceof ApiRequestError && error.httpStatus
            ? t("Scriber could not load model status (HTTP {{status}}). Wait a moment and try again.", {
                status: error.httpStatus,
              })
            : t("Scriber could not load model status. Check that the local service is running and try again.");
        if (section === "cleanup") setLocalPolishingError(message);
        else {
          setOnnxAvailable(false);
          setOnnxMessage(message);
        }
      } finally {
        if (modelRead.current === request) {
          modelRead.current = null;
          if (section === "cleanup") setLocalPolishingLoading(false);
        }
      }
    },
    [t],
  );

  useEffect(() => {
    let cancelled = false;

    const cleanupAtStart = writer.snapshot();
    const speechAtStart = writer.speechSnapshot();
    const resources = loadSettingsBootstrapResources();
    void resources.autostart.then((autostart) => {
      if (cancelled) return;
      setAutostartEnabled(autostart.enabled || false);
      setAutostartAvailable(autostart.available || false);
    });
    void resources.microphones
      .then(async (microphones) => {
        if (cancelled || currentDevices.current) return;
        let microphonePayload = microphones;
        if (!Array.isArray(microphonePayload.devices)) {
          const response = await fetchWithTimeout(apiUrl("/api/microphones"), { credentials: "include" }, 10_000);
          if (response.ok) microphonePayload = (await response.json()) as MicrophonesResponse;
        }
        if (!cancelled && !currentDevices.current) {
          const devices = microphonePayload.devices || [];
          currentDevices.current = devices;
          resolvedMicrophonesRef.current = {
            resolvedMicDevice: microphonePayload.resolvedMicDevice,
            resolvedFavoriteMic: microphonePayload.resolvedFavoriteMic,
          };
          publishMicrophoneState({
            devices,
            resolvedMicDevice: microphonePayload.resolvedMicDevice,
            resolvedFavoriteMic: microphonePayload.resolvedFavoriteMic,
            favoriteMicAvailable: microphonePayload.favoriteMicAvailable,
          });
          setInputDevices(devices);
          if (!micUserEditedRef.current) {
            if (typeof microphonePayload.resolvedMicDevice === "string" && microphonePayload.resolvedMicDevice) {
              setSelectedDeviceIdRaw(availableMicrophone(devices, microphonePayload.resolvedMicDevice));
            } else {
              setSelectedDeviceIdRaw((current) => availableMicrophone(devices, current));
            }
          }
          if (
            !favoriteUserEditedRef.current &&
            typeof microphonePayload.resolvedFavoriteMic === "string" &&
            microphonePayload.resolvedFavoriteMic
          ) {
            setFavoriteMicRaw(microphonePayload.resolvedFavoriteMic);
          }
        }
      })
      .catch(async (error: unknown) => {
        // A primary settings failure already has its own error presentation.
        // Device discovery must not add a duplicate or misleading settings toast.
        const settings = await resources.settings.catch(() => null);
        if (cancelled || !settings || currentDevices.current) return;
        setInputDevices([]);
        toast({
          title: translateNow("Failed to load microphones"),
          description: localizedSettingsErrorNow(error, "The requested settings action failed."),
          duration: 4000,
        });
      });

    const load = async () => {
      try {
        setSettingsError("");
        const settings = await resources.settings;
        if (cancelled) return;

        writer.bootstrap(cleanupAtStart, settings, speechAtStart);
        const keys = settings.apiKeys || {};
        setHotkey(settings.hotkey || settings.hotkeyRaw || "Ctrl + Shift + D");
        setPostProcessingHotkey(
          settings.postProcessingHotkey || settings.postProcessingHotkeyRaw || "Ctrl + Shift + F",
        );
        setMeetingHotkey(settings.meetingHotkey || settings.meetingHotkeyRaw || "Ctrl + Shift + M");
        setRemoteDesktopHotkeys(settings.remoteDesktopHotkeys === true);
        setSonioxRealtimeModel(settings.sonioxRealtimeModel || "stt-rt-v6");
        setTranscriptionProviderModels(settings.transcriptionProviderModels || {});
        setOnnxModel(settings.onnxModel || settings.transcriptionProviderModels?.onnx_local || "");
        setSonioxRegion(settings.sonioxRegion === "eu" ? "eu" : "us");
        setMeetingTranscriptionMode(settings.meetingTranscriptionMode === "final_only" ? "final_only" : "live_final");
        setMeetingFinalProvider(settings.meetingFinalProvider || "soniox_async");
        setMeetingAnalysisModel(
          settings.meetingAnalysisModel || settings.summarizationModel || DEFAULT_SUMMARIZATION_MODEL,
        );
        setMeetingSmartTurnEnabled(settings.meetingSmartTurnEnabled !== false);
        setMeetingAutoAnalyze(settings.meetingAutoAnalyze !== false);
        setMeetingAecEnabled(settings.meetingAecEnabled !== false);
        setMeetingAudioRetentionDays(settings.meetingAudioRetentionDays ?? 0);
        setSpeakerDiarizationFallbackEnabled(settings.speakerDiarizationFallbackEnabled !== false);
        setRecordingMode(settings.mode === "push_to_talk" ? "press_hold" : "start_stop");
        if (!micUserEditedRef.current) {
          const resolvedMic = resolvedMicrophonesRef.current?.resolvedMicDevice;
          if (resolvedMic) {
            setSelectedDeviceIdRaw(availableMicrophone(currentDevices.current, resolvedMic));
          } else {
            setSelectedDeviceIdRaw((current) =>
              current === "default"
                ? availableMicrophone(currentDevices.current, settings.micDevice || "default")
                : current,
            );
          }
        }
        setLanguage(settings.language || "auto");
        savedCustomVocabularyRef.current = settings.customVocab || "";
        customVocabularyStore.set(savedCustomVocabularyRef.current);
        summarizationPromptStore.set(settings.summarizationPrompt || "");
        const loadedSummarizationModel = settings.summarizationModel || DEFAULT_SUMMARIZATION_MODEL;
        const loadedPostProcessingModel = settings.postProcessingModel || DEFAULT_POST_PROCESSING_MODEL;
        setSummarizationModel(loadedSummarizationModel);
        customSummarizationModelStore.set(
          selectedCustomOpenRouterModelCode(loadedSummarizationModel, summarizationModelOptionsAtBootstrapRef.current),
        );
        setCustomSummarizationModelInvalid(false);
        setPostProcessingModel(loadedPostProcessingModel);
        customPostProcessingModelStore.set(
          selectedCustomOpenRouterModelCode(
            loadedPostProcessingModel,
            postProcessingModelOptionsAtBootstrapRef.current,
          ),
        );
        setCustomPostProcessingModelInvalid(false);
        setPostProcessingFallbackModel(settings.postProcessingFallbackModel || DEFAULT_POST_PROCESSING_FALLBACK_MODEL);
        setAutoSummarize(settings.autoSummarize === true);
        setYoutubePreferCaptions(settings.youtubePreferCaptions !== false);
        setVoiceprintLibraryOptIn(settings.voiceprintLibraryOptIn === true);
        postProcessingPromptStore.set(settings.postProcessingPrompt || defaultPostProcessingPrompt(getCurrentLocale()));
        setVisualizerBarCount(normalizeVisualizerBarCount(settings.visualizerBarCount));
        setOverlayVisualizerStyle(normalizeOverlayVisualizerStyle(settings.overlayVisualizerStyle));
        setDiagnosticLoggingEnabled(settings.diagnosticLoggingEnabled !== false);
        setMicAlwaysOn(settings.micAlwaysOn === true);
        setMicAutoStopEnabled(settings.micAutoStopEnabled === true);
        setMicAutoStopSilenceSeconds(settings.micAutoStopSilenceSeconds ?? 5);
        setSegmentSpeechWithVad(settings.segmentSpeechWithVad === true);
        if (!favoriteUserEditedRef.current) {
          const resolvedFavorite = resolvedMicrophonesRef.current?.resolvedFavoriteMic;
          setFavoriteMicRaw((current) => resolvedFavorite || current || settings.favoriteMic || "");
        }

        const loadedApiKeys: Record<string, string> = {};
        const loadedStatus: Record<string, CredentialStatus> = {};
        for (const spec of API_CREDENTIAL_SPECS) {
          const val = String(keys[spec.apiKeyField] || "");
          loadedApiKeys[spec.credentialId] = val;
          const extraOk =
            !spec.extraApiKeyField || hasValue(String(keys[spec.extraApiKeyField] || spec.extraDefault || ""));
          if (hasValue(val) && extraOk) loadedStatus[spec.credentialId] = "saved";
        }
        setApiKeyValues(loadedApiKeys);
        setAzureMaiRegion(keys.azureMaiRegion || "northeurope");
        setAzureMaiModel(keys.azureMaiModel || DEFAULT_AZURE_MAI_MODEL);
        setCredentialStatus(loadedStatus);
        // Device discovery and native autostart must not delay usable settings.
        setSettingsLoaded(true);
      } catch (e: any) {
        if (cancelled) return;
        setSettingsLoaded(true); // Still mark as loaded even on error
        setSettingsError(localizedSettingsErrorNow(e, "The requested settings action failed."));
        toast({
          title: translateNow("Failed to load settings"),
          description: localizedSettingsErrorNow(e, "The requested settings action failed."),
          duration: 4000,
        });
      }
    };

    load();
    return () => {
      cancelled = true;
    };
  }, [
    writer,
    customPostProcessingModelStore,
    customSummarizationModelStore,
    customVocabularyStore,
    postProcessingPromptStore,
    summarizationPromptStore,
  ]);

  useLayoutEffect(() => {
    visibleModelSection.current = modelSection;
    return () => {
      visibleModelSection.current = null;
      modelRead.current?.controller.abort();
      modelRead.current = null;
    };
  }, [modelSection]);

  const updateSettings = useCallback(
    async (patch: SettingsUpdatePayload): Promise<SettingsResponse> => {
      const updatedSettings = await writer.update(patch);
      if (updatedSettings.transcriptionProviderModels) {
        setTranscriptionProviderModels(updatedSettings.transcriptionProviderModels);
      }
      return updatedSettings;
    },
    [writer],
  );

  useEffect(() => {
    if (!settingsLoaded) {
      return;
    }
    const localizeDefaultPrompt = () => {
      const postProcessingPrompt = postProcessingPromptStore.get();
      if (!isDefaultPostProcessingPrompt(postProcessingPrompt)) {
        return;
      }
      const localizedDefault = defaultPostProcessingPrompt(locale);
      if (postProcessingPrompt === localizedDefault) {
        return;
      }
      postProcessingPromptStore.set(localizedDefault);
      void updateSettings({ postProcessingPrompt: localizedDefault }).catch((error) => {
        console.debug("Localized post-processing default could not be saved.", error);
      });
    };
    // Re-check on every prompt change, as the former state-driven effect did.
    localizeDefaultPrompt();
    return postProcessingPromptStore.subscribe(localizeDefaultPrompt);
  }, [locale, postProcessingPromptStore, settingsLoaded, updateSettings]);

  const saveCustomVocabulary = useCallback(
    (nextValue: string): Promise<void> => {
      pendingCustomVocabularyRef.current = nextValue;
      if (customVocabularySaveInFlightRef.current) {
        return customVocabularySaveInFlightRef.current;
      }

      const request = (async () => {
        while (pendingCustomVocabularyRef.current !== null) {
          const valueToSave = pendingCustomVocabularyRef.current;
          pendingCustomVocabularyRef.current = null;
          if (valueToSave === savedCustomVocabularyRef.current) {
            continue;
          }
          try {
            await updateSettings({ customVocab: valueToSave });
            savedCustomVocabularyRef.current = valueToSave;
          } catch (e: any) {
            toast({
              title: translateNow("Save failed"),
              description: localizedSettingsErrorNow(e, "The requested settings action failed."),
              duration: 4000,
            });
          }
        }
      })();
      customVocabularySaveInFlightRef.current = request;
      void request.finally(() => {
        if (customVocabularySaveInFlightRef.current === request) {
          customVocabularySaveInFlightRef.current = null;
        }
      });
      return request;
    },
    [updateSettings],
  );

  useEffect(() => {
    if (!settingsLoaded) {
      return;
    }
    let timer: number | null = null;
    const scheduleSave = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
      const customVocabulary = customVocabularyStore.get();
      if (customVocabulary === savedCustomVocabularyRef.current) {
        return;
      }
      timer = window.setTimeout(() => {
        timer = null;
        void saveCustomVocabulary(customVocabulary);
      }, 650);
    };

    // Each change restarts the debounce without rendering the page.
    scheduleSave();
    const unsubscribe = customVocabularyStore.subscribe(scheduleSave);
    return () => {
      unsubscribe();
      if (timer !== null) {
        window.clearTimeout(timer);
      }
    };
  }, [customVocabularyStore, saveCustomVocabulary, settingsLoaded]);

  useEffect(() => {
    const onFocus = async () => {
      if (activeSettingsSection === "cleanup") void loadModels("cleanup");
      if (activeSettingsSection !== "transcription") return;
      if (deviceRefresh.current) return;
      const request = new AbortController();
      deviceRefresh.current = request;
      try {
        const res = await fetchWithTimeout(
          apiUrl("/api/microphones"),
          { credentials: "include", signal: request.signal },
          10_000,
        );
        if (!res.ok) return;
        const data = (await res.json()) as MicrophonesResponse;
        if (request.signal.aborted || !Array.isArray(data.devices)) return;
        currentDevices.current = data.devices;
        publishMicrophoneState({
          devices: data.devices,
          resolvedMicDevice: data.resolvedMicDevice,
          resolvedFavoriteMic: data.resolvedFavoriteMic,
          favoriteMicAvailable: data.favoriteMicAvailable,
        });
        setInputDevices(data.devices);
        setSelectedDeviceIdRaw((previous) => availableMicrophone(data.devices, previous));
      } catch {
        // Best effort refresh on window focus.
      } finally {
        if (deviceRefresh.current === request) deviceRefresh.current = null;
      }
    };
    window.addEventListener("focus", onFocus);
    return () => {
      window.removeEventListener("focus", onFocus);
      deviceRefresh.current?.abort();
      deviceRefresh.current = null;
    };
  }, [activeSettingsSection, loadModels]);

  const handleWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (!msg) return;
      if (msg.type === "microphones_updated") {
        deviceRefresh.current?.abort();
        deviceRefresh.current = null;
        const devices = msg.devices || [];
        currentDevices.current = devices;
        setInputDevices(devices);
        if (msg.favoriteMicRestored && typeof msg.restoredDeviceId === "string" && msg.restoredDeviceId) {
          setSelectedDeviceIdRaw(msg.restoredDeviceId);
          setFavoriteMicRaw(msg.restoredDeviceId);
          const restoredLabel =
            msg.restoredDeviceLabel || devices.find((device) => device.deviceId === msg.restoredDeviceId)?.label;
          toast({
            title: t("Favorite mic restored"),
            description: restoredLabel
              ? t("Favorite microphone '{{name}}' is available again.", { name: restoredLabel })
              : undefined,
            duration: 2500,
          });
        } else if (availableMicrophone(devices, selectedDeviceId) !== selectedDeviceId) {
          setSelectedDeviceIdRaw("default");
          toast({
            title: t("Microphone disconnected"),
            description: t(
              "The selected microphone is no longer available. Scriber switched back to the Windows default.",
            ),
            duration: 3000,
          });
        }
        return;
      }
      // Local actions refresh the profile when their HTTP request settles.
      // A download can also finish after Settings has been reopened.
      if (
        (msg.type === "onnx_models_updated" ||
          (msg.type === "onnx_download_progress" && (msg.status === "ready" || msg.status === "error"))) &&
        msg.modelId === onnxModel &&
        !onnxModelActionInFlightRef.current.has(msg.modelId)
      ) {
        void queryClient.invalidateQueries({ queryKey: ["/api/meeting-profiles"] });
      }
      if (msg.type === "onnx_download_progress") {
        if (visibleModelSection.current !== "providers") return;
        modelRead.current?.onnx.set(`${msg.modelId}:${msg.quantization || onnxQuantization}`, msg);
        if (msg.quantization && msg.quantization !== onnxQuantization) {
          return;
        }
        setOnnxModels((prev) => prev.map((m) => (m.id === msg.modelId ? withOnnxProgress(m, msg) : m)));
      }
      if (msg.type === "onnx_models_updated" && !onnxModelActionInFlightRef.current.has(msg.modelId)) {
        void loadModels("providers");
      }
      if (msg.type === "local_polishing_model_progress" && visibleModelSection.current === "cleanup") {
        if (modelRead.current) modelRead.current.polishing = msg;
        setLocalPolishingCatalog((current) => mergeLocalPolishingProgress(current, msg));
      }
      if (
        msg.type === "meeting_state" &&
        ["ready", "capture_failed", "finalization_failed", "analysis_failed", "discarded"].includes(msg.meeting.state)
      ) {
        void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      }
    },
    [loadModels, onnxModel, onnxQuantization, queryClient, selectedDeviceId, t],
  );

  const { isConnected } = useSharedWebSocket(handleWsMessage);
  const previousModels = useRef({ modelSection, isConnected });
  useEffect(() => {
    const previous = previousModels.current;
    previousModels.current = { modelSection, isConnected };
    if (!modelSection) return;
    // Let an independent HTTP read finish while the socket is down. On
    // reconnect it can no longer account for events missed in the meantime.
    if (!isConnected && previous.isConnected && previous.modelSection === modelSection) {
      if (modelRead.current) modelRead.current.interrupted = true;
      return;
    }
    void loadModels(modelSection, isConnected && modelRead.current?.interrupted ? "changed" : "read");
  }, [modelSection, isConnected, loadModels]);

  const selectedOnnxModel = onnxModels.find((m) => m.id === onnxModel) || onnxModels[0];
  const onnxLabel = selectedOnnxModel?.name || onnxModel;
  const providerModelOptions = useMemo(
    () => createProviderModelOptions(localeTag, t, { ...transcriptionProviderModels, onnx_local: onnxLabel }),
    [localeTag, t, transcriptionProviderModels, onnxLabel],
  );
  const savedSpeakerCount = speakerProfilesQuery.data?.items.length ?? 0;
  const selectedTranscriptionModelOption = TRANSCRIPTION_MODEL_OPTIONS.find(
    (option) => option.value === transcriptionModel,
  );
  const selectedProviderModelOption = providerModelOptions.find((option) => option.value === transcriptionModel);
  const sileroDisabledForSelectedProvider = selectedProviderModelOption?.group === "cloud_streaming";
  const supportedQuantizations = selectedOnnxModel?.supportedQuantizations || ["int8", "fp32"];
  const quantizationSupported = supportedQuantizations.includes(onnxQuantization);
  const onnxReady =
    onnxAvailable === true &&
    !onnxSelectionPending &&
    quantizationSupported &&
    selectedOnnxModel?.downloaded === true &&
    (!selectedOnnxModel.status || selectedOnnxModel.status === "ready");
  const formatSize = (sizeMb?: number) => {
    if (!sizeMb) return "";
    if (sizeMb >= 1024)
      return t("{{size}} GB", {
        size: formatNumber(sizeMb / 1024, { minimumFractionDigits: 1, maximumFractionDigits: 1 }),
      });
    return t("{{size}} MB", { size: formatNumber(sizeMb) });
  };
  const formatOnnxRuntime = (runtime?: string) => {
    if (!runtime || runtime === "onnx_asr" || runtime === "onnxruntime") return t("ONNX Runtime");
    return runtime.replace(/_/g, " ");
  };
  const selectedOnnxSize = selectedOnnxModel?.sizeMbByQuantization?.[onnxQuantization] ?? selectedOnnxModel?.sizeMb;
  const selectedOnnxRepo =
    selectedOnnxModel?.hfRepoByQuantization?.[onnxQuantization] || selectedOnnxModel?.hfRepo || "";
  const getStatusLabel = (status?: string) => {
    if (status === "ready") return t("Downloaded");
    if (status === "downloading") return t("Downloading");
    if (status === "error") return t("Error");
    return t("Not downloaded");
  };
  const getStatusVariant = (status?: string): "default" | "secondary" | "destructive" | "outline" => {
    if (status === "ready") return "default";
    if (status === "downloading") return "secondary";
    if (status === "error") return "destructive";
    return "outline";
  };
  const desktopUpdateBadgeVariant: "default" | "secondary" | "destructive" | "outline" = (() => {
    if (desktopUpdate.phase === "error") return "destructive";
    if (desktopUpdate.dismissed) return "outline";
    if (desktopUpdate.deferred) return "secondary";
    if (desktopUpdate.available) return "default";
    if (desktopUpdate.enabled) return "secondary";
    return "outline";
  })();
  const desktopUpdateBadgeLabel = (() => {
    if (desktopUpdate.phase === "error") return t("Check failed");
    if (desktopUpdate.phase === "installing") return t("Installing update");
    if (desktopUpdate.available && desktopUpdate.dismissed) return t("Skipped");
    if (desktopUpdate.available && desktopUpdate.deferred) return t("Later");
    if (desktopUpdate.available) return t("Available");
    if (desktopUpdate.phase === "idle") return t("Not checked");
    if (desktopUpdate.enabled) return t("Current");
    return t("Not configured");
  })();
  const formatTimestamp = (value: string | undefined) =>
    formatSettingsTimestamp(value, formatRelativeDate, formatFullDateTime, t);
  const desktopUpdateLastChecked = formatTimestamp(desktopUpdate.lastCheckedAt);
  const desktopUpdateNextCheck: SettingsTimestamp = !desktopUpdate.autoCheckEnabled
    ? { label: t("Automatic checks disabled") }
    : desktopUpdate.phase === "error"
      ? { label: t("When Scriber reconnects or starts") }
      : desktopUpdate.lastCheckedAt && desktopUpdate.nextCheckAt
        ? formatTimestamp(desktopUpdate.nextCheckAt)
        : { label: t("When Scriber starts") };
  // Install is offered only for an actionable update or one already underway;
  // otherwise "Check for updates" is the single action, with no disabled CTA.
  const showDesktopUpdateInstall =
    desktopUpdate.available || desktopUpdate.phase === "installing" || isInstallingDesktopUpdate;
  const desktopUpdateAvailableVersionLabel = (() => {
    if (desktopUpdate.version) return desktopUpdate.version;
    if (desktopUpdate.phase === "idle") return t("Not checked");
    if (desktopUpdate.phase === "error") return t("Check failed");
    if (!desktopUpdate.enabled) return t("Not configured");
    return t("No newer version");
  })();

  const providerGroups = useMemo(() => {
    const groups = [
      { key: "cloud_streaming", label: t("Cloud streaming"), description: t("True realtime STT streams.") },
      {
        key: "cloud_async",
        label: t("Cloud async / segmented / batch"),
        description: t("Uploads completed speech segments or finalizes captured audio after recording stops."),
      },
      { key: "local", label: t("Local"), description: t("Runs on this device.") },
    ];
    return groups.map((group) => {
      const items = providerModelOptions.filter((option) => option.group === group.key);
      return { ...group, items: group.key === "local" ? items : sortProviderOptionsByErrorRate(items, localeTag) };
    });
  }, [providerModelOptions, localeTag, t]);

  const readyProviders = useMemo(
    () =>
      new Set(
        providerModelOptions.filter((option) =>
          option.value === "onnx_local"
            ? onnxReady
            : isCredentialReady(requiredCredentialForTranscriptionModel(option.value)),
        ),
      ),
    [providerModelOptions, isCredentialReady, onnxReady],
  );
  const displayedProviderGroups = useMemo(
    () =>
      providerGroups
        .map((group) =>
          showReadyProvidersOnly
            ? { ...group, items: group.items.filter((option) => readyProviders.has(option)) }
            : group,
        )
        .filter((group) => group.items.length > 0),
    [providerGroups, readyProviders, showReadyProvidersOnly],
  );

  const summaryModelGroups = useMemo(() => {
    const labels = {
      gemini: "Gemini",
      cerebras: "Cerebras",
      celeris: "Celeris",
      meta: "Meta",
      openrouter: "OpenRouter",
      openai: "OpenAI",
    } satisfies Record<SummarizationModelOption["group"], string>;
    return Object.entries(labels).map(([key, label]) => {
      const items = summarizationModelOptions.filter((option) => option.group === key);
      if (key === "openrouter" && selectedCustomSummarizationModel) {
        items.push(customLanguageModelOption(selectedCustomSummarizationModel));
      }
      return { key, label, items };
    });
  }, [summarizationModelOptions, selectedCustomSummarizationModel, customLanguageModelOption]);
  const compactTranscriptionModelLabel =
    speechPhase === "unconfirmed"
      ? t("Provider unconfirmed")
      : speechPhase === "checking"
        ? t("Checking…")
        : transcriptionModel === "onnx_local"
          ? t("Local ONNX")
          : selectedTranscriptionModelOption
            ? t(selectedTranscriptionModelOption.label.replace(" - No API Key", ""))
            : transcriptionModel || t("Select provider");

  return {
    t,
    locale,
    localeTag,
    formatDate,
    formatNumber,
    queryClient,
    providerModelOptions,
    postProcessingModelOptions,
    postProcessingFallbackModelOptions,
    estimateExchangeRateLabel,
    apiKeyValues,
    setApiKeyValue,
    showApiKeys,
    setShowApiKey,
    sonioxRegion,
    setSonioxRegion,
    azureMaiRegion,
    setAzureMaiRegion,
    azureMaiModel,
    setAzureMaiModel,
    customVocabularyStore,
    summarizationPromptStore,
    postProcessingPromptStore,
    activeSettingsSection,
    credentialDialogProvider,
    requestSettingsSection,
    hotkey,
    setHotkey,
    postProcessingHotkey,
    setPostProcessingHotkey,
    meetingHotkey,
    setMeetingHotkey,
    remoteDesktopHotkeys,
    setRemoteDesktopHotkeys,
    remoteDesktopHotkeysSaving,
    setRemoteDesktopHotkeysSaving,
    sonioxRealtimeModel,
    meetingTranscriptionMode,
    setMeetingTranscriptionMode,
    meetingFinalProvider,
    setMeetingFinalProvider,
    meetingAnalysisModel,
    setMeetingAnalysisModel,
    meetingSmartTurnEnabled,
    setMeetingSmartTurnEnabled,
    meetingAutoAnalyze,
    setMeetingAutoAnalyze,
    meetingAecEnabled,
    setMeetingAecEnabled,
    meetingAudioRetentionDays,
    setMeetingAudioRetentionDays,
    speakerDiarizationFallbackEnabled,
    setSpeakerDiarizationFallbackEnabled,
    diarizationComponent,
    setDiarizationComponent,
    diarizationComponentPending,
    setDiarizationComponentPending,
    recordingMode,
    setRecordingMode,
    isRecordingHotkey,
    setIsRecordingHotkey,
    isRecordingPostProcessingHotkey,
    setIsRecordingPostProcessingHotkey,
    isRecordingMeetingHotkey,
    setIsRecordingMeetingHotkey,
    hotkeyCaptureRef,
    postProcessingHotkeyCaptureRef,
    meetingHotkeyCaptureRef,
    credentialStatus,
    beginCredentialSave,
    showReadyProvidersOnly,
    setShowReadyProvidersOnly,
    inputDevices,
    selectedDeviceId,
    setSelectedDeviceId,
    transcriptionModel,
    speechPhase,
    summarizationModel,
    setSummarizationModel,
    customSummarizationModelStore,
    customSummarizationModelInvalid,
    setCustomSummarizationModelInvalid,
    postProcessingModel,
    setPostProcessingModel,
    customPostProcessingModelStore,
    customPostProcessingModelInvalid,
    setCustomPostProcessingModelInvalid,
    postProcessingFallbackModel,
    setPostProcessingFallbackModel,
    autoSummarize,
    setAutoSummarize,
    youtubePreferCaptions,
    setYoutubePreferCaptions,
    voiceprintLibraryOptIn,
    setVoiceprintLibraryOptIn,
    postProcessingEnabled,
    cleanupPhase: cleanup.phase,
    postProcessingEngine,
    localPolishingVariant,
    language,
    setLanguage,
    visualizerBarCount,
    setVisualizerBarCount,
    overlayVisualizerStyle,
    setOverlayVisualizerStyle,
    autostartEnabled,
    setAutostartEnabled,
    autostartAvailable,
    setAutostartAvailable,
    diagnosticLoggingEnabled,
    setDiagnosticLoggingEnabled,
    diagnosticLoggingSaving,
    setDiagnosticLoggingSaving,
    diagnosticLoggingSavingRef,
    settingsLoaded,
    settingsError,
    desktopUpdate,
    setDesktopUpdate,
    desktopUpdateProgress,
    setDesktopUpdateProgress,
    isCheckingDesktopUpdate,
    setIsCheckingDesktopUpdate,
    isInstallingDesktopUpdate,
    setIsInstallingDesktopUpdate,
    micAlwaysOn,
    setMicAlwaysOn,
    micAutoStopEnabled,
    setMicAutoStopEnabled,
    micAutoStopSilenceSeconds,
    setMicAutoStopSilenceSeconds,
    micAutoStopSaving,
    setMicAutoStopSaving,
    segmentSpeechWithVad,
    setSegmentSpeechWithVad,
    segmentSpeechWithVadSaving,
    setSegmentSpeechWithVadSaving,
    favoriteMic,
    setFavoriteMic,
    voiceLibraryDeleteOpen,
    setVoiceLibraryDeleteOpen,
    voiceLibraryDeletePending,
    setVoiceLibraryDeletePending,
    playingSpeakerProfileId,
    setPlayingSpeakerProfileId,
    speakerPreviewAudioRef,
    onnxAvailable,
    onnxMessage,
    onnxModels,
    setOnnxModels,
    onnxModel,
    setOnnxModel,
    onnxQuantization,
    setOnnxQuantization,
    onnxSelectionPending,
    setOnnxSelectionPending,
    onnxReady,
    onnxModelActionInFlightRef,
    localPolishingCatalog,
    setLocalPolishingCatalog,
    localPolishingLoading,
    localPolishingError,
    localPolishingActionInFlightRef,
    ...queries,
    openCredentialDialog,
    credentialDialogProps,
    isCredentialReady,
    missingCredentialReason,
    missingPostProcessingCredentialRequirement,
    missingPostProcessingFallbackCredentialRequirement,
    selectedCustomSummarizationModel,
    selectedCustomPostProcessingModel,
    selectedPostProcessingModelOption,
    selectedPostProcessingFallbackModelOption,
    meetingAnalysisModelOptions,
    selectedMeetingFinalOption,
    meetingCostEstimate,
    finalOnlyHourlyCost,
    liveAndFinalHourlyCost,
    missingActiveCredentialRequirements,
    hasAnyManagedCloudSttCredential,
    markCredentialChanged,
    loadModels,
    updateSettings,
    saveCustomVocabulary,
    selectedOnnxModel,
    savedSpeakerCount,
    selectedProviderModelOption,
    sileroDisabledForSelectedProvider,
    supportedQuantizations,
    quantizationSupported,
    formatSize,
    formatOnnxRuntime,
    selectedOnnxSize,
    selectedOnnxRepo,
    getStatusLabel,
    getStatusVariant,
    desktopUpdateBadgeVariant,
    desktopUpdateBadgeLabel,
    formatTimestamp,
    desktopUpdateLastChecked,
    desktopUpdateNextCheck,
    showDesktopUpdateInstall,
    desktopUpdateAvailableVersionLabel,
    readyProviderCount: readyProviders.size,
    displayedProviderGroups,
    summaryModelGroups,
    compactTranscriptionModelLabel,
  };
}
