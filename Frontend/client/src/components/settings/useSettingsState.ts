import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useToast } from "@/hooks/use-toast";
import { apiUrl, isTauriRuntime } from "@/lib/backend";
import { invalidateSettingsBootstrap, loadSettingsBootstrapResources } from "@/lib/settings-bootstrap";
import { useTextDraftStore } from "@/lib/text-draft-store";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { responseErrorMessage } from "@/lib/request-errors";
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
  PostProcessingEngine,
  SpeakerEnrollmentResponse,
  SettingsResponse,
  SettingsUpdatePayload,
} from "@/lib/api-types";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useSettingsQueries } from "./useSettingsQueries";
import {
  checkDesktopUpdateIfDue,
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
import { mergeLocalPolishingProgress, normalizeLocalPolishingModelsResponse } from "@/lib/local-polishing";
import { getCurrentLocale, translateNow, useI18n } from "@/i18n";
import {
  SETTINGS_SECTION_KEYS,
  chooseActiveSettingsSectionAtOffset,
  defaultPostProcessingPrompt,
  fixedEstimateExchangeRateLabel,
  isDefaultPostProcessingPrompt,
  isSettingsSectionKey,
  type SettingsSectionKey,
} from "@/lib/settings-presentation";
import { SETTINGS_CREDENTIAL_REQUEST_STORAGE_KEY, SETTINGS_SECTION_REQUEST_STORAGE_KEY } from "@/lib/storage-keys";
import {
  API_CREDENTIAL_SPECS,
  API_CREDENTIAL_SPEC_BY_ID,
  DEFAULT_AZURE_MAI_MODEL,
  DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
  DEFAULT_POST_PROCESSING_MODEL,
  DEFAULT_SUMMARIZATION_MODEL,
  DEFAULT_VOICE_ENROLLMENT_DEVICE,
  LANGUAGE_OPTIONS,
  MEETING_FINAL_STT_OPTIONS,
  MISSING_CREDENTIAL_CTA,
  POST_PROCESSING_FALLBACK_MODEL_VALUES,
  SETTINGS_SECTION_IDS,
  TRANSCRIPTION_MODEL_OPTIONS,
  VOICE_ENROLLMENT_DURATION_MS,
  captureScrollSnapshot,
  createPostProcessingModelOptions,
  createProviderModelOptions,
  createSummarizationModelOptions,
  formatSettingsTimestamp,
  hasValue,
  isRemoteCredentialDialogProvider,
  localizedSettingsError,
  localizedSettingsErrorNow,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
  restoreScrollSnapshot,
  revealRequestedSettingsSection,
  selectedCustomOpenRouterModelCode,
  serviceToTranscriptionModel,
  settingsStickyOffset,
  sortProviderOptionsByErrorRate,
  uniqueCredentialRequirements,
  type CredentialRequirement,
  type ScrollSnapshot,
  type SettingsTimestamp,
  type SummarizationModelOption,
} from "./settings-catalog";

export function useSettingsState() {
  const { t, locale, localeTag, setLocale, formatDate, formatNumber, formatRelativeDate, formatFullDateTime } =
    useI18n();
  const [transcriptionProviderModels, setTranscriptionProviderModels] = useState<Record<string, string>>({});
  const providerModelOptions = useMemo(
    () => createProviderModelOptions(localeTag, t, transcriptionProviderModels),
    [localeTag, t, transcriptionProviderModels],
  );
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
  const [apiKeyValues, setApiKeyValues] = useState<Record<string, string>>({});
  const [showApiKeys, setShowApiKeys] = useState<Record<string, boolean>>({});
  const [sonioxRegion, setSonioxRegion] = useState<"us" | "eu">("us");
  const [azureMaiRegion, setAzureMaiRegion] = useState("northeurope");
  const [azureMaiModel, setAzureMaiModel] = useState(DEFAULT_AZURE_MAI_MODEL);
  // Long typed values live in draft stores: a keystroke re-renders only its
  // field, while saves and resets read or write the latest text explicitly.
  const customVocabularyStore = useTextDraftStore();
  const savedCustomVocabularyRef = useRef("");
  const pendingCustomVocabularyRef = useRef<string | null>(null);
  const customVocabularySaveInFlightRef = useRef<Promise<void> | null>(null);
  const settingsUpdateQueueRef = useRef<Promise<void>>(Promise.resolve());
  const summarizationPromptStore = useTextDraftStore();
  const postProcessingPromptStore = useTextDraftStore(() => defaultPostProcessingPrompt(locale));
  const [activeSettingsSection, setActiveSettingsSection] = useState<SettingsSectionKey>("transcription");
  const requestedSettingsSectionRef = useRef<SettingsSectionKey | null>(null);
  const requestedSettingsSectionFallbackTimerRef = useRef<number | null>(null);

  const requestSettingsSection = useCallback((section: SettingsSectionKey) => {
    requestedSettingsSectionRef.current = section;
    setActiveSettingsSection(section);
    revealRequestedSettingsSection(section);
    if (requestedSettingsSectionFallbackTimerRef.current !== null) {
      window.clearTimeout(requestedSettingsSectionFallbackTimerRef.current);
    }
    requestedSettingsSectionFallbackTimerRef.current = window.setTimeout(() => {
      if (requestedSettingsSectionRef.current === section) {
        requestedSettingsSectionRef.current = null;
        setActiveSettingsSection(section);
      }
      requestedSettingsSectionFallbackTimerRef.current = null;
    }, 1800);
  }, []);

  useEffect(
    () => () => {
      if (requestedSettingsSectionFallbackTimerRef.current !== null) {
        window.clearTimeout(requestedSettingsSectionFallbackTimerRef.current);
      }
    },
    [],
  );

  const [hotkey, setHotkey] = useState("Ctrl + Shift + D");
  const [postProcessingHotkey, setPostProcessingHotkey] = useState("Ctrl + Shift + F");
  const [meetingHotkey, setMeetingHotkey] = useState("Ctrl + Shift + M");
  const [remoteDesktopHotkeys, setRemoteDesktopHotkeys] = useState(false);
  const [remoteDesktopHotkeysSaving, setRemoteDesktopHotkeysSaving] = useState(false);
  const [sonioxRealtimeModel, setSonioxRealtimeModel] = useState("stt-rt-v6");
  const [meetingTranscriptionMode, setMeetingTranscriptionMode] = useState<MeetingTranscriptionMode>("live_final");
  const [meetingFinalProvider, setMeetingFinalProvider] = useState("soniox_async");
  const [meetingAnalysisModel, setMeetingAnalysisModel] = useState(DEFAULT_SUMMARIZATION_MODEL);
  const [meetingSmartTurnEnabled, setMeetingSmartTurnEnabled] = useState(true);
  const [meetingAutoAnalyze, setMeetingAutoAnalyze] = useState(true);
  const [meetingAecEnabled, setMeetingAecEnabled] = useState(true);
  const [meetingAudioRetentionDays, setMeetingAudioRetentionDays] = useState(0);
  const [speakerDiarizationFallbackEnabled, setSpeakerDiarizationFallbackEnabled] = useState(true);
  const [diarizationComponent, setDiarizationComponent] = useState<DiarizationComponentStatus | null>(null);
  const [diarizationComponentPending, setDiarizationComponentPending] = useState(false);
  const [recordingMode, setRecordingMode] = useState("press_hold");
  const [isRecordingHotkey, setIsRecordingHotkey] = useState(false);
  const [isRecordingPostProcessingHotkey, setIsRecordingPostProcessingHotkey] = useState(false);
  const [isRecordingMeetingHotkey, setIsRecordingMeetingHotkey] = useState(false);
  const hotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const postProcessingHotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const meetingHotkeyCaptureRef = useRef<HTMLDivElement | null>(null);
  const { toast } = useToast();
  const [savedKeys, setSavedKeys] = useState<Record<string, boolean>>({});
  const savedKeyResetTimersRef = useRef<Map<string, number>>(new Map());
  const [credentialReadyKeys, setCredentialReadyKeys] = useState<Record<string, boolean>>({});
  const [credentialDialogProvider, setCredentialDialogProvider] = useState<string | null>(null);
  const [showReadyProvidersOnly, setShowReadyProvidersOnly] = useState(false);
  const remoteCredentialDialogScrollRef = useRef<ScrollSnapshot | null>(null);

  const [inputDevices, setInputDevices] = useState<MicrophoneDevice[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = useState("default");
  const [transcriptionModel, setTranscriptionModel] = useState("soniox-realtime");
  const [summarizationModel, setSummarizationModel] = useState(DEFAULT_SUMMARIZATION_MODEL);
  const customSummarizationModelStore = useTextDraftStore();
  const [customSummarizationModelInvalid, setCustomSummarizationModelInvalid] = useState(false);
  const [postProcessingModel, setPostProcessingModel] = useState(DEFAULT_POST_PROCESSING_MODEL);
  const customPostProcessingModelStore = useTextDraftStore();
  const [customPostProcessingModelInvalid, setCustomPostProcessingModelInvalid] = useState(false);
  const [postProcessingFallbackModel, setPostProcessingFallbackModel] = useState(
    DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
  );
  const postProcessingFallbackModelSaveGenerationRef = useRef(0);
  const [autoSummarize, setAutoSummarize] = useState(false);
  const [youtubePreferCaptions, setYoutubePreferCaptions] = useState(true);
  const [voiceprintLibraryOptIn, setVoiceprintLibraryOptIn] = useState(false);
  const [mergeTargetProfileId, setMergeTargetProfileId] = useState("");
  const [mergeSourceProfileId, setMergeSourceProfileId] = useState("");
  const [editingSpeakerProfileId, setEditingSpeakerProfileId] = useState("");
  const [speakerProfileName, setSpeakerProfileName] = useState("");
  const [postProcessingEnabled, setPostProcessingEnabled] = useState(true);
  const [postProcessingEngine, setPostProcessingEngine] = useState<PostProcessingEngine>("cloud");
  const [localPolishingVariant, setLocalPolishingVariant] = useState<LocalPolishingVariant>("qad_q4_0");
  const [language, setLanguage] = useState("auto");
  const [initialVisualizerBarCount, setInitialVisualizerBarCount] = useState(DEFAULT_VISUALIZER_BAR_COUNT);
  const [overlayVisualizerStyle, setOverlayVisualizerStyle] = useState<OverlayVisualizerStyle>(
    DEFAULT_OVERLAY_VISUALIZER_STYLE,
  );
  const [overlayVisualizerStyleSaving, setOverlayVisualizerStyleSaving] = useState(false);
  const overlayVisualizerStyleSavingRef = useRef(false);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [autostartAvailable, setAutostartAvailable] = useState(false);
  const [diagnosticLoggingEnabled, setDiagnosticLoggingEnabled] = useState(true);
  const [diagnosticLoggingSaving, setDiagnosticLoggingSaving] = useState(false);
  const diagnosticLoggingSavingRef = useRef(false);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [settingsError, setSettingsError] = useState("");
  const [desktopUpdate, setDesktopUpdate] = useState<DesktopUpdateStatus>(initialDesktopUpdateStatus);
  const [desktopUpdateProgress, setDesktopUpdateProgress] = useState<DesktopUpdateProgress | null>(null);
  const [isCheckingDesktopUpdate, setIsCheckingDesktopUpdate] = useState(false);
  const [isInstallingDesktopUpdate, setIsInstallingDesktopUpdate] = useState(false);
  const [micAlwaysOn, setMicAlwaysOn] = useState(false);
  const [micAutoStopEnabled, setMicAutoStopEnabled] = useState(false);
  const [micAutoStopSilenceSeconds, setMicAutoStopSilenceSeconds] = useState(5);
  const [micAutoStopSaving, setMicAutoStopSaving] = useState(false);
  const [segmentSpeechWithVad, setSegmentSpeechWithVad] = useState(false);
  const [segmentSpeechWithVadSaving, setSegmentSpeechWithVadSaving] = useState(false);
  const [favoriteMic, setFavoriteMic] = useState("");
  const [isMicDropdownOpen, setIsMicDropdownOpen] = useState(false);
  const [isLanguageDropdownOpen, setIsLanguageDropdownOpen] = useState(false);
  const [speakerProfilePendingDelete, setSpeakerProfilePendingDelete] = useState<{ id: string; name: string } | null>(
    null,
  );
  const [voiceLibraryDeleteOpen, setVoiceLibraryDeleteOpen] = useState(false);
  const [outlookDisconnectOpen, setOutlookDisconnectOpen] = useState(false);
  const [voiceLibraryDeletePending, setVoiceLibraryDeletePending] = useState(false);
  const [voiceEnrollmentOpen, setVoiceEnrollmentOpen] = useState(false);
  const [voiceEnrollmentName, setVoiceEnrollmentName] = useState("");
  const [voiceEnrollmentDevice, setVoiceEnrollmentDevice] = useState(DEFAULT_VOICE_ENROLLMENT_DEVICE);
  const [voiceEnrollmentStartedAt, setVoiceEnrollmentStartedAt] = useState<number | null>(null);
  const [voiceEnrollmentProgress, setVoiceEnrollmentProgress] = useState(0);
  const [voiceEnrollmentStage, setVoiceEnrollmentStage] = useState<
    "idle" | "preparing" | "recording" | "processing" | "success" | "error"
  >("idle");
  const [voiceEnrollmentResult, setVoiceEnrollmentResult] = useState<SpeakerEnrollmentResponse | null>(null);
  const [playingSpeakerProfileId, setPlayingSpeakerProfileId] = useState("");
  const speakerPreviewAudioRef = useRef<HTMLAudioElement | null>(null);

  const [onnxAvailable, setOnnxAvailable] = useState<boolean | null>(null);
  const [onnxMessage, setOnnxMessage] = useState("");
  const [onnxModels, setOnnxModels] = useState<OnnxModelInfo[]>([]);
  const [onnxModel, setOnnxModel] = useState("");
  const [onnxQuantization, setOnnxQuantization] = useState("int8");
  const onnxModelActionInFlightRef = useRef<Set<string>>(new Set());
  const [localPolishingCatalog, setLocalPolishingCatalog] = useState<LocalPolishingModelsResponse | null>(null);
  const [localPolishingLoading, setLocalPolishingLoading] = useState(false);
  const [localPolishingError, setLocalPolishingError] = useState("");
  const localPolishingActionInFlightRef = useRef<Set<string>>(new Set());

  const {
    speakerProfilesQuery,
    voiceEnrollmentDevicesQuery,
    meetingProfilesQuery,
    speakerModelQuery,
    outlookQuery,
    speakerProfileMutation,
    speakerModelMutation,
    voiceEnrollmentMutation,
    mergeProfilesMutation,
    outlookMutation,
    outlookCalendarMutation,
    outlookCredentialStatusUnavailable,
  } = useSettingsQueries({
    voiceEnrollmentOpen,
    voiceEnrollmentName,
    voiceEnrollmentDevice,
    mergeTargetProfileId,
    mergeSourceProfileId,
    setSpeakerProfilePendingDelete,
    setEditingSpeakerProfileId,
    setSpeakerProfileName,
    setVoiceEnrollmentResult,
    setVoiceEnrollmentProgress,
    setVoiceEnrollmentStage,
    setVoiceEnrollmentStartedAt,
    setMergeTargetProfileId,
    setMergeSourceProfileId,
    setOutlookDisconnectOpen,
  });

  useEffect(() => {
    return subscribeDesktopUpdateStatus(setDesktopUpdate);
  }, []);

  useEffect(
    () => () => {
      savedKeyResetTimersRef.current.forEach((timer) => {
        window.clearTimeout(timer);
      });
      savedKeyResetTimersRef.current.clear();
    },
    [],
  );

  useEffect(() => {
    if (!voiceEnrollmentMutation.isPending || voiceEnrollmentStartedAt === null) {
      return;
    }
    const updateEnrollmentProgress = () => {
      const elapsedMs = Date.now() - voiceEnrollmentStartedAt;
      if (elapsedMs < 600) {
        setVoiceEnrollmentStage("preparing");
        setVoiceEnrollmentProgress(Math.max(3, Math.round((elapsedMs / 600) * 8)));
        return;
      }
      if (elapsedMs < VOICE_ENROLLMENT_DURATION_MS + 600) {
        setVoiceEnrollmentStage("recording");
        const recordingElapsed = elapsedMs - 600;
        setVoiceEnrollmentProgress(
          Math.min(86, 8 + Math.round((recordingElapsed / VOICE_ENROLLMENT_DURATION_MS) * 78)),
        );
        return;
      }
      setVoiceEnrollmentStage("processing");
      setVoiceEnrollmentProgress(92);
    };
    updateEnrollmentProgress();
    const timer = window.setInterval(updateEnrollmentProgress, 150);
    return () => window.clearInterval(timer);
  }, [voiceEnrollmentMutation.isPending, voiceEnrollmentStartedAt]);

  useEffect(() => {
    if (!isTauriRuntime()) {
      return;
    }
    let cancelled = false;
    void checkDesktopUpdateIfDue({ force: true })
      .then((result) => {
        if (!cancelled) {
          setDesktopUpdate(result.status);
        }
      })
      .catch((error) => {
        console.debug("Settings update background check failed.", error);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const consumeRequestedSection = () => {
      let section: string;
      try {
        section = window.sessionStorage.getItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY) || "";
        if (section) {
          window.sessionStorage.removeItem(SETTINGS_SECTION_REQUEST_STORAGE_KEY);
        }
      } catch {
        section = "";
      }
      if (isSettingsSectionKey(section)) {
        requestSettingsSection(section);
      }
    };

    const handleSectionRequest = (event: Event) => {
      const section = String((event as CustomEvent<{ section?: string }>).detail?.section || "");
      if (isSettingsSectionKey(section)) {
        requestSettingsSection(section);
      }
    };

    consumeRequestedSection();
    const retryTimer = window.setTimeout(consumeRequestedSection, 120);
    window.addEventListener("scriber-open-settings-section", handleSectionRequest);
    return () => {
      window.clearTimeout(retryTimer);
      window.removeEventListener("scriber-open-settings-section", handleSectionRequest);
    };
  }, [requestSettingsSection]);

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

  useEffect(() => {
    if (!settingsLoaded || typeof IntersectionObserver === "undefined") {
      return;
    }

    // The section nav sits inside the sticky PageIntro, so the activation line is
    // the header's live bottom edge (it shrinks while condensing), not the nav's.
    const stickyHeader =
      document.querySelector<HTMLElement>(".settings-page [data-page-intro]") ??
      document.querySelector<HTMLElement>(".settings-page .settings-sticky-nav");
    const scrollContainer = document.querySelector<HTMLElement>('[data-app-scroll-container="true"]');
    const stickyOffset = settingsStickyOffset();
    let animationFrame: number | null = null;
    const updateActiveSection = () => {
      animationFrame = null;
      const requestedSection = requestedSettingsSectionRef.current;
      if (requestedSection) {
        setActiveSettingsSection(requestedSection);
        return;
      }
      const sectionTops = new Map<SettingsSectionKey, number>();
      for (const section of SETTINGS_SECTION_KEYS) {
        const element = document.getElementById(SETTINGS_SECTION_IDS[section]);
        if (element) {
          sectionTops.set(section, element.getBoundingClientRect().top);
        }
      }
      const activationOffset = Math.ceil(stickyHeader?.getBoundingClientRect().bottom || 0) + 16;
      setActiveSettingsSection((current) =>
        chooseActiveSettingsSectionAtOffset(sectionTops, current, activationOffset),
      );
    };
    const scheduleActiveSectionUpdate = () => {
      if (animationFrame === null) {
        animationFrame = window.requestAnimationFrame(updateActiveSection);
      }
    };
    const finishRequestedSectionScroll = () => {
      const requestedSection = requestedSettingsSectionRef.current;
      if (!requestedSection) {
        scheduleActiveSectionUpdate();
        return;
      }
      requestedSettingsSectionRef.current = null;
      if (requestedSettingsSectionFallbackTimerRef.current !== null) {
        window.clearTimeout(requestedSettingsSectionFallbackTimerRef.current);
        requestedSettingsSectionFallbackTimerRef.current = null;
      }
      setActiveSettingsSection(requestedSection);
    };
    const observer = new IntersectionObserver(scheduleActiveSectionUpdate, {
      root: null,
      rootMargin: `-${stickyOffset}px 0px -58% 0px`,
      threshold: [0, 0.01],
    });

    for (const section of SETTINGS_SECTION_KEYS) {
      const element = document.getElementById(SETTINGS_SECTION_IDS[section]);
      if (element) {
        observer.observe(element);
      }
    }
    scheduleActiveSectionUpdate();
    scrollContainer?.addEventListener("scroll", scheduleActiveSectionUpdate, { passive: true });
    scrollContainer?.addEventListener("scrollend", finishRequestedSectionScroll);
    window.addEventListener("resize", scheduleActiveSectionUpdate);
    return () => {
      observer.disconnect();
      scrollContainer?.removeEventListener("scroll", scheduleActiveSectionUpdate);
      scrollContainer?.removeEventListener("scrollend", finishRequestedSectionScroll);
      window.removeEventListener("resize", scheduleActiveSectionUpdate);
      if (animationFrame !== null) {
        window.cancelAnimationFrame(animationFrame);
      }
    };
  }, [settingsLoaded]);

  const savedCredentialAvailable = (provider: string, value: string, extraValue?: string) =>
    credentialReadyKeys[provider] === true && hasValue(value) && (extraValue === undefined || hasValue(extraValue));

  const restoreRemoteCredentialDialogScroll = useCallback(() => {
    const snapshot = remoteCredentialDialogScrollRef.current;
    remoteCredentialDialogScrollRef.current = null;
    if (!snapshot || typeof window === "undefined") {
      return;
    }
    window.requestAnimationFrame(() => {
      restoreScrollSnapshot(snapshot);
      window.requestAnimationFrame(() => restoreScrollSnapshot(snapshot));
    });
  }, []);

  const openCredentialDialog = useCallback((requirement: CredentialRequirement | null) => {
    if (!requirement) {
      return;
    }
    remoteCredentialDialogScrollRef.current = captureScrollSnapshot();
    setCredentialDialogProvider(requirement.provider);
  }, []);

  const credentialDialogProps = (credentialId: string) => ({
    open: credentialDialogProvider === credentialId,
    onOpenChange: (open: boolean) => {
      if (open) {
        remoteCredentialDialogScrollRef.current = null;
      }
      setCredentialDialogProvider((current) => {
        if (open) {
          return credentialId;
        }
        return current === credentialId ? null : current;
      });
    },
    preserveScrollOnClose:
      credentialDialogProvider === credentialId && remoteCredentialDialogScrollRef.current !== null,
    onPreservedCloseAutoFocus: restoreRemoteCredentialDialogScroll,
  });


  const isCredentialReady = (requirement: CredentialRequirement | null) => {
    if (!requirement) return true;
    const spec = API_CREDENTIAL_SPEC_BY_ID[requirement.provider];
    if (!spec) return false;
    const extra = spec.credentialId === "Azure" ? azureMaiRegion : undefined;
    return savedCredentialAvailable(spec.credentialId, apiKeyValues[spec.credentialId] || "", extra);
  };

  const missingCredentialReason = (requirement: CredentialRequirement | null) =>
    requirement && !isCredentialReady(requirement) ? t(MISSING_CREDENTIAL_CTA) : undefined;

  const selectedCredentialRequirement = requiredCredentialForTranscriptionModel(transcriptionModel);
  const missingSelectedCredentialRequirement = isCredentialReady(selectedCredentialRequirement)
    ? null
    : selectedCredentialRequirement;
  const missingSummarizationCredentialRequirement = (() => {
    const requirement = requiredCredentialForLanguageModel(summarizationModel);
    return isCredentialReady(requirement) ? null : requirement;
  })();
  const missingPostProcessingCredentialRequirement = (() => {
    const requirement = requiredCredentialForLanguageModel(postProcessingModel);
    return isCredentialReady(requirement) ? null : requirement;
  })();
  const missingPostProcessingFallbackCredentialRequirement = (() => {
    const requirement = requiredCredentialForLanguageModel(postProcessingFallbackModel);
    return isCredentialReady(requirement) ? null : requirement;
  })();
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
  const customLanguageModelOption = (value: string): SummarizationModelOption => ({
    value,
    label: t("Custom OpenRouter model"),
    detail: t("Nitro route · {{model}}", { model: value }),
    group: "openrouter",
    icon: "openrouter",
  });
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
    (spec) => spec.isCloudStt && hasValue(apiKeyValues[spec.credentialId]),
  );

  const setApiKeyValue = (credentialId: string, value: string) => {
    setApiKeyValues((prev) => ({ ...prev, [credentialId]: value }));
    setSavedKeys((prev) => ({ ...prev, [credentialId]: false }));
    setCredentialReadyKeys((prev) => ({ ...prev, [credentialId]: false }));
  };

  const setShowApiKey = (credentialId: string, show: boolean) => {
    setShowApiKeys((prev) => ({ ...prev, [credentialId]: show }));
  };

  const markCredentialChanged = (provider: string, setter: (value: string) => void) => (value: string) => {
    setter(value);
    setSavedKeys((prev) => ({ ...prev, [provider]: false }));
    setCredentialReadyKeys((prev) => ({ ...prev, [provider]: false }));
  };

  const loadOnnxModels = useCallback(async () => {
    try {
      const res = await fetchWithTimeout(apiUrl("/api/onnx/models"), { credentials: "include" }, 30_000);
      if (!res.ok) {
        throw new Error(await res.text());
      }
      const data = (await res.json()) as OnnxModelsResponse;
      const available = data.available !== false;
      setOnnxAvailable(available);
      setOnnxMessage(data.message || "");
      const models = data.models || [];
      setOnnxModels(models);

      const current = data.currentModel || "";
      const selected = models.find((m) => m.id === current) ? current : models[0]?.id || "";
      setOnnxModel(selected);
      setOnnxQuantization(data.quantization || "int8");
    } catch (e: any) {
      setOnnxAvailable(false);
      setOnnxMessage(localizedSettingsError(e, "The requested settings action failed.", locale, t));
    }
  }, [locale, t]);

  const loadLocalPolishingModels = useCallback(async () => {
    setLocalPolishingLoading(true);
    try {
      const response = await fetchWithTimeout(
        apiUrl("/api/local-polishing/models"),
        { credentials: "include" },
        30_000,
      );
      if (!response.ok) {
        throw new Error(await responseErrorMessage(response));
      }
      const catalog = normalizeLocalPolishingModelsResponse(await response.json());
      setLocalPolishingCatalog(catalog);
      setLocalPolishingError("");
    } catch (error) {
      setLocalPolishingError(localizedSettingsError(error, "Local polishing model could not be loaded.", locale, t));
    } finally {
      setLocalPolishingLoading(false);
    }
  }, [locale, t]);


  useEffect(() => {
    let cancelled = false;

    const resources = loadSettingsBootstrapResources();
    void resources.autostart.then((autostart) => {
      if (cancelled) return;
      setAutostartEnabled(autostart.enabled || false);
      setAutostartAvailable(autostart.available || false);
    });
    void resources.microphones
      .then(async (microphones) => {
        if (cancelled) return;
        let microphonePayload = microphones;
        if (!Array.isArray(microphonePayload.devices)) {
          const response = await fetchWithTimeout(apiUrl("/api/microphones"), { credentials: "include" }, 10_000);
          if (response.ok) microphonePayload = (await response.json()) as MicrophonesResponse;
        }
        if (!cancelled) setInputDevices(microphonePayload.devices || []);
      })
      .catch(async (error: unknown) => {
        // A primary settings failure already has its own error presentation.
        // Device discovery must not add a duplicate or misleading settings toast.
        const settings = await resources.settings.catch(() => null);
        if (!settings) return;
        if (cancelled) return;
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

        const keys = settings.apiKeys || {};
        setHotkey(settings.hotkey || settings.hotkeyRaw || "Ctrl + Shift + D");
        setPostProcessingHotkey(
          settings.postProcessingHotkey || settings.postProcessingHotkeyRaw || "Ctrl + Shift + F",
        );
        setMeetingHotkey(settings.meetingHotkey || settings.meetingHotkeyRaw || "Ctrl + Shift + M");
        setRemoteDesktopHotkeys(settings.remoteDesktopHotkeys === true);
        setSonioxRealtimeModel(settings.sonioxRealtimeModel || "stt-rt-v6");
        setTranscriptionProviderModels(settings.transcriptionProviderModels || {});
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
        setSelectedDeviceId(settings.micDevice || "default");
        setLanguage(settings.language || "auto");
        setTranscriptionModel(serviceToTranscriptionModel(settings.defaultSttService || "", settings.sonioxMode || "realtime"));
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
        setPostProcessingEngine(settings.postProcessingEngine === "local" ? "local" : "cloud");
        setLocalPolishingVariant("qad_q4_0");
        setAutoSummarize(settings.autoSummarize === true);
        setYoutubePreferCaptions(settings.youtubePreferCaptions !== false);
        setVoiceprintLibraryOptIn(settings.voiceprintLibraryOptIn === true);
        setPostProcessingEnabled(settings.postProcessingEnabled !== false);
        postProcessingPromptStore.set(settings.postProcessingPrompt || defaultPostProcessingPrompt(getCurrentLocale()));
        const loadedVisualizerBarCount = normalizeVisualizerBarCount(settings.visualizerBarCount);
        setInitialVisualizerBarCount(loadedVisualizerBarCount);
        setOverlayVisualizerStyle(normalizeOverlayVisualizerStyle(settings.overlayVisualizerStyle));
        setDiagnosticLoggingEnabled(settings.diagnosticLoggingEnabled !== false);
        setMicAlwaysOn(settings.micAlwaysOn === true);
        setMicAutoStopEnabled(settings.micAutoStopEnabled === true);
        setMicAutoStopSilenceSeconds(settings.micAutoStopSilenceSeconds ?? 5);
        setSegmentSpeechWithVad(settings.segmentSpeechWithVad === true);
        setFavoriteMic(settings.favoriteMic || "");

        const loadedApiKeys: Record<string, string> = {};
        const loadedCredentialReadyKeys: Record<string, boolean> = {};
        for (const spec of API_CREDENTIAL_SPECS) {
          const val = String(keys[spec.apiKeyField] || "");
          loadedApiKeys[spec.credentialId] = val;
          const extraOk =
            !spec.extraApiKeyField || hasValue(String(keys[spec.extraApiKeyField] || spec.extraDefault || ""));
          loadedCredentialReadyKeys[spec.credentialId] = hasValue(val) && extraOk;
        }
        setApiKeyValues(loadedApiKeys);
        setAzureMaiRegion(keys.azureMaiRegion || "northeurope");
        setAzureMaiModel(keys.azureMaiModel || DEFAULT_AZURE_MAI_MODEL);
        setCredentialReadyKeys(loadedCredentialReadyKeys);
        setSavedKeys(loadedCredentialReadyKeys);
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
    customPostProcessingModelStore,
    customSummarizationModelStore,
    customVocabularyStore,
    postProcessingPromptStore,
    summarizationPromptStore,
    toast,
  ]);

  useEffect(() => {
    if (settingsLoaded && onnxAvailable === null) {
      loadOnnxModels();
    }
  }, [settingsLoaded, onnxAvailable, loadOnnxModels]);

  useEffect(() => {
    if (settingsLoaded && localPolishingCatalog === null && !localPolishingLoading && !localPolishingError) {
      void loadLocalPolishingModels();
    }
  }, [loadLocalPolishingModels, localPolishingCatalog, localPolishingError, localPolishingLoading, settingsLoaded]);

  const updateSettings = useCallback(
    async (patch: SettingsUpdatePayload): Promise<SettingsResponse> => {
      const request = settingsUpdateQueueRef.current.then(async () => {
        const res = await fetchWithTimeout(
          apiUrl("/api/settings"),
          {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(patch),
            credentials: "include",
          },
          15_000,
        );
        if (!res.ok) {
          throw new Error(await responseErrorMessage(res));
        }
        const updatedSettings = (await res.json()) as SettingsResponse;
        setTranscriptionProviderModels(updatedSettings.transcriptionProviderModels || {});
        queryClient.setQueryData<SettingsResponse>(["/api/settings"], updatedSettings);
        invalidateSettingsBootstrap();
        return updatedSettings;
      });
      settingsUpdateQueueRef.current = request.then(
        () => undefined,
        () => undefined,
      );
      return request;
    },
    [queryClient],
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
    [toast, updateSettings],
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

  const refreshMicrophones = useCallback(async () => {
    try {
      const res = await fetchWithTimeout(apiUrl("/api/microphones"), { credentials: "include" }, 10_000);
      if (!res.ok) {
        return;
      }
      const data = (await res.json()) as MicrophonesResponse;
      const devices = data.devices || [];
      setInputDevices(devices);
      const availableIds = new Set(devices.map((d) => d.deviceId));
      setSelectedDeviceId((prev) => {
        if (prev !== "default" && !availableIds.has(prev)) {
          return "default";
        }
        return prev;
      });
    } catch {
      // Best effort refresh on window focus.
    }
  }, []);


  const handleWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (!msg) return;
      if (msg.type === "microphones_updated") {
        const devices = msg.devices || [];
        setInputDevices(devices);

        const availableIds = new Set(devices.map((d) => d.deviceId));
        if (selectedDeviceId !== "default" && !availableIds.has(selectedDeviceId)) {
          setSelectedDeviceId("default");
          toast({
            title: t("Microphone disconnected"),
            description: t(
              "The selected microphone is no longer available. Scriber switched back to the Windows default.",
            ),
            duration: 3000,
          });
        }

        if (msg.favoriteMicRestored && typeof msg.restoredDeviceId === "string" && msg.restoredDeviceId) {
          setSelectedDeviceId(msg.restoredDeviceId);
          setFavoriteMic(msg.restoredDeviceId);
          const restoredLabel =
            typeof msg.restoredDeviceLabel === "string" && msg.restoredDeviceLabel
              ? msg.restoredDeviceLabel
              : msg.restoredDeviceId;
          toast({
            title: t("Favorite mic restored"),
            description: t("Favorite microphone '{{name}}' is available again.", { name: restoredLabel }),
            duration: 2500,
          });
        }
        return;
      }
      if (msg.type === "onnx_download_progress") {
        if (msg.quantization && msg.quantization !== onnxQuantization) {
          return;
        }
        setOnnxModels((prev) =>
          prev.map((m) =>
            m.id === msg.modelId
              ? {
                  ...m,
                  status: msg.status,
                  progress: typeof msg.progress === "number" ? msg.progress : m.progress,
                  message: msg.message || m.message,
                  downloaded: msg.status === "ready" ? true : m.downloaded,
                }
              : m,
          ),
        );
      }
      if (msg.type === "onnx_models_updated") {
        loadOnnxModels();
      }
      if (msg.type === "local_polishing_model_progress") {
        setLocalPolishingCatalog((current) => mergeLocalPolishingProgress(current, msg));
      }
      if (
        msg.type === "meeting_state" &&
        ["ready", "capture_failed", "finalization_failed", "analysis_failed", "discarded"].includes(msg.meeting.state)
      ) {
        void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      }
    },
    [loadOnnxModels, onnxQuantization, queryClient, selectedDeviceId, t, toast],
  );

  useSharedWebSocket(handleWsMessage);

  useEffect(() => {
    const onWindowFocus = () => {
      void refreshMicrophones();
      void loadLocalPolishingModels();
    };
    window.addEventListener("focus", onWindowFocus);
    return () => {
      window.removeEventListener("focus", onWindowFocus);
    };
  }, [loadLocalPolishingModels, refreshMicrophones]);

  const selectedOnnxModel = onnxModels.find((m) => m.id === onnxModel) || onnxModels[0];
  const selectedMicIndex = inputDevices.findIndex(
    (device, index) => (device.deviceId || `device-${index}`) === selectedDeviceId,
  );
  const selectedMicDevice = selectedMicIndex >= 0 ? inputDevices[selectedMicIndex] : undefined;
  const selectedMicLabel =
    inputDevices.length === 0
      ? t("Loading devices...")
      : selectedMicDevice
        ? (selectedMicDevice.deviceId || `device-${selectedMicIndex}`) === "default"
          ? t("Default microphone")
          : selectedMicDevice.label || t("Device {{number}}", { number: formatNumber(selectedMicIndex + 1) })
        : selectedDeviceId === "default"
          ? t("Default microphone")
          : "";
  const savedSpeakerCount = speakerProfilesQuery.data?.items.length ?? 0;
  const hasSelectedMic = Boolean(selectedMicDevice || selectedDeviceId === "default");
  const selectedLanguage = LANGUAGE_OPTIONS.find((option) => option.value === language) || LANGUAGE_OPTIONS[0];
  const selectedTranscriptionModelOption = TRANSCRIPTION_MODEL_OPTIONS.find(
    (option) => option.value === transcriptionModel,
  );
  const selectedProviderModelOption = providerModelOptions.find((option) => option.value === transcriptionModel);
  const sileroDisabledForSelectedProvider = selectedProviderModelOption?.group === "cloud_streaming";
  const supportedQuantizations = selectedOnnxModel?.supportedQuantizations || ["int8", "fp32"];
  const quantizationSupported = supportedQuantizations.includes(onnxQuantization);
  const formatSize = (sizeMb?: number) => {
    if (!sizeMb) return "";
    if (sizeMb >= 1024)
      return t("{{size}} GB", {
        size: formatNumber(sizeMb / 1024, { minimumFractionDigits: 1, maximumFractionDigits: 1 }),
      });
    return t("{{size}} MB", { size: formatNumber(sizeMb) });
  };
  const formatOnnxRuntime = (runtime?: string) => {
    if (!runtime || runtime === "onnx_asr") return t("ONNX Runtime");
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

  const providerGroups = [
    {
      key: "cloud_streaming",
      label: t("Cloud streaming"),
      description: t("True realtime STT streams."),
      items: sortProviderOptionsByErrorRate(
        providerModelOptions.filter((option) => option.group === "cloud_streaming"),
        localeTag,
      ),
    },
    {
      key: "cloud_async",
      label: t("Cloud async / segmented / batch"),
      description: t("Uploads completed speech segments or finalizes captured audio after recording stops."),
      items: sortProviderOptionsByErrorRate(
        providerModelOptions.filter((option) => option.group === "cloud_async"),
        localeTag,
      ),
    },
    {
      key: "local",
      label: t("Local"),
      description: t("Runs on this device."),
      items: providerModelOptions.filter((option) => option.group === "local"),
    },
  ];
  const readyProviderCount = providerModelOptions.filter((option) => {
    const requirement = requiredCredentialForTranscriptionModel(option.value);
    return !missingCredentialReason(requirement);
  }).length;
  const displayedProviderGroups = providerGroups
    .map((group) => ({
      ...group,
      items: showReadyProvidersOnly
        ? group.items.filter((option) => {
            const requirement = requiredCredentialForTranscriptionModel(option.value);
            return !missingCredentialReason(requirement);
          })
        : group.items,
    }))
    .filter((group) => group.items.length > 0);
  const summaryModelGroups = [
    {
      key: "gemini",
      label: "Gemini",
      items: summarizationModelOptions.filter((option) => option.group === "gemini"),
    },
    {
      key: "cerebras",
      label: "Cerebras",
      items: summarizationModelOptions.filter((option) => option.group === "cerebras"),
    },
    {
      key: "celeris",
      label: "Celeris",
      items: summarizationModelOptions.filter((option) => option.group === "celeris"),
    },
    {
      key: "meta",
      label: "Meta",
      items: summarizationModelOptions.filter((option) => option.group === "meta"),
    },
    {
      key: "openrouter",
      label: "OpenRouter",
      items: [
        ...summarizationModelOptions.filter((option) => option.group === "openrouter"),
        ...(selectedCustomSummarizationModel ? [customLanguageModelOption(selectedCustomSummarizationModel)] : []),
      ],
    },
    {
      key: "openai",
      label: "OpenAI",
      items: summarizationModelOptions.filter((option) => option.group === "openai"),
    },
  ];
  const compactTranscriptionModelLabel =
    transcriptionModel === "onnx_local"
      ? t("Local ONNX")
      : selectedTranscriptionModelOption
        ? t(selectedTranscriptionModelOption.label.replace(" - No API Key", ""))
        : transcriptionModel || t("Select provider");


  return {
    t,
    locale,
    localeTag,
    setLocale,
    formatDate,
    formatNumber,
    formatRelativeDate,
    formatFullDateTime,
    queryClient,
    toast,
    transcriptionProviderModels,
    setTranscriptionProviderModels,
    providerModelOptions,
    summarizationModelOptions,
    postProcessingModelOptions,
    postProcessingFallbackModelOptions,
    estimateExchangeRateLabel,
    apiKeyValues,
    setApiKeyValues,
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
    savedCustomVocabularyRef,
    pendingCustomVocabularyRef,
    customVocabularySaveInFlightRef,
    summarizationPromptStore,
    postProcessingPromptStore,
    activeSettingsSection,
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
    setSonioxRealtimeModel,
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
    savedKeys,
    setSavedKeys,
    savedKeyResetTimersRef,
    credentialReadyKeys,
    setCredentialReadyKeys,
    credentialDialogProvider,
    setCredentialDialogProvider,
    showReadyProvidersOnly,
    setShowReadyProvidersOnly,
    inputDevices,
    setInputDevices,
    selectedDeviceId,
    setSelectedDeviceId,
    transcriptionModel,
    setTranscriptionModel,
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
    postProcessingFallbackModelSaveGenerationRef,
    autoSummarize,
    setAutoSummarize,
    youtubePreferCaptions,
    setYoutubePreferCaptions,
    voiceprintLibraryOptIn,
    setVoiceprintLibraryOptIn,
    mergeTargetProfileId,
    setMergeTargetProfileId,
    mergeSourceProfileId,
    setMergeSourceProfileId,
    editingSpeakerProfileId,
    setEditingSpeakerProfileId,
    speakerProfileName,
    setSpeakerProfileName,
    postProcessingEnabled,
    setPostProcessingEnabled,
    postProcessingEngine,
    setPostProcessingEngine,
    localPolishingVariant,
    setLocalPolishingVariant,
    language,
    setLanguage,
    initialVisualizerBarCount,
    setInitialVisualizerBarCount,
    overlayVisualizerStyle,
    setOverlayVisualizerStyle,
    overlayVisualizerStyleSaving,
    setOverlayVisualizerStyleSaving,
    overlayVisualizerStyleSavingRef,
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
    isMicDropdownOpen,
    setIsMicDropdownOpen,
    isLanguageDropdownOpen,
    setIsLanguageDropdownOpen,
    speakerProfilePendingDelete,
    setSpeakerProfilePendingDelete,
    voiceLibraryDeleteOpen,
    setVoiceLibraryDeleteOpen,
    outlookDisconnectOpen,
    setOutlookDisconnectOpen,
    voiceLibraryDeletePending,
    setVoiceLibraryDeletePending,
    voiceEnrollmentOpen,
    setVoiceEnrollmentOpen,
    voiceEnrollmentName,
    setVoiceEnrollmentName,
    voiceEnrollmentDevice,
    setVoiceEnrollmentDevice,
    voiceEnrollmentStartedAt,
    setVoiceEnrollmentStartedAt,
    voiceEnrollmentProgress,
    setVoiceEnrollmentProgress,
    voiceEnrollmentStage,
    setVoiceEnrollmentStage,
    voiceEnrollmentResult,
    setVoiceEnrollmentResult,
    playingSpeakerProfileId,
    setPlayingSpeakerProfileId,
    speakerPreviewAudioRef,
    onnxAvailable,
    setOnnxAvailable,
    onnxMessage,
    setOnnxMessage,
    onnxModels,
    setOnnxModels,
    onnxModel,
    setOnnxModel,
    onnxQuantization,
    setOnnxQuantization,
    onnxModelActionInFlightRef,
    localPolishingCatalog,
    setLocalPolishingCatalog,
    localPolishingLoading,
    localPolishingError,
    localPolishingActionInFlightRef,
    speakerProfilesQuery,
    voiceEnrollmentDevicesQuery,
    meetingProfilesQuery,
    speakerModelQuery,
    outlookQuery,
    speakerProfileMutation,
    speakerModelMutation,
    voiceEnrollmentMutation,
    mergeProfilesMutation,
    outlookMutation,
    outlookCalendarMutation,
    outlookCredentialStatusUnavailable,
    openCredentialDialog,
    credentialDialogProps,
    isCredentialReady,
    missingCredentialReason,
    selectedCredentialRequirement,
    missingSelectedCredentialRequirement,
    missingPostProcessingCredentialRequirement,
    missingPostProcessingFallbackCredentialRequirement,
    selectedCustomSummarizationModel,
    selectedCustomPostProcessingModel,
    selectedCustomMeetingAnalysisModel,
    selectedPostProcessingModelOption,
    selectedPostProcessingFallbackModelOption,
    meetingAnalysisModelOptions,
    selectedMeetingFinalOption,
    selectedMeetingProfile,
    meetingCostEstimate,
    finalOnlyHourlyCost,
    liveAndFinalHourlyCost,
    missingActiveCredentialRequirements,
    hasAnyManagedCloudSttCredential,
    markCredentialChanged,
    loadOnnxModels,
    loadLocalPolishingModels,
    updateSettings,
    saveCustomVocabulary,
    refreshMicrophones,
    selectedOnnxModel,
    selectedMicIndex,
    selectedMicDevice,
    selectedMicLabel,
    savedSpeakerCount,
    hasSelectedMic,
    selectedLanguage,
    selectedTranscriptionModelOption,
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
    readyProviderCount,
    displayedProviderGroups,
    summaryModelGroups,
    compactTranscriptionModelLabel,
  };
}
