import { useCallback, useEffect, useRef, type RefObject } from "react";
import {
  apiUrl,
  refreshGlobalHotkey,
  setGlobalHotkeyCaptureActive,
  setAutostartEnabled as setDesktopAutostartEnabled,
} from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import type {
  DiarizationComponentStatus,
  LocalModelActionResponse,
  LocalPolishingOperationResponse,
  LocalPolishingVariant,
  PostProcessingEngine,
  SettingsUpdatePayload,
} from "@/lib/api-types";
import {
  checkDesktopUpdate,
  installDesktopUpdate,
  openDesktopUpdateReleaseNotes,
  remindDesktopUpdateLater,
  skipDesktopUpdateVersion,
  updateDesktopUpdateSettings,
} from "@/lib/desktop-updates";
import { normalizeOverlayVisualizerStyle } from "@/lib/visualizer-settings";
import { LOCAL_POLISHING_MODEL_LABEL, mergeLocalPolishingProgress } from "@/lib/local-polishing";
import { defaultPostProcessingPrompt } from "@/lib/settings-presentation";
import {
  API_CREDENTIAL_SPEC_BY_ID,
  DEFAULT_AZURE_MAI_MODEL,
  canonicalCustomOpenRouterModelCode,
  hasValue,
  hotkeyDisplayFromKeyboardEvent,
  isCanonicalCustomOpenRouterModelCode,
  localizedSettingsError,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
  transcriptionSettingsPatch,
  type HotkeyCaptureEvent,
} from "./settings-catalog";
import { useSettingsState } from "./useSettingsState";
import { toast } from "@/hooks/use-toast";

function useHotkeyCapture(
  active: boolean,
  setActive: (open: boolean) => void,
  setValue: (hotkey: string) => void,
  captureRef: RefObject<HTMLDivElement | null>,
) {
  const onKeyDown = useCallback(
    (event: HotkeyCaptureEvent) => {
      event.preventDefault?.();
      event.stopPropagation?.();
      if (event.key === "Escape") {
        setActive(false);
        return;
      }
      const nextHotkey = hotkeyDisplayFromKeyboardEvent(event);
      if (nextHotkey) setValue(nextHotkey);
    },
    [setActive, setValue],
  );

  useEffect(() => {
    if (!active) return;
    void setGlobalHotkeyCaptureActive(true).catch((error) => {
      console.debug("Could not suspend global hotkey while recording shortcut.", error);
    });
    const focusFrame = window.requestAnimationFrame(() => captureRef.current?.focus());
    const handleWindowKeyDown = (event: KeyboardEvent) => onKeyDown(event);
    window.addEventListener("keydown", handleWindowKeyDown, true);
    return () => {
      window.cancelAnimationFrame(focusFrame);
      window.removeEventListener("keydown", handleWindowKeyDown, true);
      void setGlobalHotkeyCaptureActive(false).catch((error) => {
        console.debug("Could not resume global hotkey after recording shortcut.", error);
      });
    };
  }, [active, captureRef, onKeyDown]);
}

type SettingsState = ReturnType<typeof useSettingsState>;

// updateSettings serializes writes. Earlier saves may advance the rollback
// point, but only the last one may replace the user's visible selection.
function useOptimisticSetting<T>(state: SettingsState, current: T, select: (value: T) => void) {
  const { t, locale, updateSettings } = state;
  const confirmed = useRef(current);
  const pending = useRef(0);

  return useCallback(
    async (value: T, patch: SettingsUpdatePayload, description?: string) => {
      if (!pending.current) confirmed.current = current;
      pending.current++;
      select(value);
      try {
        await updateSettings(patch);
        confirmed.current = value;
        if (pending.current === 1 && description) toast({ title: t("Saved"), description, duration: 2000 });
        return true;
      } catch (error) {
        if (pending.current === 1) {
          select(confirmed.current);
          toast({
            title: t("Save failed"),
            description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
            duration: 4000,
          });
        }
        return false;
      } finally {
        pending.current--;
      }
    },
    [current, locale, select, t, updateSettings],
  );
}

type ModelSetting = "transcriptionModel" | "summarizationModel" | "postProcessingModel" | "postProcessingFallbackModel";

function useModelSelection(
  state: SettingsState,
  setting: ModelSetting,
  select: (model: string) => void,
  successMessage?: string,
) {
  const { isCredentialReady, openCredentialDialog } = state;
  const save = useOptimisticSetting(state, state[setting], select);
  return useCallback(
    async (model: string) => {
      const isTranscription = setting === "transcriptionModel";
      const requirement = isTranscription
        ? requiredCredentialForTranscriptionModel(model)
        : requiredCredentialForLanguageModel(model);
      if (!isCredentialReady(requirement)) {
        openCredentialDialog(requirement);
        return;
      }
      await save(model, isTranscription ? transcriptionSettingsPatch(model) : { [setting]: model }, successMessage);
    },
    [isCredentialReady, openCredentialDialog, save, setting, successMessage],
  );
}

export function useSettingsController() {
  const state = useSettingsState();
  const {
    t,
    locale,
    queryClient,
    apiKeyValues,
    sonioxRegion,
    azureMaiRegion,
    azureMaiModel,
    customVocabularyStore,
    summarizationPromptStore,
    postProcessingPromptStore,
    hotkey,
    setHotkey,
    postProcessingHotkey,
    setPostProcessingHotkey,
    meetingHotkey,
    setMeetingHotkey,
    setRemoteDesktopHotkeys,
    setRemoteDesktopHotkeysSaving,
    meetingFinalProvider,
    meetingAnalysisModel,
    meetingAudioRetentionDays,
    setMeetingTranscriptionMode,
    setMeetingFinalProvider,
    setMeetingAnalysisModel,
    setMeetingSmartTurnEnabled,
    setMeetingAutoAnalyze,
    setMeetingAecEnabled,
    setMeetingAudioRetentionDays,
    setSpeakerDiarizationFallbackEnabled,
    setDiarizationComponent,
    setDiarizationComponentPending,
    isRecordingHotkey,
    setIsRecordingHotkey,
    isRecordingPostProcessingHotkey,
    setIsRecordingPostProcessingHotkey,
    isRecordingMeetingHotkey,
    setIsRecordingMeetingHotkey,
    hotkeyCaptureRef,
    postProcessingHotkeyCaptureRef,
    meetingHotkeyCaptureRef,
    setSavedKeys,
    savedKeyResetTimersRef,
    setCredentialReadyKeys,
    customSummarizationModelStore,
    setCustomSummarizationModelInvalid,
    customPostProcessingModelStore,
    setCustomPostProcessingModelInvalid,
    voiceprintLibraryOptIn,
    setVoiceprintLibraryOptIn,
    postProcessingEngine,
    setPostProcessingEngine,
    localPolishingVariant,
    setLocalPolishingVariant,
    overlayVisualizerStyle,
    setOverlayVisualizerStyle,
    setOverlayVisualizerStyleSaving,
    overlayVisualizerStyleSavingRef,
    setAutostartEnabled,
    setAutostartAvailable,
    diagnosticLoggingEnabled,
    setDiagnosticLoggingEnabled,
    setDiagnosticLoggingSaving,
    diagnosticLoggingSavingRef,
    desktopUpdate,
    setDesktopUpdate,
    setDesktopUpdateProgress,
    setIsCheckingDesktopUpdate,
    setIsInstallingDesktopUpdate,
    setMicAutoStopEnabled,
    setMicAutoStopSilenceSeconds,
    micAutoStopSaving,
    setMicAutoStopSaving,
    segmentSpeechWithVad,
    setSegmentSpeechWithVad,
    segmentSpeechWithVadSaving,
    setSegmentSpeechWithVadSaving,
    setIsMicDropdownOpen,
    setIsLanguageDropdownOpen,
    setVoiceLibraryDeleteOpen,
    voiceLibraryDeletePending,
    setVoiceLibraryDeletePending,
    playingSpeakerProfileId,
    setPlayingSpeakerProfileId,
    speakerPreviewAudioRef,
    onnxModels,
    setOnnxModels,
    onnxModel,
    setOnnxModel,
    onnxQuantization,
    setOnnxQuantization,
    onnxModelActionInFlightRef,
    localPolishingCatalog,
    setLocalPolishingCatalog,
    localPolishingActionInFlightRef,
    speakerProfilesQuery,
    loadOnnxModels,
    loadLocalPolishingModels,
    updateSettings,
    saveCustomVocabulary,
  } = state;

  function settingsError(error: unknown, title = t("Save failed"), duration = 4000) {
    toast({
      title,
      description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
      duration,
    });
  }

  function saved(description: string, duration = 2000) {
    toast({ title: t("Saved"), description, duration });
  }

  async function refreshHotkeys() {
    try {
      await refreshGlobalHotkey();
    } catch (error) {
      settingsError(error, t("Saved, hotkey refresh failed"), 5000);
    }
  }

  const handleSaveApiKey = async (provider: string) => {
    try {
      const spec = API_CREDENTIAL_SPEC_BY_ID[provider];
      const apiKeys: Record<string, string> = {};
      if (spec) {
        apiKeys[spec.apiKeyField] = apiKeyValues[provider] || "";
        if (provider === "Azure") {
          apiKeys.azureMaiRegion = azureMaiRegion || "northeurope";
          apiKeys.azureMaiModel = azureMaiModel || DEFAULT_AZURE_MAI_MODEL;
        }
      }
      await updateSettings({
        apiKeys,
        ...(provider === "Soniox" ? { sonioxRegion } : {}),
      });
      const credentialReady = Boolean(
        spec && hasValue(apiKeyValues[provider]) && (provider !== "Azure" || hasValue(azureMaiRegion || "northeurope")),
      );
      setCredentialReadyKeys((prev) => ({ ...prev, [provider]: credentialReady }));
      setSavedKeys((prev) => ({ ...prev, [provider]: credentialReady }));
      saved(t("{{provider}} settings updated.", { provider }));
      const previousResetTimer = savedKeyResetTimersRef.current.get(provider);
      if (previousResetTimer !== undefined) window.clearTimeout(previousResetTimer);
      const resetTimer = window.setTimeout(() => {
        setSavedKeys((prev) => ({ ...prev, [provider]: false }));
        savedKeyResetTimersRef.current.delete(provider);
      }, 2000);
      savedKeyResetTimersRef.current.set(provider, resetTimer);
    } catch (e) {
      settingsError(e);
    }
  };

  useHotkeyCapture(isRecordingHotkey, setIsRecordingHotkey, setHotkey, hotkeyCaptureRef);
  useHotkeyCapture(
    isRecordingPostProcessingHotkey,
    setIsRecordingPostProcessingHotkey,
    setPostProcessingHotkey,
    postProcessingHotkeyCaptureRef,
  );
  useHotkeyCapture(isRecordingMeetingHotkey, setIsRecordingMeetingHotkey, setMeetingHotkey, meetingHotkeyCaptureRef);

  const saveMicrophone = useOptimisticSetting(state, state.selectedDeviceId, state.setSelectedDeviceId);
  const handleMicDeviceSelectFromDropdown = async (deviceId: string) => {
    if (await saveMicrophone(deviceId, { micDevice: deviceId })) {
      window.setTimeout(() => setIsMicDropdownOpen(false), 500);
    }
  };

  const saveFavorite = useOptimisticSetting(state, state.favoriteMic, state.setFavoriteMic);
  const handleSetFavoriteMic = async (deviceId: string) => {
    const favoriteMic = state.favoriteMic === deviceId ? "" : deviceId;
    if (await saveFavorite(favoriteMic, { favoriteMic })) {
      toast({
        title: favoriteMic ? t("Favorite set") : t("Favorite cleared"),
        description: favoriteMic
          ? t("This microphone will be used automatically when available.")
          : t("No preferred microphone set."),
        duration: 2000,
      });
    }
  };

  const handleTranscriptionModelChange = useModelSelection(state, "transcriptionModel", state.setTranscriptionModel);

  const saveLanguage = useOptimisticSetting(state, state.language, state.setLanguage);
  const handleLanguageChange = (language: string) => saveLanguage(language, { language });
  const handleLanguageSelectFromDropdown = async (value: string) => {
    if (await handleLanguageChange(value)) window.setTimeout(() => setIsLanguageDropdownOpen(false), 500);
  };

  const handleOnnxModelChange = async (value: string) => {
    const previousModel = onnxModel;
    const previousQuantization = onnxQuantization;
    setOnnxModel(value);
    try {
      const selected = onnxModels.find((m) => m.id === value);
      const supported = selected?.supportedQuantizations || ["int8", "fp32"];
      if (!supported.includes(onnxQuantization)) {
        const nextQuant = supported[0];
        setOnnxQuantization(nextQuant);
        await updateSettings({ onnxModel: value, onnxQuantization: nextQuant });
      } else {
        await updateSettings({ onnxModel: value });
      }
      saved(t("Local model selection updated."));
    } catch (e) {
      setOnnxModel(previousModel);
      setOnnxQuantization(previousQuantization);
      settingsError(e);
    }
  };

  const handleOnnxQuantizationChange = async (value: string) => {
    const previousValue = onnxQuantization;
    setOnnxQuantization(value);
    try {
      await updateSettings({ onnxQuantization: value });
      await loadOnnxModels();
      saved(t("Quantization updated."));
    } catch (e) {
      setOnnxQuantization(previousValue);
      settingsError(e);
    }
  };

  const handleOnnxDownload = async (modelId: string) => {
    if (!modelId || onnxModelActionInFlightRef.current.has(modelId)) return;
    onnxModelActionInFlightRef.current.add(modelId);
    setOnnxModels((prev) =>
      prev.map((m) =>
        m.id === modelId ? { ...m, status: "downloading", progress: 0, message: "Starting download..." } : m,
      ),
    );
    try {
      const res = await fetchWithTimeout(
        apiUrl("/api/onnx/download"),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ modelId, quantization: onnxQuantization }),
          credentials: "include",
        },
        2 * 60 * 60_000,
      );
      const data = (await res.json().catch(() => ({}))) as LocalModelActionResponse;
      if (!res.ok || data?.success === false) {
        throw new Error(data?.message || "Download failed");
      }
      toast({
        title: t("Download finished"),
        description: t("Model downloaded successfully."),
        duration: 2000,
      });
    } catch (e) {
      settingsError(e, t("Download failed"));
    } finally {
      onnxModelActionInFlightRef.current.delete(modelId);
      await loadOnnxModels();
    }
  };

  const handleOnnxDelete = async (modelId: string) => {
    if (!modelId || onnxModelActionInFlightRef.current.has(modelId)) return;
    onnxModelActionInFlightRef.current.add(modelId);
    try {
      const res = await fetchWithTimeout(
        apiUrl(`/api/onnx/models/${encodeURIComponent(modelId)}?quantization=${encodeURIComponent(onnxQuantization)}`),
        {
          method: "DELETE",
          credentials: "include",
        },
        30_000,
      );
      const data = (await res.json().catch(() => ({}))) as LocalModelActionResponse;
      if (!res.ok || data?.success === false) {
        throw new Error(data?.message || "Delete failed");
      }
      toast({
        title: t("Deleted"),
        description: t("Model removed from cache."),
        duration: 2000,
      });
      await loadOnnxModels();
    } catch (e) {
      settingsError(e, t("Delete failed"));
    } finally {
      onnxModelActionInFlightRef.current.delete(modelId);
    }
  };

  const handlePostProcessingEngineChange = async (engine: PostProcessingEngine) => {
    if (engine === "local") {
      const selected = localPolishingCatalog?.models.find((model) => model.variant === localPolishingVariant);
      if (selected?.status !== "ready") {
        toast({
          title: t("Local model not ready"),
          description: t("Install a local model, then choose Use locally."),
          duration: 3500,
        });
        return;
      }
    }
    const previous = postProcessingEngine;
    setPostProcessingEngine(engine);
    try {
      await updateSettings({ postProcessingEngine: engine });
      toast({
        title: t("Saved"),
        description:
          engine === "local"
            ? t("Live cleanup now runs on this device.")
            : t("Live cleanup now uses the selected cloud model."),
        duration: 2000,
      });
    } catch (error) {
      setPostProcessingEngine(previous);
      settingsError(error);
    }
  };

  const handleLocalPolishingInstall = async (variant: LocalPolishingVariant) => {
    const actionKey = `install:${variant}`;
    if (localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    setLocalPolishingCatalog((current) =>
      mergeLocalPolishingProgress(current, { variant, status: "downloading", progress: 0 }),
    );
    try {
      const response = await fetchWithTimeout(
        apiUrl(`/api/local-polishing/models/${encodeURIComponent(variant)}/install`),
        { method: "POST", credentials: "include" },
        30_000,
      );
      const payload = (await response.json().catch(() => ({}))) as LocalPolishingOperationResponse;
      if (!response.ok || payload.success === false) {
        throw new Error(payload.message || `${response.status}: ${response.statusText}`);
      }
      if (payload.operationId) {
        setLocalPolishingCatalog((current) =>
          mergeLocalPolishingProgress(current, {
            variant,
            status: payload.status || "downloading",
            operationId: payload.operationId,
          }),
        );
      }
      toast({
        title: t("Download started"),
        description: t("The model will stay inactive until you choose Use locally."),
        duration: 3000,
      });
    } catch (error) {
      settingsError(error, t("Download failed"), 5000);
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadLocalPolishingModels();
    }
  };

  const handleLocalPolishingCancel = async (operationId: string) => {
    const actionKey = `cancel:${operationId}`;
    if (!operationId || localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    try {
      const response = await fetchWithTimeout(
        apiUrl(`/api/local-polishing/model-operations/${encodeURIComponent(operationId)}`),
        { method: "DELETE", credentials: "include" },
        30_000,
      );
      const payload = (await response.json().catch(() => ({}))) as LocalPolishingOperationResponse;
      if (!response.ok || payload.success === false) {
        throw new Error(payload.message || `${response.status}: ${response.statusText}`);
      }
      toast({
        title: payload.status === "cancelled" ? t("Download canceled") : t("Cancellation requested"),
        duration: 2500,
      });
    } catch (error) {
      settingsError(error, t("Cancel failed"));
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadLocalPolishingModels();
    }
  };

  const handleLocalPolishingUse = async (variant: LocalPolishingVariant) => {
    const model = localPolishingCatalog?.models.find((candidate) => candidate.variant === variant);
    if (model?.status !== "ready") return;
    const previousEngine = postProcessingEngine;
    const previousVariant = localPolishingVariant;
    setPostProcessingEngine("local");
    setLocalPolishingVariant(variant);
    try {
      await updateSettings({ postProcessingEngine: "local", localPolishingVariant: variant });
      toast({
        title: t("Local cleanup selected"),
        description: t("New post-processed dictations will use {{model}} on this device.", {
          model: LOCAL_POLISHING_MODEL_LABEL,
        }),
        duration: 3000,
      });
    } catch (error) {
      setPostProcessingEngine(previousEngine);
      setLocalPolishingVariant(previousVariant);
      settingsError(error);
    }
  };

  const handleLocalPolishingRemove = async (variant: LocalPolishingVariant) => {
    const actionKey = `remove:${variant}`;
    if (localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    try {
      const response = await fetchWithTimeout(
        apiUrl(`/api/local-polishing/models/${encodeURIComponent(variant)}`),
        { method: "DELETE", credentials: "include" },
        30_000,
      );
      const payload = (await response.json().catch(() => ({}))) as LocalPolishingOperationResponse;
      if (!response.ok || payload.success === false) {
        throw new Error(payload.message || `${response.status}: ${response.statusText}`);
      }
      toast({ title: t("Local model removed"), duration: 2500 });
    } catch (error) {
      settingsError(error, t("Delete failed"), 4500);
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadLocalPolishingModels();
    }
  };

  const handleSummarizationModelChange = useModelSelection(
    state,
    "summarizationModel",
    state.setSummarizationModel,
    t("Summarization model updated."),
  );
  const handlePostProcessingModelChange = useModelSelection(
    state,
    "postProcessingModel",
    state.setPostProcessingModel,
    t("Live post-processing model updated."),
  );
  const handlePostProcessingFallbackModelChange = useModelSelection(
    state,
    "postProcessingFallbackModel",
    state.setPostProcessingFallbackModel,
    t("Fallback model updated."),
  );

  const handleCustomSummarizationModelUse = async () => {
    const canonical = canonicalCustomOpenRouterModelCode(customSummarizationModelStore.get());
    if (!isCanonicalCustomOpenRouterModelCode(canonical)) {
      setCustomSummarizationModelInvalid(true);
      return;
    }
    customSummarizationModelStore.set(canonical);
    setCustomSummarizationModelInvalid(false);
    await handleSummarizationModelChange(canonical);
  };

  const handleCustomPostProcessingModelUse = async () => {
    const canonical = canonicalCustomOpenRouterModelCode(customPostProcessingModelStore.get());
    if (!isCanonicalCustomOpenRouterModelCode(canonical)) {
      setCustomPostProcessingModelInvalid(true);
      return;
    }
    customPostProcessingModelStore.set(canonical);
    setCustomPostProcessingModelInvalid(false);
    await handlePostProcessingModelChange(canonical);
  };

  const saveAutoSummary = useOptimisticSetting(state, state.autoSummarize, state.setAutoSummarize);
  const handleAutoSummarizeChange = (enabled: boolean) =>
    saveAutoSummary(
      enabled,
      { autoSummarize: enabled },
      enabled ? t("Auto-summarize enabled.") : t("Auto-summarize disabled."),
    );

  const saveCaptions = useOptimisticSetting(state, state.youtubePreferCaptions, state.setYoutubePreferCaptions);
  const handleYoutubePreferCaptionsChange = (enabled: boolean) =>
    saveCaptions(
      enabled,
      { youtubePreferCaptions: enabled },
      enabled
        ? t("YouTube captions will be used before audio transcription.")
        : t("YouTube videos will always be transcribed from audio."),
    );

  const handleVoiceprintOptInChange = async (enabled: boolean) => {
    const previousValue = voiceprintLibraryOptIn;
    setVoiceprintLibraryOptIn(enabled);
    try {
      await updateSettings({ voiceprintLibraryOptIn: enabled });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-model"] }),
        queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] }),
      ]);
      toast({
        title: t("Saved"),
        description: enabled
          ? t("Voice Library will recognize recurring speakers in new meetings after its local model is installed.")
          : t("Scriber will not learn new voices. Existing saved speakers remain until you delete them."),
        duration: 3500,
      });
    } catch (e) {
      setVoiceprintLibraryOptIn(previousValue);
      settingsError(e);
    }
  };

  const stopSpeakerPreview = useCallback(() => {
    const audio = speakerPreviewAudioRef.current;
    if (audio) {
      audio.pause();
      if (audio.src.startsWith("blob:")) URL.revokeObjectURL(audio.src);
      audio.removeAttribute("src");
      audio.load();
    }
    speakerPreviewAudioRef.current = null;
    setPlayingSpeakerProfileId("");
  }, [setPlayingSpeakerProfileId, speakerPreviewAudioRef]);

  useEffect(() => stopSpeakerPreview, [stopSpeakerPreview]);

  const toggleSpeakerPreview = async (profileId: string) => {
    if (playingSpeakerProfileId === profileId) {
      stopSpeakerPreview();
      return;
    }
    stopSpeakerPreview();
    const refreshed = await speakerProfilesQuery.refetch();
    const current = refreshed.data?.items.find((item) => item.id === profileId);
    if (!current?.preview) {
      toast({
        title: t("Voice sample is unavailable"),
        description: t("A reference sample will be saved after this voice is heard again."),
        variant: "destructive",
      });
      return;
    }
    try {
      const response = await fetchWithTimeout(apiUrl(current.preview.url), { credentials: "include" }, 10_000);
      if (!response.ok) throw new Error(`Voice sample unavailable (${response.status})`);
      const objectUrl = URL.createObjectURL(await response.blob());
      const audio = new Audio(objectUrl);
      speakerPreviewAudioRef.current = audio;
      audio.addEventListener("ended", stopSpeakerPreview, { once: true });
      audio.addEventListener("error", stopSpeakerPreview, { once: true });
      setPlayingSpeakerProfileId(profileId);
      void audio.play().catch(() => stopSpeakerPreview());
    } catch {
      stopSpeakerPreview();
      toast({
        title: t("Voice sample is unavailable"),
        description: t("Try again. If the problem continues, record a new named sample."),
        variant: "destructive",
      });
    }
  };

  const handleDeleteVoiceprintLibrary = async () => {
    if (voiceLibraryDeletePending) return;
    setVoiceLibraryDeletePending(true);
    try {
      const response = await fetchWithTimeout(
        apiUrl("/api/meetings/speaker-library"),
        {
          method: "DELETE",
          credentials: "include",
        },
        15_000,
      );
      if (!response.ok) throw new Error(`Delete failed (${response.status})`);
      setVoiceprintLibraryOptIn(false);
      setVoiceLibraryDeleteOpen(false);
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] });
      void queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-model"] });
      toast({
        title: t("Voice data deleted"),
        description: t("All saved speakers and the local download were removed."),
        duration: 3500,
      });
    } catch (e) {
      settingsError(e, t("Delete failed"), 5000);
    } finally {
      setVoiceLibraryDeletePending(false);
    }
  };

  const savePostProcessing = useOptimisticSetting(state, state.postProcessingEnabled, state.setPostProcessingEnabled);
  const handlePostProcessingEnabledChange = async (enabled: boolean) => {
    const message = enabled ? t("Live post-processing enabled.") : t("Live post-processing disabled.");
    if (await savePostProcessing(enabled, { postProcessingEnabled: enabled }, message)) await refreshHotkeys();
  };

  const handleRemoteDesktopHotkeysChange = async (enabled: boolean) => {
    setRemoteDesktopHotkeysSaving(true);
    try {
      const updated = await updateSettings({ remoteDesktopHotkeys: enabled });
      setRemoteDesktopHotkeys(updated.remoteDesktopHotkeys === true);
    } catch (error) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
        variant: "destructive",
      });
      setRemoteDesktopHotkeysSaving(false);
      return;
    }
    try {
      await refreshGlobalHotkey();
    } catch {
      toast({
        title: t("Saved, hotkey refresh failed"),
        description: t(
          "Remote Desktop hotkeys could not be enabled. Use a modifier with a letter, digit, function key, Space, Enter, Tab or Escape, then try again.",
        ),
        variant: "destructive",
      });
    } finally {
      setRemoteDesktopHotkeysSaving(false);
    }
  };

  const saveHotkeySetting = async (
    field: "hotkey" | "postProcessingHotkey",
    value: string,
    setValue: (v: string) => void,
    setRecording: (open: boolean) => void,
    successDescription: string,
  ) => {
    try {
      const updated = await updateSettings({ [field]: value });
      setValue(updated[field] || value);
      saved(successDescription);
    } catch (e) {
      settingsError(e);
      setRecording(false);
      return;
    }
    try {
      await setGlobalHotkeyCaptureActive(false);
      await refreshGlobalHotkey();
    } catch (e) {
      settingsError(e, t("Saved, hotkey refresh failed"), 5000);
    } finally {
      setRecording(false);
    }
  };

  const handleSaveHotkey = () =>
    saveHotkeySetting("hotkey", hotkey, setHotkey, setIsRecordingHotkey, t("Hotkey updated."));

  const handleSavePostProcessingHotkey = () =>
    saveHotkeySetting(
      "postProcessingHotkey",
      postProcessingHotkey,
      setPostProcessingHotkey,
      setIsRecordingPostProcessingHotkey,
      t("Post-processing hotkey updated."),
    );

  const handleSaveMeetingHotkey = async () => {
    try {
      const updated = await updateSettings({ meetingHotkey });
      setMeetingHotkey(updated.meetingHotkey || meetingHotkey);
      await setGlobalHotkeyCaptureActive(false);
      const status = await refreshGlobalHotkey();
      if (status?.meetingHotkey) setMeetingHotkey(status.meetingHotkey);
      saved(t("Meeting hotkey updated."));
    } catch (e) {
      settingsError(e, t("Meeting hotkey save failed"), 5000);
    } finally {
      setIsRecordingMeetingHotkey(false);
    }
  };

  const updateMeetingPreferences = async (patch: SettingsUpdatePayload) => {
    try {
      const updated = await updateSettings(patch);
      setMeetingTranscriptionMode(updated.meetingTranscriptionMode === "final_only" ? "final_only" : "live_final");
      setMeetingFinalProvider(updated.meetingFinalProvider || meetingFinalProvider);
      setMeetingAnalysisModel(updated.meetingAnalysisModel || meetingAnalysisModel);
      setMeetingSmartTurnEnabled(updated.meetingSmartTurnEnabled !== false);
      setMeetingAutoAnalyze(updated.meetingAutoAnalyze !== false);
      setMeetingAecEnabled(updated.meetingAecEnabled !== false);
      setMeetingAudioRetentionDays(updated.meetingAudioRetentionDays ?? meetingAudioRetentionDays);
      setSpeakerDiarizationFallbackEnabled(updated.speakerDiarizationFallbackEnabled !== false);
      await queryClient.invalidateQueries({ queryKey: ["/api/meeting-profiles"] });
      toast({
        title: t("Meeting settings saved"),
        description: t("New meetings will use these choices."),
        duration: 2200,
      });
    } catch (error: any) {
      settingsError(error, t("Meeting settings could not be saved"), 5000);
      throw error;
    }
  };

  const refreshDiarizationComponent = useCallback(async () => {
    const response = await fetchWithTimeout(
      apiUrl("/api/meetings/diarization-component"),
      { credentials: "include" },
      15_000,
    );
    if (!response.ok) throw new Error(`Component status failed (${response.status})`);
    setDiarizationComponent((await response.json()) as DiarizationComponentStatus);
  }, [setDiarizationComponent]);

  useEffect(() => {
    void refreshDiarizationComponent().catch(() => setDiarizationComponent(null));
  }, [refreshDiarizationComponent, setDiarizationComponent]);

  const installDiarizationComponent = async () => {
    setDiarizationComponentPending(true);
    try {
      const response = await fetchWithTimeout(
        apiUrl("/api/meetings/diarization-component"),
        { method: "POST", credentials: "include" },
        600_000,
      );
      const payload = (await response.json()) as DiarizationComponentStatus & { message?: string };
      if (!response.ok) throw new Error(payload.message || `Install failed (${response.status})`);
      setDiarizationComponent(payload);
      toast({
        title: t("Local speaker separation installed"),
        description: t("Local speaker separation is ready to use."),
        duration: 3500,
      });
    } catch (error: any) {
      settingsError(error, t("Local speaker separation could not be installed"), 6000);
    } finally {
      setDiarizationComponentPending(false);
    }
  };

  const saveRecordingMode = useOptimisticSetting(state, state.recordingMode, state.setRecordingMode);
  const handleRecordingModeChange = async (mode: string) => {
    const patch = { mode: mode === "press_hold" ? "push_to_talk" : "toggle" } as const;
    if (await saveRecordingMode(mode, patch)) await refreshHotkeys();
  };

  const handleCustomVocabBlur = () => saveCustomVocabulary(customVocabularyStore.get());

  async function savePrompt(patch: SettingsUpdatePayload, message: string) {
    try {
      await updateSettings(patch);
      saved(message);
      return true;
    } catch (error) {
      settingsError(error);
      return false;
    }
  }

  const handleSummarizationPromptBlur = () =>
    savePrompt({ summarizationPrompt: summarizationPromptStore.get() }, t("Summarization prompt updated."));
  const handlePostProcessingPromptBlur = () =>
    savePrompt({ postProcessingPrompt: postProcessingPromptStore.get() }, t("Live post-processing prompt updated."));

  const handleResetPostProcessingPrompt = async () => {
    const previous = postProcessingPromptStore.get();
    const postProcessingPrompt = defaultPostProcessingPrompt(locale);
    postProcessingPromptStore.set(postProcessingPrompt);
    const success = await savePrompt({ postProcessingPrompt }, t("Live post-processing prompt reset."));
    if (!success && postProcessingPromptStore.get() === postProcessingPrompt) postProcessingPromptStore.set(previous);
  };

  const handleOverlayVisualizerStyleChange = async (value: string) => {
    const style = normalizeOverlayVisualizerStyle(value);
    if (overlayVisualizerStyleSavingRef.current || style === overlayVisualizerStyle) {
      return;
    }
    const previousStyle = overlayVisualizerStyle;
    overlayVisualizerStyleSavingRef.current = true;
    setOverlayVisualizerStyleSaving(true);
    setOverlayVisualizerStyle(style);
    try {
      const updatedSettings = await updateSettings({ overlayVisualizerStyle: style });
      setOverlayVisualizerStyle(normalizeOverlayVisualizerStyle(updatedSettings.overlayVisualizerStyle));
    } catch (e) {
      setOverlayVisualizerStyle(previousStyle);
      settingsError(e);
    } finally {
      overlayVisualizerStyleSavingRef.current = false;
      setOverlayVisualizerStyleSaving(false);
    }
  };

  const handleDiagnosticLoggingChange = async (enabled: boolean) => {
    if (diagnosticLoggingSavingRef.current || enabled === diagnosticLoggingEnabled) return;
    diagnosticLoggingSavingRef.current = true;
    setDiagnosticLoggingSaving(true);
    try {
      const settings = await updateSettings({ diagnosticLoggingEnabled: enabled });
      setDiagnosticLoggingEnabled(settings.diagnosticLoggingEnabled !== false);
    } catch (error) {
      settingsError(error);
    } finally {
      diagnosticLoggingSavingRef.current = false;
      setDiagnosticLoggingSaving(false);
    }
  };

  const handleAutostartChange = async (enabled: boolean) => {
    setAutostartEnabled(enabled);
    try {
      const autostart = await setDesktopAutostartEnabled(enabled);
      setAutostartEnabled(autostart.enabled);
      setAutostartAvailable(autostart.available);

      saved(enabled ? t("Autostart enabled") : t("Autostart disabled"));
    } catch (e) {
      // Revert on error
      setAutostartEnabled(!enabled);
      settingsError(e);
    }
  };

  const handleCheckDesktopUpdate = async () => {
    setIsCheckingDesktopUpdate(true);
    setDesktopUpdateProgress(null);
    try {
      const status = await checkDesktopUpdate();
      setDesktopUpdate(status);
      toast({
        title: status.available ? t("Update available") : t("Update check finished"),
        description: t(status.message, status.messageValues),
        duration: 3500,
      });
    } catch (e) {
      const message = localizedSettingsError(e, "The requested settings action failed.", locale, t);
      setDesktopUpdate((prev) => ({
        ...prev,
        phase: "error",
        enabled: false,
        available: false,
        message: "Update check failed.",
      }));
      toast({
        title: t("Update check failed"),
        description: message,
        duration: 5000,
      });
    } finally {
      setIsCheckingDesktopUpdate(false);
    }
  };

  const handleInstallDesktopUpdate = async () => {
    setIsInstallingDesktopUpdate(true);
    try {
      const status = await installDesktopUpdate((progress) => {
        setDesktopUpdateProgress(progress);
      });
      setDesktopUpdate(status);
    } catch (e) {
      const message = localizedSettingsError(e, "The requested settings action failed.", locale, t);
      setDesktopUpdate((prev) => ({
        ...prev,
        phase: "error",
        message: "Update installation failed.",
      }));
      toast({
        title: t("Update failed"),
        description: message,
        duration: 5000,
      });
    } finally {
      setIsInstallingDesktopUpdate(false);
    }
  };

  const handleDesktopAutoCheckChange = (enabled: boolean) => {
    const status = updateDesktopUpdateSettings({ autoCheckEnabled: enabled });
    setDesktopUpdate(status);
    saved(enabled ? t("Weekly update checks enabled.") : t("Automatic update checks disabled."), 2500);
  };

  const handleRemindDesktopUpdateLater = () => {
    const status = remindDesktopUpdateLater(desktopUpdate.version);
    setDesktopUpdate(status);
    toast({
      title: t("Reminder set"),
      description: t("Scriber will remind you about this update tomorrow."),
      duration: 3000,
    });
  };

  const handleSkipDesktopUpdateVersion = () => {
    const status = skipDesktopUpdateVersion(desktopUpdate.version);
    setDesktopUpdate(status);
    toast({
      title: t("Update skipped"),
      description: t("This version will not be announced again."),
      duration: 3000,
    });
  };

  const handleOpenDesktopUpdateReleaseNotes = () => {
    void openDesktopUpdateReleaseNotes();
  };

  const saveMicPrewarm = useOptimisticSetting(state, state.micAlwaysOn, state.setMicAlwaysOn);
  const handleMicAlwaysOnChange = (enabled: boolean) =>
    saveMicPrewarm(
      enabled,
      { micAlwaysOn: enabled },
      enabled ? t("Mic pre-warming enabled") : t("Mic pre-warming disabled"),
    );

  const handleMicAutoStopChange = async (
    patch: Pick<SettingsUpdatePayload, "micAutoStopEnabled" | "micAutoStopSilenceSeconds">,
  ) => {
    if (micAutoStopSaving) return;
    setMicAutoStopSaving(true);
    try {
      const updated = await updateSettings(patch);
      setMicAutoStopEnabled(updated.micAutoStopEnabled === true);
      setMicAutoStopSilenceSeconds(updated.micAutoStopSilenceSeconds ?? 5);
      saved(t("Automatic stop settings updated."));
    } catch (error) {
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "Automatic stop settings could not be saved.", locale, t),
        duration: 4000,
      });
    } finally {
      setMicAutoStopSaving(false);
    }
  };

  const handleSegmentSpeechWithVadChange = async (enabled: boolean) => {
    if (segmentSpeechWithVadSaving) return;
    const previousValue = segmentSpeechWithVad;
    setSegmentSpeechWithVadSaving(true);
    try {
      const updated = await updateSettings({ segmentSpeechWithVad: enabled });
      const savedValue = updated.segmentSpeechWithVad === true;
      setSegmentSpeechWithVad(savedValue);
      saved(savedValue ? t("Silero voice detection enabled.") : t("Silero voice detection disabled."));
    } catch (error) {
      setSegmentSpeechWithVad(previousValue);
      toast({
        title: t("Save failed"),
        description: localizedSettingsError(error, "Silero voice detection could not be saved.", locale, t),
        duration: 4000,
      });
    } finally {
      setSegmentSpeechWithVadSaving(false);
    }
  };

  return {
    ...state,
    handleSaveApiKey,
    handleMicDeviceSelectFromDropdown,
    handleSetFavoriteMic,
    handleTranscriptionModelChange,
    handleLanguageChange,
    handleLanguageSelectFromDropdown,
    handleOnnxModelChange,
    handleOnnxQuantizationChange,
    handleOnnxDownload,
    handleOnnxDelete,
    handlePostProcessingEngineChange,
    handleLocalPolishingInstall,
    handleLocalPolishingCancel,
    handleLocalPolishingUse,
    handleLocalPolishingRemove,
    handleSummarizationModelChange,
    handlePostProcessingModelChange,
    handleCustomSummarizationModelUse,
    handleCustomPostProcessingModelUse,
    handlePostProcessingFallbackModelChange,
    handleAutoSummarizeChange,
    handleYoutubePreferCaptionsChange,
    handleVoiceprintOptInChange,
    stopSpeakerPreview,
    toggleSpeakerPreview,
    handleDeleteVoiceprintLibrary,
    handlePostProcessingEnabledChange,
    handleRemoteDesktopHotkeysChange,
    handleSaveHotkey,
    handleSavePostProcessingHotkey,
    handleSaveMeetingHotkey,
    updateMeetingPreferences,
    installDiarizationComponent,
    handleRecordingModeChange,
    handleCustomVocabBlur,
    handleSummarizationPromptBlur,
    handleOverlayVisualizerStyleChange,
    handleDiagnosticLoggingChange,
    handleAutostartChange,
    handleCheckDesktopUpdate,
    handlePostProcessingPromptBlur,
    handleResetPostProcessingPrompt,
    handleInstallDesktopUpdate,
    handleDesktopAutoCheckChange,
    handleRemindDesktopUpdateLater,
    handleSkipDesktopUpdateVersion,
    handleOpenDesktopUpdateReleaseNotes,
    handleMicAlwaysOnChange,
    handleMicAutoStopChange,
    handleSegmentSpeechWithVadChange,
  };
}

export type SettingsController = ReturnType<typeof useSettingsController>;
