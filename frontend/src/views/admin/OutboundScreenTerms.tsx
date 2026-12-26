import { useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  screenTermsList,
  screenTermsSet,
  type ScreenAction,
  type ScreenDetector,
  type ScreenTerm,
  type ScreenTermsPage,
} from "../../api/screenTerms";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { useIdentity } from "../../lib/state";
import { fmtInt } from "../../lib/format";
import { ApiError } from "../../lib/errors";
import { oneOf } from "../../lib/oneOf";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { BusyButton } from "../../components/ui/BusyButton";
import { DraftSearch } from "../../components/ui/DraftSearch";
import { ListState } from "../../components/ui/ListState";
import { Alert, ListTime, LoadingSkeleton } from "../../components/ui";
import { SkeletonText } from "../../components/Skeleton";

const ACTIONS: readonly ScreenAction[] = ["redact", "block"];
const ACTION_LABEL: Record<ScreenAction, string> = { redact: "Redact", block: "Block the answer" };
const DETECTORS: Array<[ScreenDetector, string]> = [
  ["email", "Email addresses"],
  ["phone", "Phone numbers"],
  ["card", "Payment card numbers"],
];
const PAGE = 200;
// The most terms one change sends, as the CLI's `set --file` sends them, so no call takes
// the list past the server's limit on the way to a list that fits it.
const BATCH = 1000;
const SEARCH_DEBOUNCE_MS = 300;
// The server's bound on one term, in characters (code points), once trimmed.
const TERM_MAX_CHARS = 256;

interface Pasted {
  entries: Array<{ line: number; term: string; action: ScreenAction }>;
  problems: string[];
}

/** A pasted list in the CLI's file form: one term a line, or `<action><TAB><term>`; blank
 *  lines and lines starting `#` are skipped. A line without an action takes `fallback`.
 *  A term empty or too long is a problem of its line here; the server names the line of
 *  any other term it refuses (`refusedLine`). */
export function pastedTerms(text: string, fallback: ScreenAction): Pasted {
  const out: Pasted = { entries: [], problems: [] };
  text.split("\n").forEach((raw, i) => {
    const line = raw.replace(/\r$/, "");
    if (!line.trim() || line.trimStart().startsWith("#")) return;
    const tab = line.indexOf("\t");
    const action = tab < 0 ? fallback : oneOf(ACTIONS, line.slice(0, tab));
    const term = line.slice(tab + 1).trim();
    const problem = action === null ? "the action before the tab is neither redact nor block" : sizeProblem(term);
    if (action === null || problem) out.problems.push(`Line ${i + 1}: ${problem}.`);
    else out.entries.push({ line: i + 1, term, action });
  });
  return out;
}

/** Why the server refuses a trimmed `term` by its size, in its words; '' when it does not. */
function sizeProblem(term: string): string {
  if (!term) return "the term is empty";
  return [...term].length > TERM_MAX_CHARS ? `the term is longer than ${TERM_MAX_CHARS} characters` : "";
}

/** The line a refusal of `add[i]` in a batch that starts at `first` names, with its reason. */
function refusedLine(e: unknown, entries: Pasted["entries"], first: number): string | null {
  const m = e instanceof ApiError ? /^add\[(\d+)\]: (.+)$/.exec(e.serverMessage) : null;
  const entry = m ? entries[first + Number(m[1])] : undefined;
  return m && entry ? `Line ${entry.line}: ${m[2]}.` : null;
}

/**
 * The org's outbound screen terms: what the screen redacts, or what withholds a whole
 * answer, before an answer reaches more people than the one who asked. Guardrails loads
 * it when its panel is opened, so the page's own reads and code stay as they are.
 */
export function OutboundScreenTermsList() {
  const { org } = useIdentity();
  const [page, setPage] = useState<ScreenTermsPage | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [contains, setContains] = useState("");
  const [reload, setReload] = useState(0);
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState("");
  const [action, setAction] = useState<ScreenAction>("redact");
  const [problems, setProblems] = useState<string[]>([]);
  const mounted = useMounted();
  // The signal of the list shown: Load more reads under it, so a page asked before a new
  // search or reload is dropped (its cursor pages the old list).
  const shown = useRef<AbortSignal | null>(null);
  const rows = useRef<HTMLUListElement | null>(null);
  const search = useRef<HTMLInputElement | null>(null);
  const markShown = useLastPageFocus({
    loading: more,
    more: !!page?.next_after,
    rows: () =>
      [...(rows.current?.querySelectorAll<HTMLElement>("[data-key]") ?? [])].map((el) => [el.dataset.key ?? "", el]),
    fallback: () => search.current,
  });

  useAbortableEffect(
    (signal, live) => {
      shown.current = signal;
      setError(null);
      setPage(null);
      setMore(false);
      screenTermsList(org, { contains, limit: PAGE }, { signal })
        .then((p) => live() && setPage(p))
        .catch((e) => live() && setError(e));
    },
    [contains, reload],
  );

  const loadMore = async () => {
    const signal = shown.current;
    if (!page?.next_after || more || !signal) return;
    markShown(page.terms.map((t) => t.term_id));
    setMore(true);
    try {
      const next = await screenTermsList(org, { contains, limit: PAGE, after: page.next_after }, { signal });
      if (signal.aborted) return;
      setPage((held) => held && { ...next, terms: [...held.terms, ...next.terms] });
    } catch (e) {
      if (!signal.aborted) toastError("Loading more terms failed", e, { read: true });
    } finally {
      if (!signal.aborted) setMore(false);
    }
  };

  const add = async () => {
    const pasted = pastedTerms(draft, action);
    setProblems(pasted.problems);
    if (pasted.problems.length || !pasted.entries.length) return;
    setBusy(true);
    let first = 0;
    let added = 0;
    try {
      for (; first < pasted.entries.length; first += BATCH) {
        const batch = pasted.entries.slice(first, first + BATCH);
        added += (await screenTermsSet(org, { add: batch.map(({ term, action: a }) => ({ term, action: a })) })).added;
      }
      toast(`Added ${fmtInt(added)} terms for ${org}`, "ok");
      if (mounted.current) setDraft("");
    } catch (e) {
      const line = refusedLine(e, pasted.entries, first);
      const sent = first ? `The first ${fmtInt(first)} terms were added; adding the list again sends the rest.` : "";
      if (line === null) toastError(`Adding terms failed${sent && `. ${sent}`}`, e);
      else if (mounted.current) setProblems([`${line} ${sent}`.trim()]);
    } finally {
      if (mounted.current) {
        setBusy(false);
        setReload((n) => n + 1);
      }
    }
  };

  const remove = async (term: ScreenTerm) => {
    const ok = await confirmAction({
      title: `Remove "${term.term}" from the outbound screen?`,
      message: "Answers for a wider audience may then quote it.",
      confirmLabel: "Remove",
      danger: true,
    });
    if (!ok) return;
    try {
      const r = await screenTermsSet(org, { remove: [term.term_id] });
      toast(`Removed "${term.term}" for ${org}`, "ok");
      if (!mounted.current) return;
      setPage(
        (held) =>
          held && {
            ...held,
            terms: held.terms.filter((t) => t.term_id !== term.term_id),
            count: r.count,
            revision: r.revision,
          },
      );
    } catch (e) {
      toastError("Remove failed", e);
    }
  };

  const detect = async (kind: ScreenDetector, to: ScreenAction) => {
    setBusy(true);
    try {
      const r = await screenTermsSet(org, { detectors: { [kind]: to } });
      if (!mounted.current) return;
      setPage((held) => held && { ...held, detectors: { ...held.detectors, [kind]: to }, revision: r.revision });
    } catch (e) {
      toastError("Change failed", e);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  if (error) {
    return (
      <ListState kind="error" things="outbound screen terms" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  }
  return (
    <div className="mt-3 space-y-4">
      {page === null ? (
        <LoadingSkeleton label="Loading outbound screen terms">
          <SkeletonText lines={3} />
        </LoadingSkeleton>
      ) : (
        <>
          <p className="m-0 text-sm text-text-muted">
            {fmtInt(page.count)} terms · revision <span className="font-mono">{page.revision.slice(0, 12)}</span>
          </p>
          <div className="flex flex-wrap gap-3">
            {DETECTORS.map(([kind, label]) => (
              <div key={kind} className="w-56">
                <Select
                  label={label}
                  disabled={busy}
                  value={page.detectors[kind] ?? "redact"}
                  onSelect={(value) => {
                    const to = oneOf(ACTIONS, value);
                    if (to !== null && to !== page.detectors[kind]) void detect(kind, to);
                  }}
                >
                  {ACTIONS.map((a) => (
                    <Select.Item key={a} value={a}>
                      {ACTION_LABEL[a]}
                    </Select.Item>
                  ))}
                </Select>
              </div>
            ))}
          </div>
        </>
      )}
      <div className="space-y-2">
        <TextAreaField
          id="screen-terms-add"
          label="Terms to add, one a line"
          value={draft}
          onChange={setDraft}
          rows={3}
          placeholder="Project Falcon"
        />
        <p className="m-0 text-xs text-text-muted">
          A term matches whole words, in any case. A pasted line may start with redact or block and a tab to set its own
          action.
        </p>
        {problems.map((p) => (
          <Alert key={p} role="alert" state="danger" text={p} />
        ))}
        <div className="flex flex-wrap items-end justify-end gap-2">
          <div className="w-56">
            <Select
              label="Action"
              value={action}
              onSelect={(value) => {
                const v = oneOf(ACTIONS, value);
                if (v !== null) setAction(v);
              }}
            >
              {ACTIONS.map((a) => (
                <Select.Item key={a} value={a}>
                  {ACTION_LABEL[a]}
                </Select.Item>
              ))}
            </Select>
          </div>
          <Button type="primary" htmlType="button" disabled={busy || !draft.trim()} onClick={() => void add()}>
            Add terms
          </Button>
        </div>
      </div>
      <DraftSearch
        ref={search}
        aria-label="Search terms"
        placeholder="Search terms"
        settle={{ debounceMs: SEARCH_DEBOUNCE_MS }}
        onSearch={setContains}
      />
      {page && page.terms.length === 0 && (
        <p className="m-0 text-sm text-text-muted">
          {contains ? "No term holds this text." : "The list holds no term."}
        </p>
      )}
      {page && page.terms.length > 0 && (
        <ul ref={rows} className="m-0 list-none divide-y divide-border p-0" aria-label="Outbound screen terms">
          {page.terms.map((t) => (
            <li key={t.term_id} className="flex flex-wrap items-center justify-between gap-2 py-2">
              <div className="min-w-0 space-y-1 text-sm">
                <p className="m-0 break-words">{t.term}</p>
                <p className="m-0 text-xs text-text-muted">
                  Added by {t.author} <ListTime time={t.created_at} quiet />
                </p>
              </div>
              <div className="flex items-center gap-2">
                <Badge text={ACTION_LABEL[t.action]} state={t.action === "block" ? "danger" : "warning"} size="sm" />
                <Button
                  type="secondary"
                  htmlType="button"
                  data-key={t.term_id}
                  aria-label={`Remove ${t.term}`}
                  onClick={() => void remove(t)}
                >
                  Remove
                </Button>
              </div>
            </li>
          ))}
        </ul>
      )}
      {page?.next_after && (
        <BusyButton type="secondary" htmlType="button" busy={more} onClick={() => void loadMore()}>
          Load more
        </BusyButton>
      )}
    </div>
  );
}
