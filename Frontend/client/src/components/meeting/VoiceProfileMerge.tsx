import { useState } from "react";
import { useIsMutating, useMutation, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, GitMerge } from "lucide-react";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { toast } from "@/hooks/use-toast";
import { useI18n } from "@/i18n";
import { apiJson } from "@/lib/api-json";
import { refreshAllMeetingSpeakerIdentityCaches } from "@/lib/meeting-cache";
import {
  canonicalMeetingSpeakerMergeSelection,
  type MeetingSpeakerMergeOption,
} from "@/lib/meeting-speaker-assignments";

type Pair = { targetProfileId: string; sourceProfileId: string };

function optionLabel(option: MeetingSpeakerMergeOption) {
  return option.speakerLabel && option.speakerLabel !== option.displayName
    ? `${option.displayName} · ${option.speakerLabel}`
    : option.displayName;
}

const profiles = ["/api/meetings/speaker-profiles"];
export function VoiceProfileMerge({ options }: { options: readonly MeetingSpeakerMergeOption[] }) {
  const { t } = useI18n();
  const client = useQueryClient();
  const busy = useIsMutating({ mutationKey: profiles }) > 0;
  const [expanded, setExpanded] = useState(false);
  const [keep, setKeep] = useState("");
  const [duplicate, setDuplicate] = useState("");
  const [review, setReview] = useState(false);
  const requested = options.find((o) => o.profileId === keep);
  const other = options.find((o) => o.profileId === duplicate && o.profileId !== keep);
  const { target, source, directionChanged } = canonicalMeetingSpeakerMergeSelection(requested ?? null, other ?? null);
  const merge = useMutation({
    mutationKey: [...profiles, "merge"],
    mutationFn: (pair: Pair) =>
      apiJson<{ targetProfileId: string }>("POST", "/api/meetings/speaker-profiles/merge", pair),
    onSuccess: async ({ targetProfileId }) => {
      setReview(false);
      setKeep(targetProfileId);
      setDuplicate("");
      toast({ title: t("Duplicate speakers merged") });
      await refreshAllMeetingSpeakerIdentityCaches(client);
    },
  });
  if (options.length < 2) return null;
  return (
    <details className="meeting-merge-voices" onToggle={(event) => setExpanded(event.currentTarget.open)}>
      <summary>
        <GitMerge aria-hidden="true" size={16} />
        {t("Merge duplicate speaker identities")}
        <ChevronDown aria-hidden="true" size={15} />
      </summary>
      {expanded && (
        <>
          <p className="mt-1 text-xs text-muted-foreground">
            {t(
              "Choose two profiles for the same person. Scriber permanently combines their voice samples and future matches.",
            )}
          </p>
          <div className="meeting-merge-fields">
            <label>
              {t("Speaker identity to keep")}
              <select
                value={requested?.profileId ?? ""}
                disabled={busy}
                onChange={(event) => {
                  setKeep(event.currentTarget.value);
                  if (event.currentTarget.value === duplicate) setDuplicate("");
                }}
              >
                <option value="">{t("Keep speaker…")}</option>
                {options.map((o) => (
                  <option key={o.profileId} value={o.profileId}>
                    {optionLabel(o)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              {t("Duplicate speaker identity to merge")}
              <select
                value={other?.profileId ?? ""}
                disabled={busy}
                onChange={(event) => setDuplicate(event.currentTarget.value)}
              >
                <option value="">{t("Merge duplicate…")}</option>
                {options
                  .filter((o) => o.profileId !== keep)
                  .map((o) => (
                    <option key={o.profileId} value={o.profileId}>
                      {optionLabel(o)}
                    </option>
                  ))}
              </select>
            </label>
          </div>
          <AlertDialog
            open={review}
            onOpenChange={(open) => {
              if (merge.isPending) return;
              if (open) merge.reset();
              setReview(open);
            }}
          >
            <AlertDialogTrigger asChild>
              <Button type="button" className="mt-3" size="sm" variant="outline" disabled={!target || !source || busy}>
                {t("Merge speakers")}
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>{t("Merge these speaker identities permanently?")}</AlertDialogTitle>
                <AlertDialogDescription asChild>
                  <div className="space-y-2 [overflow-wrap:anywhere]">
                    {target && source ? (
                      <>
                        <dl className="space-y-2 py-1">
                          <div>
                            <dt className="text-xs">{t("Speaker identity to keep")}</dt>
                            <dd className="font-semibold text-primary">
                              <bdi>{optionLabel(target)}</bdi>
                            </dd>
                          </div>
                          <div>
                            <dt className="text-xs">{t("Duplicate speaker identity to merge")}</dt>
                            <dd className="font-medium text-foreground">
                              <bdi>{optionLabel(source)}</bdi>
                            </dd>
                          </div>
                        </dl>
                        {directionChanged && <p>{t("The profiles changed order to keep the only saved name.")}</p>}
                        <p>
                          {t(
                            "Future voice matches and both sets of samples will belong to the kept profile. This cannot be undone automatically.",
                          )}
                        </p>
                      </>
                    ) : (
                      t("Choose two speaker identities to merge.")
                    )}
                  </div>
                </AlertDialogDescription>
              </AlertDialogHeader>
              {merge.isError && (
                <p role="alert" className="text-sm text-destructive">
                  {t("The speaker identities could not be merged.")}
                </p>
              )}
              <AlertDialogFooter>
                <AlertDialogCancel disabled={merge.isPending}>{t("Cancel")}</AlertDialogCancel>
                <AlertDialogAction
                  disabled={!target || !source || busy}
                  onClick={(event) => {
                    event.preventDefault();
                    if (!target || !source || client.isMutating({ mutationKey: profiles })) return;
                    merge.mutate({ targetProfileId: target.profileId, sourceProfileId: source.profileId });
                  }}
                >
                  {merge.isPending && <WavePhysicsLoader size="inline" />}
                  {t("Merge permanently")}
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        </>
      )}
    </details>
  );
}
