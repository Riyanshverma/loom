import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import type { Identity } from "../api";
import { listKnowledge, searchKnowledge } from "../api/knowledge";
import { listMemories } from "../api/memory";
import type { ItemTarget } from "../api/stewardship";
import { AgentBadge, NameBadge } from "../components/AgentBadge";
import { toastError } from "../components/Toast";
import { Alert, Loading } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListRow } from "../components/ui/ListRow";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { parseChTime } from "../lib/chTime";
import { errorLine } from "../lib/errorWords";
import { previewValue } from "../lib/format";
import { memoryReviewIssue, type ReviewGroups, targetName } from "../lib/stewardship";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { openButtonRows, useRowNav } from "../lib/useRowNav";
import { queueReadSignal } from "../views/admin/queueReadSignal";
import { StewardshipDialog } from "./StewardshipDialog";

type Kind = ItemTarget["kind"];
type Match = { target: ItemTarget; preview: string; textOnly?: boolean };
type Position = { offset?: number; cursor?: string };
type Page = { matches: Match[]; next?: Position; hint?: string };
type Result = Page | { error: string };

const LIMIT = 12;
const ITEM_TYPES = [
  { value: "memory", label: "Memories" },
  { value: "document", label: "Documents" },
];
// The smallest allowed search_top_k_max is ten. Path pages have their own limit.
const TEXT_LIMIT = 10;

const keyOf = (item: ItemTarget) => (item.kind === "document" ? item.uri : JSON.stringify([item.agent, item.key]));

// A path page can repeat a text match. A new memory can shift a page boundary.
function appendPage(before: Page | null, page: Page): Page {
  const byTarget = new Map<string, Match>();
  for (const row of [...(before?.matches ?? []), ...page.matches]) byTarget.set(keyOf(row.target), row);
  return { ...page, matches: [...byTarget.values()], hint: page.hint ?? before?.hint };
}

async function memories(id: Identity, query: string, signal: AbortSignal, { offset = 0 }: Position): Promise<Page> {
  const page = await listMemories({ ...id, user_id: "-", session_id: "-" }, LIMIT, {
    // A team profile section can be a shared memory. Apply the same scope checks to it.
    include_profile: true,
    fields: ["memory_key", "agent", "user_id", "session_id", "memory_type", "value", "expires_at"],
    previewChars: 160,
    contains: query,
    offset,
    signal,
  });
  const now = Date.now();
  let issue: string | undefined;
  const matches = page.entries.flatMap((row) => {
    // The list marks a pending deletion. Other expiry actions also stop reads.
    const expires = parseChTime(row.expires_at);
    if (
      row.sensitivity === "high" ||
      row.expired ||
      (expires && expires.getTime() <= now) ||
      row.private ||
      row.private_to ||
      (row.namespace && row.namespace !== id.namespace)
    )
      return [];
    // An empty agent and "-" can hold different memories of the same key.
    if (typeof row.agent !== "string" || row.user_id !== "-" || row.session_id !== "-") return [];
    const problem = memoryReviewIssue(row.memory_key, row.agent);
    if (problem) {
      issue ??= problem;
      return [];
    }
    return [
      {
        target: { kind: "memory" as const, key: row.memory_key, agent: row.agent },
        preview: previewValue(row.value, 160),
      },
    ];
  });
  // The server and client can both omit ineligible rows, even an entire page.
  const read = page.rows_read ?? page.entries.length;
  if (page.truncated && !read) return { matches, hint: "Loom could not read the next page. Narrow your search." };
  return {
    matches,
    next: page.truncated ? { offset: offset + read } : undefined,
    hint: query && !matches.length && !offset && !page.truncated ? issue : undefined,
  };
}

async function documents(id: Identity, query: string, signal: AbortSignal, { cursor }: Position): Promise<Page> {
  // A path can be absent from the indexed text. Keep one choice per document even
  // when the search returned several passages.
  const [paths, text] = await Promise.allSettled([
    listKnowledge(id, {
      limit: LIMIT,
      fields: ["namespace", "source_uri", "title"],
      cursor,
      uriContains: query,
      signal,
    }),
    query && !cursor ? searchKnowledge(id, query, TEXT_LIMIT, { filters: { words: true }, signal }) : null,
  ]);
  const page = paths.status === "fulfilled" ? paths.value : null;
  const hits = text.status === "fulfilled" ? text.value : null;
  const matches: Match[] = [];
  // A replica without the path filter returns an unfiltered page and a cursor.
  const listed = page?.rows ?? [];
  const pathRows = page?.ignored_args?.includes("uri_contains")
    ? listed.filter((row) => row.source_uri?.toUpperCase().includes(query.toUpperCase()))
    : listed;
  const byPath = new Set(pathRows.map((row) => row.source_uri));
  for (const row of [...pathRows, ...(hits?.results ?? [])]) {
    // Both a shared copy and a mirror can name a source. Only the server can tell
    // whether this namespace holds the document when an admin assigns it.
    if (!row.source_uri || (row.namespace && row.namespace !== id.namespace)) continue;
    matches.push({
      target: { kind: "document", uri: row.source_uri },
      preview: row.title || "",
      textOnly: !byPath.has(row.source_uri),
    });
  }
  const next = page?.next_cursor;
  const more = next && next !== cursor ? { cursor: next } : undefined;
  // A failed text search must not lose a path match or strand the next page.
  if (paths.status === "rejected") {
    if (!matches.length) throw paths.reason;
    return { matches, hint: "Path search is unavailable. Showing only the top text matches." };
  }
  if (text.status === "rejected") {
    if (!matches.length && !more) throw text.reason;
    return { matches, next: more, hint: "Text search is unavailable. Showing only path matches." };
  }
  return {
    matches,
    next: more,
    hint:
      hits && hits.results.length >= TEXT_LIMIT
        ? "Only the top text matches are shown. Search by path to find a specific document."
        : undefined,
  };
}

/** Only the open picker reads candidates. The assignment form reads the latest owner
 * and interval, including for an item already on the list. */
export function ReviewItemPicker({
  identity,
  groups,
  onClose,
  onSaved,
}: {
  identity: Identity;
  groups?: ReviewGroups;
  onClose: () => void;
  onSaved: (target: ItemTarget, changed: boolean) => void;
}) {
  const [kind, setKind] = useState<Kind>("memory");
  const hintId = useId();
  const [text, setText] = useState("");
  const [before, setBefore] = useState<Page | null>(null);
  const [target, setTarget] = useState<ItemTarget | null>(null);
  const [answer, setAnswer] = useState<Result | null>(null);
  const result = answer ?? before;
  const next = result && "matches" in result ? result.next : undefined;
  const list = useRef<HTMLUListElement | null>(null);
  const nav = useRowNav({ local: true });
  const mountList = useCallback(
    (el: HTMLUListElement | null) => {
      list.current = el;
      nav(el);
    },
    [nav],
  );
  const empty = useRef<HTMLParagraphElement>(null);
  const markShown = useLastPageFocus({
    loading: !answer,
    more: !!next,
    rows: () => openButtonRows(list.current),
    fallback: () => empty.current,
  });
  const [retry, setRetry] = useState(0);
  const query = text.trim();
  const isMemory = kind === "memory";
  const tooLong = Array.from(query).length > (isMemory ? 200 : 2048);
  useEffect(() => {
    if (tooLong) return;
    const controller = new AbortController();
    const { signal } = controller;
    setAnswer(null);
    const timer = window.setTimeout(
      async () => {
        try {
          const page = await (isMemory ? memories : documents)(
            identity,
            query,
            queueReadSignal(signal),
            before?.next ?? {},
          );
          if (!signal.aborted) setAnswer(appendPage(before, page));
        } catch (e) {
          if (signal.aborted) return;
          if (before) {
            toastError("Load more failed", e, { read: true });
            setAnswer(before);
          } else setAnswer({ error: errorLine(e, { read: true }) });
        }
      },
      query && !before ? 250 : 0,
    );
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [identity, isMemory, query, before, retry, tooLong]);

  if (target)
    return (
      <StewardshipDialog
        groups={groups}
        org={identity.org}
        namespace={identity.namespace}
        target={target}
        onClose={onClose}
        onChooseAnother={() => setTarget(null)}
        onSaved={(changed) => onSaved(target, changed)}
      />
    );
  const label = isMemory ? "Search shared memories by key or text" : "Search documents by path or text";
  const switchKind = (value: string) => {
    if (value === kind || (value !== "memory" && value !== "document")) return;
    setBefore(null);
    setKind(value);
  };
  return (
    <Modal
      open
      title="Add for review"
      onOpenChange={(open) => !open && onClose()}
      description="Find the item first. Then choose who checks it and how often."
      className="w-full max-w-[560px]"
    >
      <div className="mt-3 flex flex-col gap-3">
        <ButtonGroup aria-label="Item type" options={ITEM_TYPES} selected={kind} onClick={switchKind} />
        <SearchField
          aria-label={label}
          aria-describedby={hintId}
          placeholder={label}
          value={text}
          onChange={(value) => {
            setBefore(null);
            setText(value);
          }}
        />
        <p id={hintId} className="m-0 text-sm text-text-muted">
          {isMemory
            ? "Only shared memories qualify. Check the writing agent when keys repeat."
            : "Search by any part of the path or by words in the document. Choose a shared copy stored in this namespace."}
        </p>
        {tooLong ? (
          <Alert
            state="danger"
            role="alert"
            text={
              isMemory
                ? "Use up to 200 characters to search for a memory."
                : "Use up to 2,048 characters to search for a document."
            }
          />
        ) : !result ? (
          <Loading label={isMemory ? "Loading shared memories" : "Loading documents"} />
        ) : "error" in result ? (
          <div className="space-y-2">
            <Alert state="danger" role="alert" text={result.error} />
            <Button type="secondary" htmlType="button" onClick={() => setRetry((n) => n + 1)}>
              Retry
            </Button>
          </div>
        ) : !result.matches.length ? (
          <p className="m-0 text-sm" role="status" ref={empty} tabIndex={-1}>
            {next || result.hint
              ? "No eligible items in these results."
              : isMemory
                ? "No shared memories found."
                : "No documents found."}
            {query && !next && " Try a different search."}
          </p>
        ) : (
          <ul ref={mountList} className="m-0 flex list-none flex-col gap-2 p-0">
            {result.matches.map(({ target: item, preview, textOnly }) => (
              <li key={keyOf(item)} className="min-w-0">
                <ListRow>
                  <button
                    data-row-open
                    data-key={keyOf(item)}
                    type="button"
                    className="list-row-open flex max-w-full flex-wrap items-center gap-1 break-all font-medium"
                    onClick={() => setTarget(item)}
                  >
                    {targetName(item)}
                    {item.kind === "memory" &&
                      (item.agent === "" || item.agent === "-" ? (
                        <NameBadge name={item.agent === "-" ? "Default writer" : "Unnamed writer"} quiet />
                      ) : (
                        <AgentBadge agent={item.agent} quiet />
                      ))}
                  </button>
                  {(textOnly || preview) && (
                    <div className="line-clamp-2 break-words text-sm text-text-muted">
                      {textOnly && (preview ? "Text match · " : "Text match")}
                      {preview}
                    </div>
                  )}
                </ListRow>
              </li>
            ))}
          </ul>
        )}
        {!tooLong && result && "matches" in result && result.hint && (
          <p role="status" className="m-0 text-sm text-text-muted">
            {result.hint}
          </p>
        )}
        {!tooLong && result && "matches" in result && (next || before) && (
          <div className="flex flex-wrap items-center gap-2">
            {next && (
              <BusyButton
                type="secondary"
                htmlType="button"
                busy={!answer}
                onClick={() => {
                  markShown(result.matches.map(({ target }) => keyOf(target)));
                  setAnswer(null);
                  setBefore({ ...result });
                }}
              >
                Load more
              </BusyButton>
            )}
            <span role="status" className="text-sm">
              {result.matches.length} shown
            </span>
          </div>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
      </ModalFooter>
    </Modal>
  );
}
