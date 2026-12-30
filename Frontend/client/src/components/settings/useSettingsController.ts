import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import {
  apiUrl,
  type DesktopHotkeyStatus,
  getHotkeyCaptureRenderer,
  type HotkeyCaptureOwner,
  isTauriRuntime,
  refreshGlobalHotkey,
  setGlobalHotkeyCaptureActive,
  setAutostartEnabled as setDesktopAutostartEnabled,
} from "@/lib/backend";
import { fetchJsonWithTimeout, fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { getBackendSession } from "@/lib/backend-session";
import { trackBootstrapAutostart } from "@/lib/settings-bootstrap";
import { ApiRequestError } from "@/lib/request-errors";
import { modelDownloadHelp } from "@/lib/local-polishing-help";
import { saveMeetingProfileSetting } from "@/components/meeting/meeting-profile-writes";
import type {
  DiarizationComponentStatus,
  LocalModelActionResponse,
  LocalPolishingOperationResponse,
  LocalPolishingVariant,
  MeetingTranscriptionMode,
  PostProcessingEngine,
  SettingsUpdatePayload,
} from "@/lib/api-types";
import {
  checkDesktopUpdate,
  desktopUpdateInstallErrorMessage,
  installDesktopUpdate,
  openDesktopUpdateReleaseNotes,
  remindDesktopUpdateLater,
  skipDesktopUpdateVersion,
  updateDesktopUpdateSettings,
} from "@/lib/desktop-updates";
import { normalizeOverlayVisualizerStyle } from "@/lib/visualizer-settings";
import { canUseLocalPolishing, mergeLocalPolishingProgress } from "@/lib/local-polishing";
import {
  CleanupConfirmationMissing,
  LoggingConfirmationMissing,
  SpeechConfirmationMissing,
} from "@/lib/settings-writer";
import type { ShortcutField } from "@/lib/shortcut-binding";
import { shortcutConflicts, windowsShortcut } from "./shortcut-conflicts";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";
import { defaultPostProcessingPrompt } from "@/lib/settings-presentation";
import type { TextDraftStore } from "@/lib/text-draft-store";
import {
  API_CREDENTIAL_SPEC_BY_ID,
  DEFAULT_AZURE_MAI_MODEL,
  HOTKEY_MODIFIER_KEYS,
  canonicalCustomOpenRouterModelCode,
  hotkeyDisplayFromKeyboardEvent,
  isCanonicalCustomOpenRouterModelCode,
  localizedSettingsError,
  requiredCredentialForLanguageModel,
  requiredCredentialForTranscriptionModel,
  transcriptionSettingsPatch,
} from "./settings-catalog";
import { useSettingsState } from "./useSettingsState";
import { toast } from "@/hooks/use-toast";

async function confirmModelAction<T extends LocalModelActionResponse = LocalModelActionResponse>(
  url: string,
  init: RequestInit,
  timeout = 30_000,
) {
  const result = await fetchJsonWithTimeout<T>(url, { ...init, credentials: "include" }, timeout);
  if (result?.success !== true) throw new Error("Unconfirmed model action");
  return result;
}

// All three dialogs share the native shortcut registration. A save or
// cleanup belongs to exactly one dialog in one visible renderer.
let nextCapture = 0;
interface ShortcutRecording {
  signal: AbortSignal;
  owner?: HotkeyCaptureOwner;
  suspended?: boolean;
  release?: Promise<DesktopHotkeyStatus | null>;
  saving?: boolean;
}

function releaseShortcuts(recording: ShortcutRecording) {
  return (recording.release ??= recording.owner
    ? setGlobalHotkeyCaptureActive(recording.owner, false)
    : Promise.resolve(null));
}

function beginDesktopCapture(setActive: (open: boolean) => void, recording: ShortcutRecording) {
  const { signal } = recording;
  const capture = ++nextCapture;
  let retiredThrough = -1;
  const cancel = () => {
    if (!signal.aborted) setActive(false);
  };
  const checkVisibility = () => {
    if (document.hidden) cancel();
  };
  // An import can keep the main WebView alive in the tray. Also observe
  // visibility in case the window hides before native registration finishes.
  document.addEventListener("visibilitychange", checkVisibility, { signal });
  void import("@tauri-apps/api/event")
    .then(({ listen }) =>
      listen<number>("scriber-hotkey-capture-cancelled", ({ payload }) => {
        retiredThrough = Math.max(retiredThrough, payload);
        if (recording.owner && recording.owner.renderer <= retiredThrough) cancel();
      }),
    )
    .then((unlisten) => {
      // Tauri returns an async unlisten function. IPC may have shut down.
      const release = () => void Promise.resolve(unlisten()).catch(() => undefined);
      if (signal.aborted) release();
      else signal.addEventListener("abort", release, { once: true });
    })
    .catch(() => console.debug("Desktop hotkey cancellation listener unavailable."));
  void getHotkeyCaptureRenderer()
    .then(async (renderer) => {
      if (signal.aborted || recording.release) return;
      if (document.hidden || renderer <= retiredThrough) return cancel();
      recording.owner = { renderer, capture };
      const status = await setGlobalHotkeyCaptureActive(recording.owner, true);
      recording.suspended = status?.captureSuspended === true;
      if (!recording.suspended && !recording.release) cancel();
    })
    .catch(() => {
      if (!signal.aborted && !recording.release) {
        console.debug("Desktop hotkey capture unavailable.");
        cancel();
      }
    });
}

function useHotkeyCapture(
  active: boolean,
  setActive: (open: boolean) => void,
  savedValue: string,
  captureRef: RefObject<HTMLDivElement | null>,
) {
  const current = useRef<ShortcutRecording | null>(null);
  const [draft, setDraft] = useState(savedValue);
  const changeOpen = (open: boolean) => {
    if (open) setDraft(savedValue);
    setActive(open);
  };
  const handleWindowKeyDown = useCallback(
    (event: KeyboardEvent) => {
      // Keep native button activation, focus traversal and Radix's focus trap.
      // Modified keys (including Ctrl+Tab and Ctrl+Escape) remain recordable.
      if (document.activeElement !== captureRef.current) return;
      const modified = event.ctrlKey || event.altKey || event.metaKey;
      if (event.key === "Tab" && !modified) return;
      event.preventDefault();
      event.stopPropagation();
      if (event.key === "Escape" && !modified && !event.shiftKey) {
        setActive(false);
        return;
      }
      if (event.repeat || current.current?.saving || HOTKEY_MODIFIER_KEYS.has(event.key)) return;
      setDraft(hotkeyDisplayFromKeyboardEvent(event));
    },
    [captureRef, setActive],
  );

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const desktop = isTauriRuntime();
    if (desktop && document.hidden) {
      setActive(false);
      return;
    }
    const recording: ShortcutRecording = { signal: controller.signal };
    current.current = recording;
    if (desktop) beginDesktopCapture(setActive, recording);
    window.addEventListener("keydown", handleWindowKeyDown, true);
    return () => {
      current.current = null;
      controller.abort();
      window.removeEventListener("keydown", handleWindowKeyDown, true);
      void releaseShortcuts(recording).catch(() => {
        console.debug("Could not resume global hotkey after recording shortcut.");
      });
    };
  }, [active, handleWindowKeyDown, setActive]);
  return [current, active ? draft : savedValue, changeOpen] as const;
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

type ModelSetting = "summarizationModel" | "postProcessingModel" | "postProcessingFallbackModel";

function customModelHandler(
  store: TextDraftStore,
  setInvalid: (invalid: boolean) => void,
  select: (model: string) => Promise<void>,
) {
  return async () => {
    const canonical = canonicalCustomOpenRouterModelCode(store.get());
    const invalid = !isCanonicalCustomOpenRouterModelCode(canonical);
    setInvalid(invalid);
    if (invalid) return;
    store.set(canonical);
    await select(canonical);
  };
}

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
      const requirement = requiredCredentialForLanguageModel(model);
      if (!isCredentialReady(requirement)) {
        openCredentialDialog(requirement);
        return;
      }
      await save(model, { [setting]: model }, successMessage);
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
    hotkey: savedHotkey,
    setHotkey,
    postProcessingHotkey: savedPostProcessingHotkey,
    setPostProcessingHotkey,
    meetingHotkey: savedMeetingHotkey,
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
    beginCredentialSave,
    customSummarizationModelStore,
    setCustomSummarizationModelInvalid,
    customPostProcessingModelStore,
    setCustomPostProcessingModelInvalid,
    voiceprintLibraryOptIn,
    setVoiceprintLibraryOptIn,
    localPolishingVariant,
    setAutostartEnabled,
    setAutostartAvailable,
    diagnosticLogging,
    verifyDiagnosticLogging,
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
    loadModels,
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

  function modelActionError(error: unknown, title: string, onnxDownload = false) {
    // The local service can forward exceptions with signed URLs and paths.
    // A missing acknowledgement does not tell us whether the action ran.
    if (!(error instanceof ApiRequestError) || !error.httpStatus) {
      toast({
        title: t("Model action not confirmed"),
        description: t("Check the model status before trying again."),
        duration: 5000,
      });
      return;
    }
    const status = error.httpStatus;
    const description =
      status === 409
        ? t("The model is busy. Wait for the current operation to finish before trying again.")
        : onnxDownload && status === 500
          ? modelDownloadHelp(error.message, t)
          : t("Scriber could not complete the action (HTTP {{status}}). Check the model status before trying again.", {
              status,
            });
    toast({ title, description, duration: 5000 });
  }

  function saved(description: string, duration = 2000) {
    toast({ title: t("Saved"), description, duration });
  }

  function shortcutUnavailable(status: DesktopHotkeyStatus | null, field: ShortcutField) {
    // The browser has no native registration. A suspended renderer has not
    // attempted registration yet. Windows reports an unbound key as "".
    if (!status || status.captureSuspended) return false;
    if (status[field] !== "" && !(field === "hotkey" && status.registered === false)) return false;
    toast({
      title: t("Saved, shortcut unavailable"),
      description: t("Windows could not register this shortcut. Choose another key combination."),
      variant: "destructive",
      duration: 6000,
    });
    return true;
  }

  async function refreshHotkeys(field?: ShortcutField) {
    try {
      const status = await refreshGlobalHotkey();
      return !field || !shortcutUnavailable(status, field);
    } catch (error) {
      settingsError(error, t("Saved, hotkey refresh failed"), 5000);
      return false;
    }
  }

  const handleSaveApiKey = async (provider: string) => {
    const spec = API_CREDENTIAL_SPEC_BY_ID[provider];
    if (!spec) return;
    const finish = beginCredentialSave(provider);
    if (!finish) return;
    try {
      const apiKeys: Record<string, string> = { [spec.apiKeyField]: apiKeyValues[provider] || "" };
      if (provider === "Azure") {
        apiKeys.azureMaiRegion = azureMaiRegion || "northeurope";
        apiKeys.azureMaiModel = azureMaiModel || DEFAULT_AZURE_MAI_MODEL;
      }
      await saveMeetingProfileSetting(queryClient, () =>
        updateSettings({
          apiKeys,
          ...(provider === "Soniox" ? { sonioxRegion } : {}),
        }),
      );
      if (finish(true)) saved(t("{{provider}} settings updated.", { provider }));
    } catch {
      if (finish(false))
        toast({
          title: t("Credential not confirmed"),
          description: t("Your entry is still here. Check the Scriber connection, then save again."),
          duration: 5000,
        });
    }
  };

  const [dictationCapture, hotkeyDraft, changeDictationCapture] = useHotkeyCapture(
    isRecordingHotkey,
    setIsRecordingHotkey,
    savedHotkey,
    hotkeyCaptureRef,
  );
  const [postProcessingCapture, postProcessingHotkeyDraft, changePostProcessingCapture] = useHotkeyCapture(
    isRecordingPostProcessingHotkey,
    setIsRecordingPostProcessingHotkey,
    savedPostProcessingHotkey,
    postProcessingHotkeyCaptureRef,
  );
  const [meetingCapture, meetingHotkeyDraft, changeMeetingCapture] = useHotkeyCapture(
    isRecordingMeetingHotkey,
    setIsRecordingMeetingHotkey,
    savedMeetingHotkey,
    meetingHotkeyCaptureRef,
  );

  function shortcutConflict(field: ShortcutField, draft: string) {
    const conflicts = shortcutConflicts(field, draft, state);
    if (!conflicts.length) return "";
    const actions = {
      hotkey: t("Dictation"),
      postProcessingHotkey: t("Live post-processing"),
      meetingHotkey: t("Meetings"),
    };
    return t("This shortcut is already assigned to {{actions}}. Choose another shortcut.", {
      actions: conflicts.map((key) => actions[key]).join(", "),
    });
  }

  const saveMicrophone = useOptimisticSetting(state, state.selectedDeviceId, state.setSelectedDeviceId);
  const handleMicDeviceSelectFromDropdown = (deviceId: string) => saveMicrophone(deviceId, { micDevice: deviceId });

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

  const { isCredentialReady, openCredentialDialog } = state;
  const providerPending = state.speechPhase === "saving" || state.speechPhase === "checking";
  const handleTranscriptionModelChange = useCallback(
    async (provider: string) => {
      const requirement = requiredCredentialForTranscriptionModel(provider);
      if (!isCredentialReady(requirement)) return openCredentialDialog(requirement);
      if (provider === "onnx_local" && providerPending) return;
      try {
        await updateSettings(transcriptionSettingsPatch(provider));
      } catch (error) {
        if (error instanceof SpeechConfirmationMissing) return;
        toast({
          title: t("Save failed"),
          description: localizedSettingsError(error, "The requested settings action failed.", locale, t),
          duration: 4000,
        });
      }
    },
    [isCredentialReady, openCredentialDialog, providerPending, updateSettings, locale, t],
  );

  const saveLanguage = useOptimisticSetting(state, state.language, state.setLanguage);
  const handleLanguageChange = (language: string) => saveLanguage(language, { language });

  function refreshMeetingProfiles() {
    // The local final-pass option follows the installed model, even if a
    // download or deletion completed while its WebSocket was disconnected.
    void queryClient.invalidateQueries({ queryKey: ["/api/meeting-profiles"] });
  }

  const saveOnnxSelection = async (model: string, quantization: string) => {
    const modelChanged = model !== onnxModel;
    const precisionChanged = quantization !== onnxQuantization;
    if (state.onnxSelectionPending || !quantization || (!modelChanged && !precisionChanged)) return;
    // Installation status belongs to a model/quantization pair. While saving
    // and refreshing, never offer actions on the previous precision's files.
    state.setOnnxSelectionPending(true);
    setOnnxModel(model);
    setOnnxQuantization(quantization);
    try {
      await updateSettings({
        ...(modelChanged && { onnxModel: model }),
        ...(precisionChanged && { onnxQuantization: quantization }),
      });
      if (precisionChanged) await loadModels("providers", "changed");
      saved(modelChanged ? t("Local model selection updated.") : t("Quantization updated."));
    } catch (e) {
      setOnnxModel(onnxModel);
      setOnnxQuantization(onnxQuantization);
      settingsError(e);
    } finally {
      refreshMeetingProfiles();
      state.setOnnxSelectionPending(false);
    }
  };

  const handleOnnxModelChange = (value: string) => {
    const selected = onnxModels.find((m) => m.id === value);
    if (!selected) return;
    const supported = selected.supportedQuantizations || ["int8", "fp32"];
    return saveOnnxSelection(value, supported.includes(onnxQuantization) ? onnxQuantization : supported[0]);
  };

  const handleOnnxQuantizationChange = (value: string) => {
    if (state.supportedQuantizations.includes(value)) return saveOnnxSelection(onnxModel, value);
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
      await confirmModelAction(
        apiUrl("/api/onnx/download"),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ modelId, quantization: onnxQuantization }),
        },
        2 * 60 * 60_000,
      );
      // The visible status badge already announces readiness. Keep the
      // activation button unobstructed on a small screen.
      const panel = document.getElementById("setting-onnx");
      const bounds = panel?.getBoundingClientRect();
      if (panel?.dataset.modelId !== modelId || !bounds || bounds.bottom <= 0 || bounds.top >= window.innerHeight) {
        toast({
          title: t("Download finished"),
          description: t("Model downloaded successfully."),
          duration: 2000,
        });
      }
    } catch (e) {
      modelActionError(e, t("Download failed"), true);
    } finally {
      onnxModelActionInFlightRef.current.delete(modelId);
      refreshMeetingProfiles();
      await loadModels("providers", "changed");
    }
  };

  const handleOnnxDelete = async (modelId: string) => {
    if (!modelId || onnxModelActionInFlightRef.current.has(modelId)) return;
    onnxModelActionInFlightRef.current.add(modelId);
    state.setOnnxSelectionPending(true);
    try {
      await confirmModelAction(
        apiUrl(`/api/onnx/models/${encodeURIComponent(modelId)}?quantization=${encodeURIComponent(onnxQuantization)}`),
        { method: "DELETE" },
      );
      toast({
        title: t("Deleted"),
        description: t("Model removed from cache."),
        duration: 2000,
      });
    } catch (e) {
      modelActionError(e, t("Delete failed"));
    } finally {
      onnxModelActionInFlightRef.current.delete(modelId);
      refreshMeetingProfiles();
      await loadModels("providers", "changed");
      state.setOnnxSelectionPending(false);
    }
  };

  const handlePostProcessingEngineChange = async (engine: PostProcessingEngine, variant?: LocalPolishingVariant) => {
    if (engine === "local") {
      const selected = localPolishingCatalog?.models.find(
        (model) => model.variant === (variant ?? localPolishingVariant),
      );
      if (!canUseLocalPolishing(selected)) {
        toast({
          title: t("Local model not ready"),
          description: t("Install a local model, then choose Use locally."),
          duration: 3500,
        });
        return;
      }
    }
    try {
      await updateSettings({ postProcessingEngine: engine, ...(variant ? { localPolishingVariant: variant } : {}) });
      if (engine === "local") void loadModels("cleanup", "changed");
      saved(
        engine === "local"
          ? t("Live cleanup now runs on this device.")
          : t("Live cleanup now uses the selected cloud model."),
      );
    } catch (error) {
      if (!(error instanceof CleanupConfirmationMissing)) settingsError(error, t("Cleanup setting unchanged"));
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
      const payload = await confirmModelAction<LocalPolishingOperationResponse>(
        apiUrl(`/api/local-polishing/models/${encodeURIComponent(variant)}/install`),
        { method: "POST" },
      );
      setLocalPolishingCatalog((current) => {
        const model = current?.models.find((item) => item.variant === variant);
        // A broadcast can already have completed the install before the POST returns.
        if (model?.status !== "downloading" || model.operationId) return current;
        return mergeLocalPolishingProgress(current, { ...payload, variant, status: payload.status || "downloading" });
      });
      if (payload.status !== "downloading" && payload.status !== "verifying") return;
      toast({
        title: t("Download started"),
        description: t("The model will stay inactive until you choose Use locally."),
        duration: 3000,
      });
    } catch (error) {
      modelActionError(error, t("Download failed"));
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadModels("cleanup", "changed");
    }
  };

  const handleLocalPolishingCancel = async (operationId: string) => {
    const actionKey = `cancel:${operationId}`;
    if (!operationId || localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    setLocalPolishingCatalog((current) => {
      const model = current?.models.find((item) => item.operationId === operationId);
      return model ? mergeLocalPolishingProgress(current, { ...model, status: "cancelling" }) : current;
    });
    try {
      const payload = await confirmModelAction<LocalPolishingOperationResponse>(
        apiUrl(`/api/local-polishing/model-operations/${encodeURIComponent(operationId)}`),
        { method: "DELETE" },
      );
      toast({
        title: payload.status === "cancelled" ? t("Download canceled") : t("Cancellation requested"),
        duration: 2500,
      });
    } catch (error) {
      modelActionError(error, t("Cancel failed"));
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadModels("cleanup", "changed");
    }
  };

  const handleLocalPolishingUse = (variant: LocalPolishingVariant) =>
    handlePostProcessingEngineChange("local", variant);

  const handleLocalPolishingRemove = async (variant: LocalPolishingVariant) => {
    const actionKey = `remove:${variant}`;
    if (localPolishingActionInFlightRef.current.has(actionKey)) return;
    localPolishingActionInFlightRef.current.add(actionKey);
    try {
      await confirmModelAction(apiUrl(`/api/local-polishing/models/${encodeURIComponent(variant)}`), {
        method: "DELETE",
      });
      toast({ title: t("Local model removed"), duration: 2500 });
    } catch (error) {
      modelActionError(error, t("Delete failed"));
    } finally {
      localPolishingActionInFlightRef.current.delete(actionKey);
      await loadModels("cleanup", "changed");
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

  const handleCustomSummarizationModelUse = customModelHandler(
    customSummarizationModelStore,
    setCustomSummarizationModelInvalid,
    handleSummarizationModelChange,
  );
  const handleCustomPostProcessingModelUse = customModelHandler(
    customPostProcessingModelStore,
    setCustomPostProcessingModelInvalid,
    handlePostProcessingModelChange,
  );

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

  const previewRequest = useRef<AbortController | null>(null);
  const stopSpeakerPreview = useCallback(() => {
    previewRequest.current?.abort();
    previewRequest.current = null;
    const audio = speakerPreviewAudioRef.current;
    if (audio) {
      audio.pause();
      if (audio.src.startsWith("blob:")) URL.revokeObjectURL(audio.src);
      audio.removeAttribute("src");
      audio.load();
      speakerPreviewAudioRef.current = null;
    }
    setPlayingSpeakerProfileId("");
  }, [setPlayingSpeakerProfileId, speakerPreviewAudioRef]);

  useEffect(() => {
    if (state.activeSettingsSection === "meetings") return stopSpeakerPreview;
  }, [state.activeSettingsSection, stopSpeakerPreview]);

  const toggleSpeakerPreview = async (profileId: string) => {
    stopSpeakerPreview();
    if (playingSpeakerProfileId === profileId) return;
    const request = new AbortController();
    const { signal } = request;
    previewRequest.current = request;
    setPlayingSpeakerProfileId(profileId);
    try {
      const refreshed = await speakerProfilesQuery.refetch();
      if (signal.aborted) return;
      const preview = refreshed.data?.items.find((item) => item.id === profileId)?.preview;
      if (!preview) {
        stopSpeakerPreview();
        toast({
          title: t("Voice sample is unavailable"),
          description: t("A reference sample will be saved after this voice is heard again."),
          variant: "destructive",
        });
        return;
      }
      const response = await fetchWithTimeout(apiUrl(preview.url), { credentials: "include", signal }, 10_000);
      if (!response.ok) throw new Error(`Voice sample unavailable (${response.status})`);
      const blob = await response.blob();
      if (signal.aborted) return;
      const audio = new Audio();
      speakerPreviewAudioRef.current = audio;
      audio.src = URL.createObjectURL(blob);
      audio.addEventListener("ended", stopSpeakerPreview, { once: true, signal });
      audio.addEventListener("error", stopSpeakerPreview, { once: true, signal });
      await audio.play();
    } catch {
      if (signal.aborted) return;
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

  const handlePostProcessingEnabledChange = async (enabled: boolean) => {
    const conflict = enabled && shortcutConflict("postProcessingHotkey", savedPostProcessingHotkey);
    if (conflict) {
      toast({ title: t("Cleanup setting unchanged"), description: conflict, variant: "destructive" });
      return;
    }
    try {
      await updateSettings({ postProcessingEnabled: enabled });
      if (await refreshHotkeys(enabled ? "postProcessingHotkey" : undefined)) {
        saved(enabled ? t("Live post-processing enabled.") : t("Live post-processing disabled."));
      }
    } catch (error) {
      if (!(error instanceof CleanupConfirmationMissing)) settingsError(error, t("Cleanup setting unchanged"));
    }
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
    field: ShortcutField,
    value: string,
    setValue: (v: string) => void,
    current: RefObject<ShortcutRecording | null>,
    setRecording: (open: boolean) => void,
    successDescription: string,
  ) => {
    const recording = current.current;
    if (!recording || recording.saving || !value || shortcutConflict(field, value)) return;
    recording.saving = true;
    const session = getBackendSession();
    const ownsDialog = () => !recording.signal.aborted && current.current === recording;
    let persisted = false;
    try {
      const updated = await updateSettings({ [field]: value });
      if (session !== getBackendSession()) return;
      persisted = true;
      // Settings writes are serialized. Record the confirmed binding even
      // when a newer dialog has its own unsaved draft on screen.
      setValue(updated[field] || value);
      if (!ownsDialog()) {
        // A newer dialog may still be waiting for its renderer and never
        // suspend. Rust serializes refresh with capture and skips registration
        // while actually suspended, so it is safe to reconcile the saved key.
        await refreshGlobalHotkey();
        return;
      }
      const wasSuspended = recording.suspended;
      const released = await releaseShortcuts(recording);
      if (session !== getBackendSession()) return;
      // Rust refreshes the bindings when it resumes capture. Only an early
      // save without a confirmed suspend/resume needs its own refresh, even
      // if the user closed the dialog while release was pending.
      const status = wasSuspended && released?.captureSuspended === false ? released : await refreshGlobalHotkey();
      if (!ownsDialog() || session !== getBackendSession()) return;
      const active = field !== "postProcessingHotkey" || (updated.postProcessingEnabled ?? state.postProcessingEnabled);
      if (active && shortcutUnavailable(status, field)) return;
      // Check future assignments against the saved key even when Windows
      // temporarily falls back to another Meeting binding.
      if (
        field === "meetingHotkey" &&
        status?.meetingHotkey &&
        windowsShortcut(status.meetingHotkey) !== windowsShortcut(value)
      ) {
        saved(
          t("The meeting shortcut is unavailable. Windows is using {{shortcut}} instead.", {
            shortcut: hotkeyKeyLabels(status.meetingHotkey, t).join(" + "),
          }),
          5000,
        );
      } else saved(successDescription);
    } catch (e) {
      if (!ownsDialog() || session !== getBackendSession()) return;
      if (persisted) settingsError(e, t("Saved, hotkey refresh failed"), 5000);
      else if (field === "meetingHotkey") settingsError(e, t("Meeting hotkey save failed"), 5000);
      else settingsError(e);
    } finally {
      if (ownsDialog()) setRecording(false);
    }
  };

  const handleSaveHotkey = () =>
    saveHotkeySetting("hotkey", hotkeyDraft, setHotkey, dictationCapture, setIsRecordingHotkey, t("Hotkey updated."));

  const handleSavePostProcessingHotkey = () =>
    saveHotkeySetting(
      "postProcessingHotkey",
      postProcessingHotkeyDraft,
      setPostProcessingHotkey,
      postProcessingCapture,
      setIsRecordingPostProcessingHotkey,
      t("Post-processing hotkey updated."),
    );

  const handleSaveMeetingHotkey = () =>
    saveHotkeySetting(
      "meetingHotkey",
      meetingHotkeyDraft,
      setMeetingHotkey,
      meetingCapture,
      setIsRecordingMeetingHotkey,
      t("Meeting hotkey updated."),
    );

  const saveTranscriptionMode = useOptimisticSetting(
    state,
    state.meetingTranscriptionMode,
    setMeetingTranscriptionMode,
  );
  const selectMeetingTranscriptionMode = async (mode: MeetingTranscriptionMode) => {
    const saved = await saveTranscriptionMode(
      mode,
      { meetingTranscriptionMode: mode },
      t("New meetings will use these choices."),
    );
    if (saved) await queryClient.invalidateQueries({ queryKey: ["/api/meeting-profiles"] });
  };
  const updateMeetingPreferences = async (patch: SettingsUpdatePayload) => {
    try {
      const changesProvider = patch.meetingFinalProvider !== undefined;
      const updated = changesProvider
        ? await saveMeetingProfileSetting(queryClient, () => updateSettings(patch))
        : await updateSettings(patch);
      if (changesProvider && updated.meetingFinalProvider !== patch.meetingFinalProvider) {
        throw new Error(t("The requested settings action failed."));
      }
      if (patch.meetingAnalysisModel !== undefined && updated.meetingAnalysisModel !== patch.meetingAnalysisModel) {
        throw new Error(t("The requested settings action failed."));
      }
      setMeetingFinalProvider(updated.meetingFinalProvider || meetingFinalProvider);
      setMeetingAnalysisModel(updated.meetingAnalysisModel || meetingAnalysisModel);
      setMeetingSmartTurnEnabled(updated.meetingSmartTurnEnabled !== false);
      setMeetingAutoAnalyze(updated.meetingAutoAnalyze !== false);
      setMeetingAecEnabled(updated.meetingAecEnabled !== false);
      setMeetingAudioRetentionDays(updated.meetingAudioRetentionDays ?? meetingAudioRetentionDays);
      setSpeakerDiarizationFallbackEnabled(updated.speakerDiarizationFallbackEnabled !== false);
      if (!changesProvider) await queryClient.invalidateQueries({ queryKey: ["/api/meeting-profiles"] });
      toast({
        title: t("Meeting settings saved"),
        description: t("New meetings will use these choices."),
        duration: 2200,
      });
    } catch (error: any) {
      settingsError(error, t("Meeting settings could not be saved"), 5000);
    }
  };

  const handleMeetingAnalysisModelChange = async (value: string) => {
    const requirement = requiredCredentialForLanguageModel(value);
    if (!state.isCredentialReady(requirement)) {
      state.openCredentialDialog(requirement);
      return;
    }
    state.setCustomMeetingAnalysisModelInvalid(false);
    await updateMeetingPreferences({ meetingAnalysisModel: value });
  };
  const handleCustomMeetingAnalysisModelUse = customModelHandler(
    state.customMeetingAnalysisModelStore,
    state.setCustomMeetingAnalysisModelInvalid,
    handleMeetingAnalysisModelChange,
  );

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
    if (state.activeSettingsSection !== "meetings" || !state.settingsLoaded || state.settingsError) return;
    void refreshDiarizationComponent().catch(() => setDiarizationComponent(null));
  }, [
    refreshDiarizationComponent,
    setDiarizationComponent,
    state.activeSettingsSection,
    state.settingsLoaded,
    state.settingsError,
  ]);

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

  const saveOverlayStyle = useOptimisticSetting(state, state.overlayVisualizerStyle, state.setOverlayVisualizerStyle);
  const handleOverlayVisualizerStyleChange = (value: string) => {
    const style = normalizeOverlayVisualizerStyle(value);
    if (value && style !== state.overlayVisualizerStyle)
      void saveOverlayStyle(style, { overlayVisualizerStyle: style });
  };

  const saveBarCount = useOptimisticSetting(state, state.visualizerBarCount, state.setVisualizerBarCount);
  const handleVisualizerBarCountChange = (count: number) => {
    if (count !== state.visualizerBarCount) void saveBarCount(count, { visualizerBarCount: count });
  };

  const handleDiagnosticLoggingChange = async (enabled?: boolean) => {
    if (diagnosticLogging.saving || enabled === diagnosticLogging.enabled) return;
    const session = getBackendSession();
    if (session.blocked) return;
    try {
      if (enabled === undefined) await verifyDiagnosticLogging();
      else await updateSettings({ diagnosticLoggingEnabled: enabled });
    } catch (error) {
      if (session === getBackendSession() && !(error instanceof LoggingConfirmationMissing)) settingsError(error);
    }
  };

  const handleAutostartChange = async (enabled: boolean) => {
    const session = getBackendSession();
    if (session.blocked) return;
    const previous = { enabled: state.autostartEnabled, available: state.autostartAvailable };
    setAutostartEnabled(enabled);
    try {
      const update = setDesktopAutostartEnabled(enabled);
      trackBootstrapAutostart(update, previous);
      const autostart = await update;
      if (session !== getBackendSession()) return;
      setAutostartEnabled(autostart.enabled);
      setAutostartAvailable(autostart.available);

      saved(autostart.enabled ? t("Autostart enabled") : t("Autostart disabled"));
    } catch (e) {
      if (session !== getBackendSession()) return;
      setAutostartEnabled(previous.enabled);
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
        title:
          status.phase === "error"
            ? t("Update check failed")
            : status.available
              ? t("Update available")
              : t("Update check finished"),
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
    setDesktopUpdateProgress(null);
    try {
      const status = await installDesktopUpdate((progress) => {
        setDesktopUpdateProgress(progress);
      });
      setDesktopUpdate(status);
    } catch (e) {
      const message = desktopUpdateInstallErrorMessage(e);
      setDesktopUpdate((prev) => ({
        ...prev,
        phase: prev.available ? "available" : "error",
        message,
        messageValues: undefined,
      }));
      toast({
        title: t("Update failed"),
        description: t(message),
        duration: 5000,
      });
    } finally {
      setIsInstallingDesktopUpdate(false);
      setDesktopUpdateProgress(null);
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
    hotkeyDraft,
    hotkeyConflict: isRecordingHotkey ? shortcutConflict("hotkey", hotkeyDraft) : "",
    postProcessingHotkeyDraft,
    postProcessingHotkeyConflict: isRecordingPostProcessingHotkey
      ? shortcutConflict("postProcessingHotkey", postProcessingHotkeyDraft)
      : "",
    meetingHotkeyDraft,
    meetingHotkeyConflict: isRecordingMeetingHotkey ? shortcutConflict("meetingHotkey", meetingHotkeyDraft) : "",
    setIsRecordingHotkey: changeDictationCapture,
    setIsRecordingPostProcessingHotkey: changePostProcessingCapture,
    setIsRecordingMeetingHotkey: changeMeetingCapture,
    handleSaveApiKey,
    handleMicDeviceSelectFromDropdown,
    handleSetFavoriteMic,
    providerPending,
    handleTranscriptionModelChange,
    handleLanguageChange,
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
    toggleSpeakerPreview,
    handleDeleteVoiceprintLibrary,
    handlePostProcessingEnabledChange,
    handleRemoteDesktopHotkeysChange,
    handleSaveHotkey,
    handleSavePostProcessingHotkey,
    handleSaveMeetingHotkey,
    handleMeetingAnalysisModelChange,
    handleCustomMeetingAnalysisModelUse,
    updateMeetingPreferences,
    selectMeetingTranscriptionMode,
    installDiarizationComponent,
    handleRecordingModeChange,
    handleCustomVocabBlur,
    handleSummarizationPromptBlur,
    handleOverlayVisualizerStyleChange,
    handleVisualizerBarCountChange,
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
