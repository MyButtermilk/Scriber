import { AlertTriangle, Mic, Shield } from "lucide-react";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { SuccessCheckIcon } from "@/components/ui/transition-state";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Progress } from "@/components/ui/progress";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { cn } from "@/lib/utils";
import { DEFAULT_VOICE_ENROLLMENT_DEVICE, localizedSettingsError } from "./settings-catalog";
import type { SettingsController } from "./useSettingsController";

export function SettingsDialogs({ ctrl }: { ctrl: SettingsController }) {
  const {
    t,
    locale,
    formatNumber,
    outlookQuery,
    speakerProfilePendingDelete,
    setSpeakerProfilePendingDelete,
    voiceLibraryDeleteOpen,
    setVoiceLibraryDeleteOpen,
    outlookDisconnectOpen,
    setOutlookDisconnectOpen,
    voiceLibraryDeletePending,
    voiceEnrollmentOpen,
    voiceEnrollmentName,
    setVoiceEnrollmentName,
    voiceEnrollmentDevice,
    setVoiceEnrollmentDevice,
    voiceEnrollmentProgress,
    voiceEnrollmentStage,
    voiceEnrollmentResult,
    voiceEnrollmentDevicesQuery,
    speakerProfileMutation,
    voiceEnrollmentMutation,
    outlookMutation,
    handleVoiceEnrollmentOpenChange,
    handleDeleteVoiceprintLibrary,
  } = ctrl;

  return (
    <>
      <Dialog open={voiceEnrollmentOpen} onOpenChange={handleVoiceEnrollmentOpenChange}>
        <DialogContent
          className={cn(
            "max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] overflow-y-auto sm:max-w-[520px]",
            voiceEnrollmentMutation.isPending &&
              "[&>button:last-child]:pointer-events-none [&>button:last-child]:opacity-30",
          )}
          onEscapeKeyDown={(event) => {
            if (voiceEnrollmentMutation.isPending) event.preventDefault();
          }}
          onInteractOutside={(event) => {
            if (voiceEnrollmentMutation.isPending) event.preventDefault();
          }}
        >
          <DialogHeader>
            <DialogTitle>{t("Teach Scriber a voice")}</DialogTitle>
            <DialogDescription>
              {t("Record one short sample so Scriber can show this person's name in future meeting transcripts.")}
            </DialogDescription>
          </DialogHeader>

          {voiceEnrollmentStage === "success" && voiceEnrollmentResult ? (
            <div className="space-y-4" aria-live="polite">
              <div className="flex items-start gap-3 rounded-lg border border-emerald-500/35 bg-emerald-50 px-3 py-3 dark:bg-emerald-950/25">
                <span className="grid h-9 w-9 shrink-0 place-items-center rounded-lg bg-emerald-600 text-white dark:bg-emerald-500 dark:text-slate-950">
                  <SuccessCheckIcon className="h-5 w-5" />
                </span>
                <div className="min-w-0">
                  <p className="text-sm font-semibold text-emerald-950 dark:text-emerald-100">
                    {voiceEnrollmentResult.profile.displayName} {t("is ready")}
                  </p>
                  <p className="mt-1 text-xs leading-5 text-emerald-900/80 dark:text-emerald-100/80">
                    {t(
                      "Scriber can now match this voice in future meetings. You can rename or delete it from the list at any time.",
                    )}
                  </p>
                </div>
              </div>
              <div className="flex items-start gap-2.5 rounded-lg bg-slate-50 px-3 py-2.5 text-xs leading-5 text-slate-600 dark:bg-slate-900/60 dark:text-slate-300">
                <Shield className="mt-0.5 h-4 w-4 shrink-0 text-blue-600 dark:text-blue-300" aria-hidden="true" />
                <p>{t("A short reference clip was saved locally so you can verify the name. Nothing was uploaded.")}</p>
              </div>
              <div className="flex justify-end">
                <Button type="button" onClick={() => handleVoiceEnrollmentOpenChange(false)}>
                  {t("Done")}
                </Button>
              </div>
            </div>
          ) : (
            <div className="space-y-4">
              <div className="grid gap-2">
                <Label htmlFor="voice-enrollment-name">{t("Person's name")}</Label>
                <Input
                  id="voice-enrollment-name"
                  autoFocus
                  maxLength={120}
                  value={voiceEnrollmentName}
                  disabled={voiceEnrollmentMutation.isPending}
                  onChange={(event) => setVoiceEnrollmentName(event.target.value)}
                  placeholder={t("For example, Alex")}
                  aria-describedby="voice-enrollment-name-help"
                />
                <p id="voice-enrollment-name-help" className="text-[11px] leading-4 text-muted-foreground">
                  {t("This name appears beside matching transcript segments.")}
                </p>
              </div>

              <div className="grid gap-2">
                <Label htmlFor="voice-enrollment-microphone">{t("Microphone")}</Label>
                <Select
                  value={voiceEnrollmentDevice}
                  disabled={voiceEnrollmentMutation.isPending}
                  onValueChange={setVoiceEnrollmentDevice}
                >
                  <SelectTrigger
                    id="voice-enrollment-microphone"
                    className="w-full"
                    aria-describedby="voice-enrollment-microphone-help"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={DEFAULT_VOICE_ENROLLMENT_DEVICE}>{t("Windows default microphone")}</SelectItem>
                    {voiceEnrollmentDevicesQuery.data?.capture.map((endpoint) => (
                      <SelectItem key={endpoint.endpointIdHash} value={endpoint.endpointIdHash}>
                        {endpoint.friendlyName}
                        {endpoint.isDefault ? t(" (currently default)") : ""}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <div
                  id="voice-enrollment-microphone-help"
                  className="min-h-4 text-[11px] leading-4 text-muted-foreground"
                >
                  {voiceEnrollmentDevicesQuery.isLoading ? (
                    <WavePhysicsLoader size="inline" label={t("Looking for microphones")} />
                  ) : voiceEnrollmentDevicesQuery.isError ? (
                    <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-amber-700 dark:text-amber-300">
                      {t("Microphone choices could not be loaded. Windows default can still be used.")}
                      <button
                        type="button"
                        className="font-semibold underline underline-offset-2"
                        onClick={() => void voiceEnrollmentDevicesQuery.refetch()}
                      >
                        {t("Try again")}
                      </button>
                    </span>
                  ) : voiceEnrollmentDevicesQuery.data?.available ? (
                    t(
                      voiceEnrollmentDevicesQuery.data.capture.length === 1
                        ? "{{count}} microphone choice found."
                        : "{{count}} microphone choices found.",
                      { count: formatNumber(voiceEnrollmentDevicesQuery.data.capture.length) },
                    )
                  ) : (
                    t("Windows default will be used.")
                  )}
                </div>
              </div>

              {voiceEnrollmentMutation.isPending && (
                <div
                  className="rounded-lg border border-blue-500/30 bg-blue-50 px-3 py-3 dark:bg-blue-950/25"
                  aria-live="polite"
                >
                  <div className="flex items-start gap-3">
                    <Mic className="mt-0.5 h-5 w-5 shrink-0 text-blue-700 dark:text-blue-300" aria-hidden="true" />
                    <div className="min-w-0 flex-1">
                      <p className="text-sm font-semibold text-blue-950 dark:text-blue-100">
                        {voiceEnrollmentStage === "preparing"
                          ? t("Starting the microphone")
                          : voiceEnrollmentStage === "processing"
                            ? t("Creating the voice profile")
                            : t("Listening to {{name}}", { name: voiceEnrollmentName.trim() })}
                      </p>
                      <p className="mt-1 text-xs leading-5 text-blue-900/80 dark:text-blue-100/80">
                        {voiceEnrollmentStage === "processing"
                          ? t("Scriber is finishing the sample on this device. Keep the app open.")
                          : t("Speak naturally in a quiet room until the recording finishes. Keep Scriber open.")}
                      </p>
                      <Progress
                        value={voiceEnrollmentProgress}
                        className="mt-3 h-1.5"
                        aria-label={t("Voice sample progress")}
                      />
                    </div>
                  </div>
                </div>
              )}

              {voiceEnrollmentStage === "error" && (
                <div
                  className="flex items-start gap-2.5 rounded-lg border border-amber-500/35 bg-amber-50 px-3 py-2.5 text-xs leading-5 text-amber-900 dark:bg-amber-950/30 dark:text-amber-100"
                  role="alert"
                >
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
                  <div>
                    <p className="font-semibold">{t("The voice sample was not saved.")}</p>
                    <p className="mt-0.5">
                      {localizedSettingsError(
                        voiceEnrollmentMutation.error,
                        "Check the microphone and try again.",
                        locale,
                        t,
                      )}
                    </p>
                  </div>
                </div>
              )}

              {!voiceEnrollmentMutation.isPending && (
                <div className="flex items-start gap-2.5 rounded-lg bg-slate-50 px-3 py-2.5 text-xs leading-5 text-slate-600 dark:bg-slate-900/60 dark:text-slate-300">
                  <Shield className="mt-0.5 h-4 w-4 shrink-0 text-blue-600 dark:text-blue-300" aria-hidden="true" />
                  <p>
                    {t(
                      "Scriber listens for about 8 seconds and keeps a short local reference clip so you can verify the saved name. Nothing is uploaded.",
                    )}
                  </p>
                </div>
              )}

              <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
                <Button
                  type="button"
                  variant="ghost"
                  disabled={voiceEnrollmentMutation.isPending}
                  onClick={() => handleVoiceEnrollmentOpenChange(false)}
                >
                  {t("Cancel")}
                </Button>
                <Button
                  type="button"
                  className="whitespace-nowrap active:scale-[0.98]"
                  disabled={!voiceEnrollmentName.trim() || voiceEnrollmentMutation.isPending}
                  onClick={() => voiceEnrollmentMutation.mutate()}
                >
                  {voiceEnrollmentMutation.isPending ? (
                    <WavePhysicsLoader className="mr-2" size="inline" />
                  ) : (
                    <Mic className="mr-2 h-4 w-4" />
                  )}
                  {voiceEnrollmentMutation.isPending
                    ? voiceEnrollmentStage === "processing"
                      ? t("Saving voice")
                      : t("Recording voice")
                    : voiceEnrollmentStage === "error"
                      ? t("Try sample again")
                      : t("Record 8-second sample")}
                </Button>
              </div>
            </div>
          )}
        </DialogContent>
      </Dialog>
      <AlertDialog
        open={Boolean(speakerProfilePendingDelete)}
        onOpenChange={(open) => {
          if (!open) setSpeakerProfilePendingDelete(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Delete this saved speaker?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {speakerProfilePendingDelete?.name || t("This speaker")}{" "}
              {t("will no longer be recognized automatically in future meetings. Existing transcripts stay intact.")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t("Cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={speakerProfileMutation.isPending}
              onClick={(event) => {
                event.preventDefault();
                if (speakerProfilePendingDelete)
                  speakerProfileMutation.mutate({ action: "delete", id: speakerProfilePendingDelete.id });
              }}
            >
              {t("Delete speaker")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AlertDialog
        open={outlookDisconnectOpen}
        onOpenChange={(open) => {
          if (!outlookMutation.isPending) setOutlookDisconnectOpen(open);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Disconnect Outlook?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "Scriber will remove the protected Microsoft sign-in and its locally synchronized calendar entries. Existing meetings, transcripts, and exports stay available. You can connect this or another Microsoft account again later.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {outlookQuery.data?.account && (
            <div className="rounded-lg border border-border/70 bg-muted/35 px-3 py-2.5 text-sm">
              <p className="font-medium">{outlookQuery.data.account.name || outlookQuery.data.account.address}</p>
              <p className="mt-0.5 text-xs text-muted-foreground">{outlookQuery.data.account.address}</p>
            </div>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={outlookMutation.isPending}>{t("Keep connected")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={outlookMutation.isPending}
              onClick={(event) => {
                event.preventDefault();
                outlookMutation.mutate("disconnect");
              }}
            >
              {outlookMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
              {t("Disconnect Outlook")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      <AlertDialog
        open={voiceLibraryDeleteOpen}
        onOpenChange={(open) => {
          if (!voiceLibraryDeletePending) setVoiceLibraryDeleteOpen(open);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("Delete all saved voice data?")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t(
                "This removes every saved speaker and the local voice-recognition download, then turns off future recognition. Existing meetings and transcripts remain available.",
              )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={voiceLibraryDeletePending}>{t("Cancel")}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={voiceLibraryDeletePending}
              onClick={(event) => {
                event.preventDefault();
                void handleDeleteVoiceprintLibrary();
              }}
            >
              {voiceLibraryDeletePending && <WavePhysicsLoader className="mr-2" size="inline" />}
              {t("Delete voice data")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
