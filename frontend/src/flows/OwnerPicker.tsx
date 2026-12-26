import { useId, useLayoutEffect, useState, type KeyboardEvent } from "react";
import { TextField } from "@clickhouse/click-ui/TextField";
import { Icon } from "@clickhouse/click-ui/Icon";
import { listStewardship } from "../api/stewardship";
import { reviewGroups, type ReviewGroups, STEWARDSHIP_LIMIT } from "../lib/stewardship";
import { queueReadSignal } from "../views/admin/queueReadSignal";
import { fieldError } from "../components/ui/fieldError";
import { allGrants } from "../lib/grantPages";
import { mySpellings, namesMe } from "../lib/grantSubject";
import { useAbortableEffect } from "../lib/hooks";
import { useStore } from "../lib/state";
import { isPersonSubject } from "../lib/subjectLabel";

type Owner = { subject: string; role: string; self: boolean; viewer: boolean };

/** Show the namespace's members when the field opens, including when it already
 * names an owner. The server checks typed accounts and groups too. */
export function OwnerPicker({
  org,
  namespace,
  allowGroup,
  groups,
  inactiveGroup,
  value,
  error,
  disabled,
  onChange,
}: {
  org: string;
  namespace: string;
  allowGroup: boolean;
  groups?: ReviewGroups;
  inactiveGroup?: string;
  value: string;
  error: string | null;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const me = useStore((s) => s.whoami?.subject ?? "");
  const [granted, setGranted] = useState<string[]>([]);
  const [requested, setRequested] = useState(false);
  const [assigned, setAssigned] = useState<ReadonlyMap<string, boolean>>();
  const [people, setPeople] = useState<Owner[]>([]);
  const [memberStatus, setMemberStatus] = useState<string | null>(null);
  const [query, setQuery] = useState<string | null>(null);
  // People and groups may arrive in either order. Keep the keyboard on the same owner.
  const [highlight, setHighlight] = useState<string | null>(null);
  const id = useId();
  useAbortableEffect(
    async (signal, live) => {
      try {
        const { rows, cut } = await allGrants({ org, namespace }, queueReadSignal(signal));
        if (!live()) return;
        setGranted(rows.filter((g) => g.status === "active" && g.subject.startsWith("group:")).map((g) => g.subject));
        const mine = mySpellings(me, rows);
        const choices = rows
          .filter((g) => g.status === "active" && isPersonSubject(g.subject))
          .map((g) => ({
            subject: g.subject,
            self: namesMe(g, mine),
            viewer: g.role === "viewer",
            role: g.role === "admin" ? "Admin" : g.role === "writer" ? "Writer" : "Viewer · Needs writer access",
          }))
          .sort(
            (a, b) =>
              Number(a.viewer) - Number(b.viewer) ||
              Number(b.self) - Number(a.self) ||
              a.subject.localeCompare(b.subject),
          );
        setPeople(choices);
        setMemberStatus(cut ? "Only some members are listed. You can type an account." : "");
      } catch {
        if (live()) setMemberStatus("Could not load members. You can still type an account.");
      }
    },
    [org, namespace, me],
  );
  // A filtered register can already name some groups. Look for the rest on focus.
  const complete = groups?.complete === true;
  const loadingGroups = allowGroup && requested && !complete && !assigned;
  useAbortableEffect(
    async (signal, live) => {
      if (!loadingGroups) return;
      try {
        const list = await listStewardship(
          { org, namespace },
          {
            mine: false,
            problemsOnly: false,
            limit: STEWARDSHIP_LIMIT,
            fields: ["steward", "problem"],
            signal: queueReadSignal(signal),
          },
        );
        if (live()) setAssigned(reviewGroups(list.items ?? []));
      } catch {
        // Member selection and typing a known group still work without the list.
        if (live()) setAssigned(new Map());
      }
    },
    [loadingGroups, org, namespace],
  );
  const choices = [...people];
  if (allowGroup) {
    const known = new Map(granted.map((id) => [id, true]));
    for (const [id, active] of groups?.known ?? []) known.set(id, active);
    if (!complete && assigned) {
      // A grant alone does not mean a synced group still has members.
      for (const [id, active] of assigned) known.set(id, active && known.get(id) !== false);
    }
    // The item read can find an inactive team still present in the list or grants.
    if (inactiveGroup) known.delete(inactiveGroup);
    for (const subject of [...known.keys()].sort()) {
      if (known.get(subject)) choices.push({ subject, role: "Group · Uses backup owner", self: false, viewer: false });
    }
  }
  const term = (query ?? "").trim().toLowerCase();
  const matches = choices.filter((p) => p.subject.toLowerCase().includes(term));
  const active = matches.findIndex((item) => item.subject === highlight);
  const group = value.trim().toLowerCase().startsWith("group:");
  // Either the grants or the assignments can supply a group.
  const waitingForGroups = loadingGroups || (allowGroup && memberStatus === null);
  const message = group
    ? waitingForGroups
      ? "Loading groups…"
      : ""
    : (memberStatus ?? "Loading members…") || (loadingGroups ? "Loading groups…" : "");
  const expanded = query !== null && !disabled;
  const open = expanded && matches.length > 0;
  // A second page of people can move a highlighted group down the list.
  useLayoutEffect(() => {
    if (open && active >= 0) document.getElementById(`${id}-${active}`)?.scrollIntoView({ block: "nearest" });
  }, [active, id, open]);
  const close = () => {
    setQuery(null);
    setHighlight(null);
  };
  const show = () => {
    setRequested(true);
    setQuery("");
    setHighlight(null);
  };
  const pick = (item: Owner) => {
    if (item.viewer) return;
    onChange(item.subject);
    close();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Escape" && expanded) {
      event.preventDefault();
      event.stopPropagation();
      close();
    }
    if (event.key === "Enter" && expanded && highlight !== null) {
      // A late response can remove the option. Enter must not submit the form.
      event.preventDefault();
      if (matches[active]) pick(matches[active]);
      return;
    }
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    event.preventDefault();
    if (!expanded) show();
    if (!matches.length) return;
    const next =
      event.key === "ArrowDown" ? (active + 1) % matches.length : active <= 0 ? matches.length - 1 : active - 1;
    setHighlight(matches[next].subject);
  };
  return (
    <div>
      <div className="relative">
        <TextField
          id="steward-name"
          label="Review owner"
          placeholder={allowGroup ? "Choose a person or group" : "Choose a person or type an account"}
          role="combobox"
          aria-expanded={open}
          aria-controls={id}
          aria-autocomplete="list"
          aria-activedescendant={open && active >= 0 ? `${id}-${active}` : undefined}
          autoComplete="off"
          {...fieldError("steward-error", error)}
          aria-describedby={error ? "steward-error steward-hint" : "steward-hint"}
          value={value}
          disabled={disabled}
          onClick={() => {
            if (!expanded) show();
          }}
          onFocus={show}
          onBlur={close}
          onKeyDown={onKeyDown}
          onChange={(s: string) => {
            onChange(s);
            setQuery(s);
            setHighlight(null);
          }}
        />
        <Icon
          name="chevron-down"
          size="sm"
          aria-hidden="true"
          className="pointer-events-none absolute bottom-2.5 right-3 text-text-muted"
        />
      </div>
      <ul
        id={id}
        // biome-ignore lint/a11y/noNoninteractiveElementToInteractiveRole: combobox popup, focus stays on the input
        role="listbox"
        aria-label="Review owners"
        hidden={!open}
        className="m-0 max-h-44 list-none overflow-auto rounded border border-border p-0 text-sm"
      >
        {open &&
          matches.map((item, index) => (
            // biome-ignore lint/a11y/useFocusableInteractive: keyboard selection uses the input's active descendant
            <li
              id={`${id}-${index}`}
              key={item.subject}
              // biome-ignore lint/a11y/noNoninteractiveElementToInteractiveRole: option of the listbox above
              role="option"
              aria-selected={index === active && !item.viewer}
              aria-disabled={item.viewer}
              onMouseDown={(e) => {
                e.preventDefault();
                pick(item);
              }}
              className={`flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 px-3 py-2 ${item.viewer ? "cursor-not-allowed text-text-muted" : "cursor-pointer hover:underline"} ${index === active ? "bg-surface-2" : ""}`}
            >
              <span className="wrap-anywhere">
                {item.subject}
                {item.self ? " (you)" : ""}
              </span>
              <span className="text-xs text-text-muted">{item.role}</span>
            </li>
          ))}
      </ul>
      {expanded && (message || (!group && !matches.length)) && (
        <p role="status" className="mt-1 text-xs text-text-muted">
          {message ||
            (allowGroup
              ? "No matching members or groups in this list. Check Members or type a synced group ID."
              : choices.length
                ? "No matching members. Check the account or add a writer under Members."
                : "No eligible members found. Add a writer or admin under Members.")}
        </p>
      )}
      <p id="steward-hint" aria-live="polite" className="mt-1.5 text-xs text-text-muted">
        {group ? (
          allowGroup ? (
            "A group names a team. Only the backup owner sees this item under Mine. Choose a person for direct follow-up."
          ) : (
            "Choose a person as the backup owner."
          )
        ) : (
          <>
            Choose a writer or admin from Members.
            {allowGroup &&
              " Groups used here appear below people. To add another synced group, enter group:<id> using its ID from your identity provider."}
          </>
        )}
      </p>
    </div>
  );
}
