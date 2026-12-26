import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { OwnerPicker } from "./OwnerPicker";
import { assignStewardship, getStewardship, type StewardTarget, type StewardshipRead } from "../api/stewardship";
import { RewrittenSinceMark } from "../components/RewrittenSinceMark";
import { Alert, Loading } from "../components/ui";
import { fieldError } from "../components/ui/fieldError";
import { ListTime } from "../components/ui/ListTime";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { toast } from "../components/Toast";
import { actorName } from "../lib/grantSubject";
import { errorLine } from "../lib/errorWords";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { queueReadSignal } from "../views/admin/queueReadSignal";
import { isOpAbsent } from "../lib/opAbsent";
import {
  ABSENT,
  assignRefusal,
  DAYS_RANGE,
  MAX_DAYS,
  MIN_DAYS,
  problemLabel,
  stateLabel,
  stewardName,
  reviewWriter,
  type ReviewGroups,
  targetName,
} from "../lib/stewardship";
import { useOpReason } from "../lib/useOpReason";

/** The interval a first assignment starts from. */
const DEFAULT_DAYS = 90;

/**
 * Who answers for one shared memory or one document and how often it is reviewed, or the
 * namespace's backup owner. It reads the target when it opens. An admin of the namespace changes the
 * steward and the interval; every other role sees the same facts and the role a change needs.
 * A refused change is said beside the field it is about.
 *
 * Mounted per target, so a draft never carries over to another item. `onOpenDocument` opens
 * the document of a host that holds it (the Library, in the place its row is in); without it
 * the document opens in the Library under the header's namespace.
 */
export function StewardshipDialog({
  org,
  namespace,
  groups,
  target,
  onClose,
  onChanged,
  onSaved,
  onOpenDocument,
  onChooseAnother,
}: {
  org: string;
  namespace: string;
  groups?: ReviewGroups;
  target: StewardTarget;
  onClose: () => void;
  onChanged?: () => void;
  /** A picker also needs to reveal an existing item when Save needs no write. */
  onSaved?: (changed: boolean) => void;
  onOpenDocument?: () => void;
  onChooseAnother?: () => void;
}) {
  const mounted = useMounted();
  const assignReason = useOpReason("stewardship.assign", namespace);
  // An item (a memory or a document) takes an interval and a group; the namespace neither.
  const forItem = target.kind !== "namespace";
  const noun = target.kind === "document" ? "document" : "memory";
  const [read, setRead] = useState<StewardshipRead | null>(null);
  const [readError, setReadError] = useState<unknown>(null);
  const [steward, setSteward] = useState("");
  const [days, setDays] = useState(String(DEFAULT_DAYS));
  const [stewardError, setStewardError] = useState<string | null>(null);
  const [daysError, setDaysError] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const key = target.kind === "memory" ? `${target.agent}/${target.key}` : target.kind === "document" ? target.uri : "";

  useAbortableEffect(
    (signal, live) => {
      getStewardship({ org, namespace }, target, { signal: queueReadSignal(signal) })
        .then((r) => {
          if (!live()) return;
          setRead(r);
          setSteward(r.item?.steward ?? "");
          if (r.item?.review_every_days) setDays(String(r.item.review_every_days));
        })
        .catch((e: unknown) => live() && setReadError(e));
    },
    [org, namespace, target.kind, key],
  );
  const item = read?.item ?? null;
  // An item whose stewardship was ended keeps its row and reads as not assigned.
  const assigned = !!item && (!forItem || (item.review_every_days ?? 0) > 0);
  const submit = async () => {
    if (!read || busy || assignReason) return;
    const named = steward.trim();
    const interval = Number(days);
    if (forItem && !(Number.isInteger(interval) && interval >= MIN_DAYS && interval <= MAX_DAYS)) {
      setDaysError(DAYS_RANGE);
      return;
    }
    const change: { steward?: string; review_every_days?: number } = {};
    if (named.toLowerCase() !== (item?.steward ?? "")) change.steward = named;
    if (forItem && interval !== (item?.review_every_days ?? 0)) change.review_every_days = interval;
    if (!Object.keys(change).length) {
      onSaved?.(false);
      onClose();
      return;
    }
    setBusy(true);
    setFailure(null);
    try {
      const saved = await assignStewardship({ org, namespace }, target, change);
      onChanged?.();
      if (!mounted.current) return;
      onSaved?.(saved.changed);
      toast(forItem ? "Owner and review date saved" : "Backup owner saved", "ok");
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      const refusal = assignRefusal(e, forItem, target.kind === "document");
      if (refusal.field === "steward") setStewardError(refusal.text);
      else if (refusal.field === "interval" && forItem) setDaysError(refusal.text);
      else setFailure(refusal.text);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={target.kind === "namespace" ? "Backup owner" : `Owner & review date · ${targetName(target)}`}
      description={
        forItem
          ? `Choose who checks this ${noun} for accuracy and how often.`
          : "Who acts on an item whose owner cannot review it."
      }
      className="w-full max-w-[480px]"
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <div className="mt-3 flex flex-col gap-4">
          {onChooseAnother && (
            <Button type="secondary" htmlType="button" onClick={onChooseAnother} disabled={busy}>
              Choose a different item
            </Button>
          )}
          {target.kind === "memory" && (
            <p className="m-0 break-all text-sm text-text-muted">Written by {reviewWriter(target.agent)}</p>
          )}
          {readError ? (
            isOpAbsent(readError) ? (
              <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
            ) : (
              <Alert
                role="alert"
                state="danger"
                text={`Couldn't load stewardship: ${errorLine(readError, { read: true })}`}
              />
            )
          ) : !read ? (
            <Loading label="Loading stewardship" />
          ) : (
            <>
              {assigned && item ? (
                <dl className="m-0 grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
                  <dt className="text-text-muted">Steward</dt>
                  <dd className="m-0 flex min-w-0 flex-wrap items-center gap-2">
                    <span className="break-all">{item.steward ? stewardName(item.steward) : "Nobody"}</span>
                    {item.problem && <Badge text={problemLabel(item.problem)} state="warning" size="sm" />}
                    {!!item.responsible && item.responsible !== item.steward && (
                      <span className="text-text-muted">falls to {stewardName(item.responsible)}</span>
                    )}
                  </dd>
                  {forItem && (
                    <>
                      <dt className="text-text-muted">Review</dt>
                      <dd className="m-0 flex flex-wrap items-center gap-2">
                        every {item.review_every_days} days
                        {item.state && <Badge text={stateLabel(item.state)} state="neutral" size="sm" />}
                        {/* The link leaves the dialog: over the Library it would cover the document. */}
                        {item.rewritten_since_review && target.kind === "document" && (
                          <RewrittenSinceMark uri={target.uri} open={onOpenDocument} onOpen={onClose} />
                        )}
                      </dd>
                    </>
                  )}
                  {!!item.assigned_by && (
                    <>
                      <dt className="text-text-muted">Assigned</dt>
                      <dd className="m-0">
                        by {stewardName(actorName(item.assigned_by))}
                        {item.assigned_at && (
                          <>
                            , <ListTime time={item.assigned_at} />
                          </>
                        )}
                      </dd>
                    </>
                  )}
                </dl>
              ) : assignReason ? (
                <p className="m-0 text-sm">
                  {forItem
                    ? "No review owner is assigned. A namespace admin can assign one."
                    : "No backup owner is named. A namespace admin can name one."}
                </p>
              ) : null}
              {assignReason ? (
                <p className="m-0 text-sm text-text-muted">{assignReason}</p>
              ) : (
                <>
                  <OwnerPicker
                    key={`${org}/${namespace}/${target.kind}`}
                    groups={groups}
                    inactiveGroup={item?.problem === "group_inactive" ? item.steward : undefined}
                    org={org}
                    namespace={namespace}
                    allowGroup={forItem}
                    value={steward}
                    error={stewardError}
                    disabled={busy}
                    onChange={(value) => {
                      setSteward(value);
                      setStewardError(null);
                    }}
                  />
                  {forItem && (
                    <div>
                      <NumberField
                        id="steward-days"
                        label="Review every (days)"
                        {...fieldError("steward-days-error", daysError)}
                        aria-describedby={daysError ? "steward-days-error steward-days-hint" : "steward-days-hint"}
                        value={days}
                        onChange={(v: string) => {
                          setDays(v);
                          setDaysError(null);
                        }}
                        disabled={busy}
                      />
                      <p id="steward-days-hint" className="mt-1.5 text-xs text-text-muted">
                        From {MIN_DAYS} to {MAX_DAYS} days.{" "}
                        {!assigned &&
                          !item?.last_review &&
                          "The first review is due immediately. Confirming the content starts the interval."}
                        {!assigned &&
                          item?.last_review &&
                          "Review history stays with this item. A confirmation of the current content still counts."}
                        {!steward.trim() &&
                          " Without an owner, the backup covers this item. With no backup, it stays unassigned."}
                      </p>
                    </div>
                  )}
                </>
              )}
            </>
          )}
          {failure && <Alert role="alert" state="danger" text={failure} />}
        </div>
        {/* A reader's view has nothing to cancel: the dialog's own Close closes it. */}
        {!assignReason && read && (
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button type="primary" htmlType="submit" disabled={busy} loading={busy}>
              Save
            </Button>
          </ModalFooter>
        )}
      </form>
    </Modal>
  );
}
