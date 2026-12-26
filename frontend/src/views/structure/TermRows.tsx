import { type CSSProperties, memo, useId, useLayoutEffect, useRef } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { type ConfirmAnswer, type InheritedAction, type OntologyEntry, starterOf } from "../../api/structure";
import { ListRow, ListTime, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { RowMenu, type RowMenuItem } from "../../components/ui/RowMenu";
import { kindLabel, statusWord, termKey } from "../../flows/TermDialog";
import { docsText, type DocsTextKey, shortCommit } from "../../lib/docsText";
import { fmtInt } from "../../lib/format";
import { entityKindNamed, entitySummary } from "../EntityKindEditor";
import { CodeRefChip, refParts } from "./CodeRefChip";
import { inheritedActions } from "./InheritedActions";
import { StaleTermPanel, confirmedLine, lastConfirmation } from "./StaleTermPanel";

/** The role reason a change is unavailable with; null where the caller may make it. */
type Reason = string | null;

/** An accepted term a ref of which was renamed, changed or removed since it was confirmed. */
export const isStale = (e: OntologyEntry) => e.status === "accepted" && e.possibly_stale === true;

/** The term confirmed last: its row keeps the sentence, and the commits it covers, until the
 *  person's next action in the page reads the list again. */
export interface Settled {
  key: string;
  sentence: string;
  commits: string[];
}

/** A status write a row makes, and how its toast words the answer. */
export type RowAction = "accept" | "reject" | "retire" | "restore" | "restore_pending";

/** Where a file or a starter last set the term, as its row says it; "" for a term no file
 *  or starter set. */
export function sourceLine(source: string | undefined): string {
  if (!source) return "";
  const starter = starterOf(source);
  if (starter !== null) return docsText("ui.structure.source_starter", { starter });
  if (!source.startsWith("file:")) return "";
  const label = source.slice(5);
  if (!label) return docsText("ui.structure.source_file_unnamed");
  // A commit is hex after the last `@`; a label may hold an `@` of its own.
  const at = label.lastIndexOf("@");
  const commit = at > 0 ? label.slice(at + 1) : "";
  if (/^[0-9a-f]{7,40}$/.test(commit))
    return docsText("ui.structure.source_file_at", { source: label.slice(0, at), commit: shortCommit(commit) });
  return docsText("ui.structure.source_file", { source: label });
}

/** One term's row: its kind, name (the open button, which edits it), status, whether it is
 *  possibly stale, whether agents are told it, and a relation's origin, inverse and last
 *  change; its description, usage notes, aliases, last confirmation and code refs (each with
 *  its state) in full; a seed relation's memory-facts use and the term's warnings; a
 *  possibly stale term's "What changed" panel, or the sentence of the confirmation that
 *  settled it; and the status changes its status allows: at most one inline, and a pending
 *  term's Reject in the row's menu, as every row list keeps one action beside its open
 *  button. A seed term is hidden and shown again instead of retired and restored, and its
 *  other changes (`inheritedActions`) are in the menu. A decision relation's row is Loom's:
 *  no edit, no status change and no hide, only its memory-facts use and the Show of a row an
 *  earlier build retired, and when the namespace's own row of its name is shadowed, Drop this
 *  namespace's copy in the menu. A namespace relation named as a decision
 *  relation's inverse says that links no longer use it, and one that lists a decision
 *  relation's spelling says which spelling links read as Loom's. */
export const TermRow = memo(function TermRow({
  scope,
  entry: e,
  depth = 0,
  namesakes,
  decisions,
  registerReason,
  confirmReason,
  inheritedReason,
  busy,
  expanded,
  settled,
  onEdit,
  onEditKind,
  onAct,
  onInherited,
  onToggle,
  onConfirmed,
  onChanged,
  onDropCopy,
  pendingParent = "",
  onAcceptWithParent,
}: {
  scope: { org: string; namespace: string };
  entry: OntologyEntry;
  /** The parent types above the term among the listed rows: its indent. */
  depth?: number;
  namesakes: ReadonlySet<string>;
  /** The decision relations' names and inverses (`decisionSpellings`). */
  decisions: ReadonlySet<string>;
  registerReason: Reason;
  confirmReason: Reason;
  inheritedReason: Reason;
  busy: boolean;
  /** "What changed" is open. */
  expanded: boolean;
  /** The confirmation of this term the page has not read the list again after. */
  settled: Settled | null;
  onEdit: (e: OntologyEntry) => void;
  /** Opens the entity kind editor on an entity type. */
  onEditKind: (e: OntologyEntry) => void;
  onAct: (e: OntologyEntry, action: RowAction) => void;
  onInherited: (e: OntologyEntry, action: InheritedAction) => void;
  onToggle: (key: string) => void;
  onConfirmed: (e: OntologyEntry, answer: ConfirmAnswer, drawn: boolean) => void;
  onChanged: () => void;
  onDropCopy: (e: OntologyEntry) => void;
  /** A pending subtype's parent type when it is pending too: Accept takes both. */
  pendingParent?: string;
  onAcceptWithParent?: (e: OntologyEntry, parent: string) => void;
}) {
  const name = e.name;
  const key = termKey(e);
  // A subtype is named with its parent type: the indent says it only to the eye.
  const parent = e.kind === "entity_type" ? e.parent_type : "";
  const openName = parent ? docsText("ui.structure.parent_option", { name, parent }) : name;
  const panelId = useId();
  const openButton = useRef<HTMLButtonElement>(null);
  // "What changed", or the sentence in its place, is in the row.
  const drawsChange = settled !== null || isStale(e);
  const drewChange = useRef(drawsChange);
  // A re-read that no longer flags the term (another admin confirmed it) removes "What
  // changed" from under the focus: the row's open button takes it.
  useLayoutEffect(() => {
    const dropped = !document.activeElement || document.activeElement === document.body;
    if (drewChange.current && !drawsChange && dropped) openButton.current?.focus();
    drewChange.current = drawsChange;
  }, [drawsChange]);
  const followedRefs = new Map((e.refs ?? []).map((r) => [r.declared, r]));
  const confirmation = lastConfirmation(e.refs);
  // A relation from a server that serves the relation fields.
  const relation = e.kind === "relation_verb" && e.origin !== undefined;
  const seed = e.origin === "seed";
  const reserved = relation && e.reserved;
  // Links read a decision relation as the seed's whatever the namespace stores, so only its
  // memory-facts use is the namespace's to change, and the Show that gives it back to a row
  // an earlier build retired.
  const inherited = inheritedActions(e).filter((a) => !reserved || a === "show" || a.endsWith("memory_facts"));
  // A shadowed namespace relation's inverse and aliases that links read as a decision
  // relation's; none when its name is one, which takes the whole relation out of links.
  const lost =
    relation && e.shadowed && !reserved && !decisions.has(name)
      ? [e.inverse ?? "", ...(e.aliases ?? [])].filter((s) => decisions.has(s))
      : [];
  // A seed term's inline action is Show again when hidden, Accept when pending, else none.
  const [action, label, named]: [RowAction | "show", DocsTextKey, DocsTextKey] | [null, null, null] = e.hidden
    ? ["show", "ui.structure.inherited.show", "ui.structure.inherited_show_named"]
    : reserved
      ? [null, null, null]
      : e.status === "pending"
        ? ["accept", "ui.structure.accept", "ui.structure.accept_named"]
        : seed
          ? [null, null, null]
          : e.status === "accepted"
            ? ["retire", "ui.structure.retire", "ui.structure.retire_named"]
            : e.rejected
              ? ["restore_pending", "ui.structure.restore_pending", "ui.structure.restore_pending_named"]
              : ["restore", "ui.structure.restore", "ui.structure.restore_named"];
  // An entity type's entity kind, added or edited from the row's menu beside a pending term's
  // Reject, so the row keeps one inline action. On a type whose name no entity address can
  // hold, the item is unavailable with that reason: no field of the editor could fix it.
  const menu: RowMenuItem[] = [
    ...(e.kind === "entity_type"
      ? [
          {
            label: docsText(e.entity ? "ui.structure.entity_edit" : "ui.structure.entity_add"),
            reason: registerReason ?? (entityKindNamed(e.name) ? null : docsText("ui.structure.entity_name_invalid")),
            onSelect: () => onEditKind(e),
          },
        ]
      : []),
    // The namespace's copy of a decision relation's fields, dropped with a follow when it is
    // shadowed.
    ...(reserved && e.shadowed
      ? [
          {
            label: docsText("ui.structure.relation_drop_copy"),
            danger: true,
            reason: inheritedReason,
            disabled: busy,
            onSelect: () => onDropCopy(e),
          },
        ]
      : []),
    ...(e.status === "pending" && !seed
      ? [
          {
            label: docsText("ui.structure.reject"),
            reason: registerReason,
            disabled: busy,
            onSelect: () => onAct(e, "reject"),
          },
        ]
      : []),
    ...inherited
      .filter((a) => a !== action)
      .map((a) => ({
        label: docsText(`ui.structure.inherited.${a}`, { namespace: scope.namespace }),
        reason: inheritedReason,
        disabled: busy,
        onSelect: () => onInherited(e, a),
      })),
  ];
  return (
    <li className="term-depth" style={depth ? ({ "--depth": depth } as CSSProperties) : undefined}>
      <ListRow
        trailing={
          <div className="list-row-control flex shrink-0 items-center gap-2">
            {action && (
              <Unavailable reason={action === "show" ? inheritedReason : registerReason}>
                {action === "accept" && pendingParent && onAcceptWithParent ? (
                  // An accepted type takes an accepted parent type: both are accepted at once.
                  <BusyButton
                    type="secondary"
                    htmlType="button"
                    busy={busy}
                    aria-label={docsText("ui.structure.accept_parent_named", { name, parent: pendingParent })}
                    onClick={() => onAcceptWithParent(e, pendingParent)}
                  >
                    {docsText("ui.structure.accept_parent", { parent: pendingParent })}
                  </BusyButton>
                ) : (
                  <BusyButton
                    type="secondary"
                    htmlType="button"
                    busy={busy}
                    aria-label={docsText(named, { name })}
                    // The button a term listed as retired, rejected or hidden is found by.
                    data-restore={action.startsWith("restore") || action === "show" ? termKey(e) : undefined}
                    onClick={() => (action === "show" ? onInherited(e, "show") : onAct(e, action))}
                  >
                    {docsText(label)}
                  </BusyButton>
                )}
              </Unavailable>
            )}
            {menu.length > 0 && <RowMenu name={name} items={menu} />}
          </div>
        }
      >
        <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
          <span className="w-24 text-xs text-text-muted">{kindLabel(e.kind)}</span>
          {reserved ? (
            // Not an open button: the focus lands here when a name check brings the row up.
            <span
              data-key={key}
              data-focus-key={`term:${key}`}
              tabIndex={-1}
              className="min-w-0 break-all font-mono text-sm text-text"
            >
              {name}
            </span>
          ) : (
            <Unavailable reason={registerReason}>
              <button
                ref={openButton}
                type="button"
                data-row-open=""
                data-key={key}
                // A worklist link's arrival focuses it, and Back returns to it.
                data-focus-key={`term:${key}`}
                aria-label={docsText("ui.structure.edit", { name: openName })}
                className="list-row-open min-w-0 break-all font-mono text-sm text-text"
                onClick={() => onEdit(e)}
              >
                {name}
              </button>
            </Unavailable>
          )}
          {seed && <Badge text={docsText("ui.structure.relation_seed")} state="neutral" size="sm" />}
          {e.copy_of === "seed" && (
            <span className="text-xs text-text-muted">
              {docsText("ui.structure.seed_copy", { namespace: scope.namespace })}
            </span>
          )}
          {e.status !== "accepted" && (
            <Badge text={statusWord(e)} state={e.status === "pending" ? "warning" : "neutral"} size="sm" />
          )}
          {isStale(e) && <Badge text={docsText("ui.label.possibly_stale")} state="warning" size="sm" />}
          {e.delivered && <span className="text-xs text-text-muted">{docsText("ui.structure.delivered")}</span>}
          {e.kind === "entity_type" && e.entity && (
            <Badge text={docsText("ui.structure.entity_kind")} state="info" size="sm" />
          )}
          {parent && <span className="text-xs text-text-muted">{docsText("ui.structure.row_parent", { parent })}</span>}
          {relation && e.inverse && (
            <span className="font-mono text-xs text-text-muted">
              {docsText("ui.structure.relation_inverse_shown", { inverse: e.inverse })}
            </span>
          )}
          {relation && (
            <span className="text-xs text-text-muted">
              {/* A seed relation the namespace stores no row of was never changed here. */}
              {seed && e.sha256 === "absent" ? (
                docsText("ui.structure.relation_no_change")
              ) : (
                <>
                  {docsText("ui.structure.relation_updated")} <ListTime time={e.updated_at} quiet />
                  {e.created_by && ` ${docsText("ui.structure.relation_by", { creator: e.created_by })}`}
                </>
              )}
            </span>
          )}
        </div>
        {e.description && <p className="m-0 mt-1 whitespace-pre-wrap break-words text-xs">{e.description}</p>}
        {sourceLine(e.source) && <p className="m-0 mt-1 break-all text-xs text-text-muted">{sourceLine(e.source)}</p>}
        {/* Off here, a hidden relation is used for nothing. */}
        {typeof e.memory_facts === "boolean" && !e.hidden && (
          <p className="m-0 mt-1 text-xs text-text-muted">
            {docsText(e.memory_facts ? "ui.structure.memory_facts_used" : "ui.structure.memory_facts_unused")}
          </p>
        )}
        {e.warnings?.map((w) => (
          <p key={`${w.code}:${w.text}`} className="m-0 mt-1 break-words text-xs text-warning">
            {w.text}
          </p>
        ))}
        {e.kind === "entity_type" && e.entity && (
          <p className="m-0 mt-1 break-all font-mono text-xs text-text-muted">{entitySummary(e.entity)}</p>
        )}
        {reserved && <p className="m-0 mt-1 text-xs text-text-muted">{docsText("ui.structure.relation_reserved")}</p>}
        {relation && e.shadowed && (
          <p className="m-0 mt-1 text-xs">
            {reserved
              ? docsText("ui.structure.relation_shadowed", { name })
              : lost.length > 0
                ? docsText("ui.structure.relation_alias_shadowed", { spellings: lost.join(", ") })
                : docsText("ui.structure.relation_spelling_shadowed", { name })}
          </p>
        )}
        {e.usage_notes && (
          <p className="m-0 mt-1 whitespace-pre-wrap break-words text-xs">
            <span className="text-text-muted">{docsText("ui.structure.row_notes")}</span> {e.usage_notes}
          </p>
        )}
        {!!e.aliases?.length && (
          <p className="m-0 mt-1 break-words text-xs text-text-muted">
            {docsText("ui.structure.row_aliases", { aliases: e.aliases.join(", ") })}
          </p>
        )}
        {/* Kept when the term is flagged again, so its reviewer reads why it was last kept. */}
        {confirmation && <p className="m-0 mt-1 break-words text-xs text-text-muted">{confirmedLine(confirmation)}</p>}
        {(e.code_refs.length > 0 || e.code_refs_hidden > 0) && (
          <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
            {e.code_refs.length > 0 && (
              <ul aria-label={docsText("ui.structure.refs")} className="m-0 flex list-none flex-wrap gap-1.5 p-0">
                {e.code_refs.map((shown, i) => (
                  // The id form: two repositories can share an owner/name, and so a shown ref.
                  <li key={e.code_refs_declared[i] ?? shown} className="max-w-full">
                    <CodeRefChip
                      shown={shown}
                      declared={e.code_refs_declared[i] ?? ""}
                      namesake={namesakes.has(refParts(shown).repo)}
                      followed={followedRefs.get(e.code_refs_declared[i] ?? "")}
                    />
                  </li>
                ))}
              </ul>
            )}
            {e.code_refs_hidden > 0 && (
              <span className="text-xs text-text-muted">
                {docsText("ui.structure.refs_hidden", { n: fmtInt(e.code_refs_hidden) })}
              </span>
            )}
          </div>
        )}
        {settled ? (
          // In place of the panel until the list is read again: the sentence takes the focus,
          // and the commits, which a screen reader would spell out, sit outside it.
          <div className="list-row-control mt-2">
            <p data-settled="" tabIndex={-1} className="m-0 text-sm">
              {settled.sentence}
            </p>
            {settled.commits.length > 0 && (
              <p className="m-0 text-xs text-text-muted">
                {docsText("ui.structure.commits_read", { commits: settled.commits.join(", ") })}
              </p>
            )}
          </div>
        ) : (
          isStale(e) && (
            <div className="list-row-control mt-2">
              <Button
                type="secondary"
                htmlType="button"
                iconLeft={expanded ? "chevron-down" : "chevron-right"}
                aria-expanded={expanded}
                aria-controls={expanded ? panelId : undefined}
                aria-label={docsText("ui.structure.what_changed_named", { name })}
                onClick={() => onToggle(key)}
              >
                {docsText("ui.structure.what_changed")}
              </Button>
              {expanded && (
                <StaleTermPanel
                  id={panelId}
                  scope={scope}
                  entry={e}
                  roleReason={confirmReason}
                  onConfirmed={onConfirmed}
                  onChanged={onChanged}
                />
              )}
            </div>
          )
        )}
      </ListRow>
    </li>
  );
});
