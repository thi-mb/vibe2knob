import { useEffect, useState } from "react";
import { trackColor } from "../lib/live";
import type { Action } from "../protocol/types";
import { Icon } from "./Icon";

export function actionLabel(a: Action): string {
  switch (a.kind) {
    case "mute":
      return "Mute";
    case "solo":
      return "Solo";
    case "volume":
      return "Volume";
    case "pan":
      return "Pan";
    case "send":
      return a.send ? `Send ${a.send}` : "Send";
    case "device_on":
      return a.device ?? "Device";
    case "parameter":
      return a.device && a.parameter ? `${a.device} › ${a.parameter}` : (a.parameter ?? a.device ?? "Parameter");
  }
}

const STATUS_BADGE: Partial<Record<Action["status"], string>> = {
  applied: "APPLIED",
  skipped: "SKIPPED",
  undone: "UNDONE",
  failed: "FAILED",
  unconfirmed: "UNCONFIRMED",
};

interface ActionListProps {
  actions: Action[];
  canWrite: boolean;
  onConfirm(actionIds: [string, ...string[]]): void;
  onSkip(actionIds: [string, ...string[]]): void;
  onUndo(actionIds: [string, ...string[]]): void;
}

export function ActionList({ actions, canWrite, onConfirm, onSkip, onUndo }: ActionListProps) {
  const [busyIds, setBusyIds] = useState<Set<string>>(() => new Set());
  // Clear pending click state whenever the hub reports updated action statuses.
  useEffect(() => {
    setBusyIds(new Set());
  }, [actions]);

  if (actions.length === 0) return null;
  const proposedIds = actions.filter((a) => a.status === "proposed").map((a) => a.id);
  const appliedIds = actions.filter((a) => a.status === "applied").map((a) => a.id);
  const markBusy = (ids: string[]) => setBusyIds((prev) => new Set([...prev, ...ids]));
  const anyProposedBusy = proposedIds.some((id) => busyIds.has(id));
  const anyAppliedBusy = appliedIds.some((id) => busyIds.has(id));

  return (
    <div className="actions-block" role="region" aria-label="Actions">
      <ul className="actions">
        {actions.map((a) => {
          const led =
            a.status === "applied"
              ? "ok"
              : a.status === "proposed"
                ? "on"
                : a.status === "failed"
                  ? "bad"
                  : "";
          const badge = STATUS_BADGE[a.status];
          const label = actionLabel(a);
          const rowBusy = busyIds.has(a.id);
          return (
            <li key={a.id} className={`action-card status-${a.status}`}>
              <span className={`led ${led}`} aria-hidden="true" />
              <div className="action-body">
                <div className="action-head">
                  <div className="action-title">
                    <span className="swatch" aria-hidden="true" style={{ background: trackColor(a.track.color) }} />
                    <span className="action-track">{a.track.name}</span>
                    <span className="sep">·</span>
                    <strong>{label}</strong>
                  </div>
                  <div className="action-values mono">
                    {a.before && (
                      <>
                        <span className="action-before">{a.before}</span>
                        <span className="sep">→</span>
                      </>
                    )}
                    <span className="action-after">{a.after}</span>
                  </div>
                </div>
                {a.note && <div className="action-note">{a.note}</div>}
                <div className="action-controls">
                  {badge && <span className={`badge badge-${a.status}`}>{badge}</span>}
                  {a.status === "proposed" && (
                    <>
                      <button
                        type="button"
                        className="action-btn apply"
                        disabled={!canWrite || rowBusy}
                        title={canWrite ? undefined : "Connect Live to apply changes"}
                        aria-label={`Apply ${a.track.name} ${label}`}
                        onClick={() => {
                          markBusy([a.id]);
                          onConfirm([a.id]);
                        }}
                      >
                        <Icon name="check" size={12} strokeWidth={2.5} />
                        Apply
                      </button>
                      <button
                        type="button"
                        className="action-btn"
                        disabled={rowBusy}
                        aria-label={`Skip ${a.track.name} ${label}`}
                        onClick={() => {
                          markBusy([a.id]);
                          onSkip([a.id]);
                        }}
                      >
                        Skip
                      </button>
                    </>
                  )}
                  {(a.status === "applied" || a.status === "unconfirmed") && (
                    <button
                      type="button"
                      className="action-btn undo"
                      disabled={!canWrite || rowBusy}
                      title={canWrite ? undefined : "Connect Live to undo"}
                      aria-label={`${a.status === "unconfirmed" ? "Check and undo" : "Undo"} ${a.track.name} ${label}`}
                      onClick={() => {
                        markBusy([a.id]);
                        onUndo([a.id]);
                      }}
                    >
                      <Icon name="undo" size={12} strokeWidth={2.2} />
                      {a.status === "unconfirmed" ? "Check and undo" : "Undo"}
                    </button>
                  )}
                </div>
              </div>
            </li>
          );
        })}
      </ul>
      {(proposedIds.length > 1 || appliedIds.length > 1) && (
        <div className="actions-batch">
          {proposedIds.length > 1 && (
            <>
              <button
                type="button"
                className="action-btn apply"
                disabled={!canWrite || anyProposedBusy}
                title={canWrite ? undefined : "Connect Live to apply changes"}
                onClick={() => {
                  markBusy(proposedIds);
                  onConfirm(proposedIds as [string, ...string[]]);
                }}
              >
                <Icon name="check" size={12} strokeWidth={2.5} />
                Apply all ({proposedIds.length})
              </button>
              <button
                type="button"
                className="action-btn"
                disabled={anyProposedBusy}
                onClick={() => {
                  markBusy(proposedIds);
                  onSkip(proposedIds as [string, ...string[]]);
                }}
              >
                Skip all
              </button>
            </>
          )}
          {appliedIds.length > 1 && (
            <button
              type="button"
              className="action-btn undo"
              disabled={!canWrite || anyAppliedBusy}
              title={canWrite ? undefined : "Connect Live to undo"}
              onClick={() => {
                markBusy(appliedIds);
                onUndo([...appliedIds].reverse() as [string, ...string[]]);
              }}
            >
              <Icon name="undo" size={12} strokeWidth={2.2} />
              Undo all ({appliedIds.length})
            </button>
          )}
        </div>
      )}
    </div>
  );
}
