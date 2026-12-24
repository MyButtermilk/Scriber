import type { ReactNode } from "react";
import { AlertTriangle, Check, ListTodo } from "lucide-react";
import { Button } from "@/components/ui/button";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { ActionItems, EvidenceList } from "./MeetingWorkspaceWidgets";
import type { MeetingsController } from "./useMeetingsController";

/** Everything a reader needs from the meeting, without its empty parts. */
export function MeetingBrief({ ctrl }: { ctrl: MeetingsController }) {
  const { t, detail, analysis, analysisMutation, actionItemMutation } = ctrl;
  if (!detail || !analysis) return null;
  const evidence = { segmentStarts: ctrl.segmentStarts, onCitation: ctrl.seekCitation };
  const list = (value: unknown) => (Array.isArray(value) ? value : []);
  const decisions = list(analysis.decisions);
  const open = [...list(analysis.risks), ...list(analysis.openQuestions)];
  const actions = detail.actionItems ?? [];
  return (
    <>
      <div className="meeting-brief-heading">
        <h3 className="font-heading">{t("Meeting brief")}</h3>
        {detail.state === "ready" && (
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={analysisMutation.isPending || !ctrl.hasCanonicalTranscript}
            onClick={ctrl.generateAnalysis}
          >
            {analysisMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
            {t("Regenerate")}
          </Button>
        )}
      </div>
      <p className="meetings-summary">
        {analysis.executiveSummary ? String(analysis.executiveSummary) : t("No summary was produced.")}
      </p>
      {decisions.length > 0 && (
        <BriefPart icon={<Check aria-hidden="true" />} title={t("Decisions")}>
          <EvidenceList items={decisions} {...evidence} />
        </BriefPart>
      )}
      {actions.length > 0 && (
        <BriefPart icon={<ListTodo aria-hidden="true" />} title={t("Action items")}>
          <ActionItems
            items={actions}
            saving={actionItemMutation.isPending}
            speakerNames={ctrl.genericSpeakerNames}
            onChange={(item, changes) => actionItemMutation.mutate({ id: detail.id, itemId: item.id, changes })}
            {...evidence}
          />
        </BriefPart>
      )}
      {open.length > 0 && (
        <BriefPart icon={<AlertTriangle aria-hidden="true" />} title={t("Risks and open questions")}>
          <EvidenceList items={open} {...evidence} />
        </BriefPart>
      )}
    </>
  );
}

function BriefPart({ icon, title, children }: { icon: ReactNode; title: string; children: ReactNode }) {
  return (
    <section>
      <h4>
        {icon}
        {title}
      </h4>
      {children}
    </section>
  );
}

export function MissingBrief({ ctrl }: { ctrl: MeetingsController }) {
  const { t, detail, analysisMutation } = ctrl;
  if (!detail) return null;
  const analyzing = detail.state === "analyzing";
  return (
    <div className="meeting-brief-missing" role="status">
      {analyzing && <WavePhysicsLoader size="compact" />}
      <p>{analyzing ? t("Creating your meeting brief…") : t("No meeting brief yet.")}</p>
      {detail.state === "ready" && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={analysisMutation.isPending || !ctrl.hasCanonicalTranscript}
          onClick={ctrl.generateAnalysis}
        >
          {analysisMutation.isPending && <WavePhysicsLoader className="mr-2" size="inline" />}
          {t("Create meeting brief")}
        </Button>
      )}
    </div>
  );
}
