import { ChevronDown, ChevronRight, NotebookPen, Sparkles } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { MeetingNotesEditor } from "./MeetingNotesEditor";
import { formatOffset, processingComponentLabel, processingComponentModeLabel } from "./meeting-helpers";
import type { MeetingsController } from "./useMeetingsController";

export function MeetingDetailSidebar({ ctrl }: { ctrl: MeetingsController }) {
  const {
    t,
    formatNumber,
    workspaceView,
    setWorkspaceView,
    webhookUrl,
    setWebhookUrl,
    webhookSecret,
    setWebhookSecret,
    webhookConfirmed,
    setWebhookConfirmed,
    webhookPreview,
    setWebhookPreview,
    deliveriesQuery,
    detail,
    webhookPreviewMutation,
    webhookDeliveryMutation,
    noteAutosave,
    detailLiveModel,
    technicalAnalysisModel,
    analysis,
    aecMetrics,
  } = ctrl;

  if (!detail) return null;
  return (
                <aside className="border-t border-border/60 bg-muted/35 px-5 py-5 xl:border-l xl:border-t-0">
                  {workspaceView === "transcript" && Boolean(analysis?.executiveSummary) && (
                    <section className="mb-5 border-b border-border/60 pb-5">
                      <p className="text-ui-micro font-semibold uppercase tracking-[0.16em] text-primary">
                        {t("Meeting brief")}
                      </p>
                      <h3 className="mt-1.5 font-heading text-lg font-semibold tracking-[-0.025em]">
                        {t("What matters now")}
                      </h3>
                      <p className="mt-2 text-pretty text-sm leading-6 text-foreground/80">
                        {String(analysis?.executiveSummary ?? "")}
                      </p>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        className="mt-2 h-8 -ml-2 px-2 text-xs active:scale-[0.97]"
                        onClick={() => setWorkspaceView("overview")}
                      >
                        {t("Open full brief")}
                        <ChevronRight className="ml-1.5 h-3.5 w-3.5" />
                      </Button>
                    </section>
                  )}
                  <div className="flex items-center gap-2">
                    <NotebookPen className="h-4 w-4 text-muted-foreground" />
                    <h3 className="text-sm font-semibold">{t("Live notes")}</h3>
                  </div>
                  <MeetingNotesEditor autosave={noteAutosave} />
                  <div className="mt-5 space-y-2">
                    {detail.notes.length === 0 && (
                      <p className="text-xs leading-5 text-muted-foreground">
                        {t("Notes are timestamped and retained with this meeting.")}
                      </p>
                    )}
                    {detail.notes
                      .filter((savedNote) => savedNote.id !== "workspace")
                      .map((savedNote) => (
                        <div key={savedNote.id} className="rounded-xl bg-muted/60 px-3 py-2.5">
                          <p className="text-xs font-medium text-primary">{formatOffset(savedNote.atMs)}</p>
                          <p className="mt-1 text-sm leading-5">{savedNote.body}</p>
                        </div>
                      ))}
                  </div>
                  <details className="group mt-5 rounded-xl border border-border/60 bg-background/35">
                    <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-3 py-2.5 text-xs font-semibold marker:content-none">
                      <span>{t("Technical details")}</span>
                      <ChevronDown className="h-3.5 w-3.5 text-muted-foreground group-open:rotate-180 motion-reduce:transform-none" />
                    </summary>
                    <div className="border-t border-border/60 p-3">
                      <div className="flex items-center gap-2">
                        <Sparkles className="h-4 w-4 text-primary" />
                        <h3 className="text-xs font-semibold">{t("Models used")}</h3>
                      </div>
                      <dl className="mt-3 space-y-2 text-[11px]">
                        <div className="flex items-start justify-between gap-3">
                          <dt className="text-muted-foreground">{t("Live transcript")}</dt>
                          <dd className="text-right font-mono">
                            {detail.origin === "imported"
                              ? t("Not used (imported)")
                              : detail.transcriptionMode === "final_only"
                                ? t("Not used (transcript after meeting)")
                                : detailLiveModel || detail.liveProvider}
                          </dd>
                        </div>
                        <div className="flex items-start justify-between gap-3">
                          <dt className="text-muted-foreground">{t("Final transcript")}</dt>
                          <dd className="text-right font-mono">{detail.finalRoute?.model || detail.finalProvider}</dd>
                        </div>
                        <div className="flex items-start justify-between gap-3">
                          <dt className="text-muted-foreground">{t("Summary and actions")}</dt>
                          <dd className="break-all text-right font-mono">{technicalAnalysisModel}</dd>
                        </div>
                        {(
                          [
                            ["Speaker separation", detail.processingComponents?.diarization],
                            ["Voice activity detection", detail.processingComponents?.vad],
                            ["Turn detection", detail.processingComponents?.turnDetection],
                          ] as const
                        ).map(([label, component]) => (
                          <div
                            key={label}
                            className="flex items-start justify-between gap-3 border-t border-border/45 pt-2"
                          >
                            <dt className="text-muted-foreground">{t(label)}</dt>
                            <dd className="max-w-[58%] text-right">
                              <span className="block font-mono">{processingComponentLabel(component, t)}</span>
                              {processingComponentModeLabel(component, t, formatNumber) && (
                                <span className="mt-0.5 block text-ui-micro text-muted-foreground">
                                  {processingComponentModeLabel(component, t, formatNumber)}
                                </span>
                              )}
                            </dd>
                          </div>
                        ))}
                      </dl>
                      {detail.state === "ready" && aecMetrics && (
                        <div className="mt-4 border-t border-border/60 pt-3">
                          <div className="flex items-center justify-between gap-3">
                            <span className="text-xs font-medium">{t("Render-active attenuation")}</span>
                            <span
                              className={`font-mono text-sm font-semibold tabular-nums ${typeof aecMetrics.echoReductionDb === "number" && aecMetrics.echoReductionDb > 0 ? "text-emerald-600 dark:text-emerald-300" : "text-muted-foreground"}`}
                            >
                              {typeof aecMetrics.echoReductionDb === "number"
                                ? `${formatNumber(aecMetrics.echoReductionDb, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} dB`
                                : t("Not measured")}
                            </span>
                          </div>
                          <p className="mt-1 text-[11px] leading-4 text-muted-foreground">
                            {t(
                              "Raw-to-clean microphone energy while system audio was active · {{seconds}}s measured.",
                              { seconds: formatNumber(Math.round((aecMetrics.renderActiveDurationMs ?? 0) / 1000)) },
                            )}
                          </p>
                        </div>
                      )}
                    </div>
                  </details>
                  {detail.state === "ready" && (
                    <details className="group mt-6 border-t border-border/60 pt-3">
                      <summary className="flex cursor-pointer list-none items-center justify-between gap-3 py-2 text-sm font-semibold marker:content-none">
                        <span>{t("Delivery & integrations")}</span>
                        <ChevronDown className="h-4 w-4 text-muted-foreground group-open:rotate-180 motion-reduce:transform-none" />
                      </summary>
                      <div className="pt-2">
                        <p className="text-xs leading-5 text-muted-foreground">
                          {t("HTTPS only. Redirects are blocked, and the signing secret is never stored.")}
                        </p>
                        <div className="mt-3 space-y-2">
                          <div>
                            <label htmlFor="meeting-webhook-url" className="text-xs text-muted-foreground">
                              {t("Destination URL")}
                            </label>
                            <Input
                              id="meeting-webhook-url"
                              value={webhookUrl}
                              onChange={(event) => {
                                setWebhookUrl(event.target.value);
                                setWebhookPreview(null);
                                setWebhookConfirmed(false);
                              }}
                              placeholder="https://automation.example/meeting"
                              className="mt-1 h-9 text-xs"
                            />
                          </div>
                          <div>
                            <label htmlFor="meeting-webhook-secret" className="text-xs text-muted-foreground">
                              {t("Optional HMAC secret")}
                            </label>
                            <Input
                              id="meeting-webhook-secret"
                              type="password"
                              autoComplete="off"
                              value={webhookSecret}
                              onChange={(event) => setWebhookSecret(event.target.value)}
                              className="mt-1 h-9 text-xs"
                            />
                          </div>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={!webhookUrl.trim() || webhookPreviewMutation.isPending}
                            onClick={() => webhookPreviewMutation.mutate({ id: detail.id, url: webhookUrl.trim() })}
                          >
                            {webhookPreviewMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
                            {t("Preview payload")}
                          </Button>
                        </div>
                        {webhookPreview && (
                          <div className="mt-3 rounded-xl border border-border/70 bg-muted/35 p-3 text-xs">
                            <p className="font-medium">{webhookPreview.payload.event || "meeting.ready"}</p>
                            <p className="mt-1 break-all text-muted-foreground">{webhookPreview.target}</p>
                            <dl className="mt-3 grid grid-cols-3 gap-2">
                              <div>
                                <dt className="text-muted-foreground">{t("Size")}</dt>
                                <dd className="mt-0.5 font-medium">{formatNumber(webhookPreview.byteSize)} B</dd>
                              </div>
                              <div>
                                <dt className="text-muted-foreground">{t("Segments")}</dt>
                                <dd className="mt-0.5 font-medium">
                                  {formatNumber(webhookPreview.payload.segments?.length ?? 0)}
                                </dd>
                              </div>
                              <div>
                                <dt className="text-muted-foreground">{t("Notes")}</dt>
                                <dd className="mt-0.5 font-medium">
                                  {formatNumber(webhookPreview.payload.notes?.length ?? 0)}
                                </dd>
                              </div>
                            </dl>
                            <label className="mt-3 flex cursor-pointer items-start gap-2">
                              <input
                                type="checkbox"
                                checked={webhookConfirmed}
                                onChange={(event) => setWebhookConfirmed(event.target.checked)}
                                className="mt-0.5 h-4 w-4 accent-primary"
                              />
                              <span>{t("I reviewed this target and payload.")}</span>
                            </label>
                            <Button
                              type="button"
                              size="sm"
                              className="mt-3"
                              disabled={!webhookConfirmed || !webhookPreview || webhookDeliveryMutation.isPending}
                              onClick={() =>
                                webhookPreview &&
                                webhookDeliveryMutation.mutate({
                                  id: detail.id,
                                  url: webhookUrl,
                                  secret: webhookSecret,
                                  previewHash: webhookPreview.previewHash,
                                  confirmed: webhookConfirmed,
                                })
                              }
                            >
                              {webhookDeliveryMutation.isPending && (
                                <WavePhysicsLoader className="mr-2" size="inline" />
                              )}
                              {t("Send webhook")}
                            </Button>
                          </div>
                        )}
                        {(deliveriesQuery.data?.items.length ?? 0) > 0 && (
                          <div className="mt-3 space-y-2">
                            {deliveriesQuery.data?.items.slice(0, 3).map((delivery) => (
                              <div key={delivery.id} className="rounded-lg bg-muted/45 px-3 py-2 text-xs">
                                <div className="flex items-center justify-between gap-2">
                                  <span className="truncate text-muted-foreground">{delivery.target}</span>
                                  <Badge variant="outline">{t(delivery.status)}</Badge>
                                </div>
                                <p className="mt-1 text-muted-foreground">
                                  {t(delivery.attemptCount === 1 ? "{{count}} attempt" : "{{count}} attempts", {
                                    count: formatNumber(delivery.attemptCount),
                                  })}
                                </p>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    </details>
                  )}
                </aside>
  );
}
