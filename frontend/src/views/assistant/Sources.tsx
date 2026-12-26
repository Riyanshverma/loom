import { type MouseEvent, useId } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Popover } from "@clickhouse/click-ui/Popover";
import type { AnswerScope, Citation, Support } from "../../api/assistantChat";
import type { ReadCoverage } from "../../api/knowledge";
import { IconButton } from "../../components/IconButton";
import { CoverageNote } from "../../components/ui/CoverageNote";
import { PopoverTrigger } from "../../components/ui/Menu";
import { TipTarget } from "../../components/ui/TipTarget";
import { Tip } from "../../components/ui/Tooltip";
import { Unavailable } from "../../components/ui/Unavailable";
import { abstentionLines, wrapUpLine } from "../../lib/abstention";
import { displayLink } from "../../lib/displayLink";
import { docsUrl } from "../../lib/docsLinks";
import { listTime, monthYear } from "../../lib/format";
import { isModifiedClick } from "../../lib/graphLink";
import { loadHref, useStore } from "../../lib/state";
import { CITATION, citationKey } from "./AnswerText";

interface Label {
  text: string;
  why: string;
  icon: IconName;
  tone: string;
}

// Where a check looks for each cited source.
const IN_LOOM = "in what Loom holds, in this build's documentation or in what the answer's own reads returned";

/** The label of a finished answer whose check never came back: the connection was lost
 *  after its text, or the page was left while Loom checked it. */
export const NOT_CHECKED: Label = {
  text: "Check didn't finish",
  why: "Loom's check of this answer's sources didn't finish: the connection was lost or the page was left first, so nothing about its sources is known.",
  icon: "info-in-circle",
  tone: "text-text-muted",
};

/**
 * The label of an answer with this support and these citations; null when it has none.
 * When some sources were not found it leads with how many were. `unknownNames` are the op
 * and setting names it wrote that the server neither serves nor documents, which make it
 * unsupported whatever it cites.
 */
export function supportLabel(support: Support, citations: Citation[], unknownNames: string[] = []): Label | null {
  const found = citations.filter((c) => c.verified).length;
  const count = `${found} of ${citations.length} ${citations.length === 1 ? "source" : "sources"} found in Loom`;
  if (support === "none") return null;
  if (support === "unsupported" && unknownNames.length > 0) {
    const names = unknownNames.join(", ");
    return {
      text: `Couldn't confirm: it names ${names}, which this Loom neither serves nor documents`,
      why: "The answer names an operation or setting this Loom has no record of, so it may have made the name up. Check the name before you use it.",
      icon: "warning",
      tone: "text-warn",
    };
  }
  if (support === "supported") {
    const all = found === citations.length;
    return {
      text: all ? "Checked against what Loom holds" : `Partly confirmed: ${count}`,
      why: all
        ? `Loom found each source this answer cites ${IN_LOOM}.`
        : `Loom found ${found} of the ${citations.length} sources this answer cites ${IN_LOOM}; each other source says why.`,
      icon: "check-in-circle",
      tone: "text-text-muted",
    };
  }
  if (support === "unsupported") {
    return citations.length > 0
      ? {
          text: `Couldn't confirm: ${count}`,
          why: `Loom found none of the sources this answer cites ${IN_LOOM}; each source below says why.`,
          icon: "warning",
          tone: "text-warn",
        }
      : {
          text: "Couldn't confirm: it gives no sources",
          why: "This answer looked in Loom but gives no source for what it says, so Loom had nothing to compare it with.",
          icon: "warning",
          tone: "text-warn",
        };
  }
  // "unchecked".
  return citations.length > 0
    ? {
        text: "Sources not checked",
        why: "Loom could not check this answer's sources; each source below says why.",
        icon: "info-in-circle",
        tone: "text-text-muted",
      }
    : {
        text: "Not checked: it cites nothing Loom holds",
        why: "This answer cites nothing: what it read has no rows an answer can cite, a read failed or was refused, or its reads could not be checked.",
        icon: "info-in-circle",
        tone: "text-text-muted",
      };
}

/**
 * One finished answer's label and citations, as the server checked them against Loom with
 * the answer's token. The label follows the answer's `support` (server/assistant/domain/
 * support.py): an answer that makes no claim, such as a greeting or an abstention, has none,
 * and an abstention lists what it searched and each leg it did not (lib/abstention.ts). A
 * document found in Loom links to its page at its source, else to itself in the Library,
 * with its month and year; a memory found opens in the drawer, a docs page on the docs
 * site; a citation not found says why. Under them, the server's sentence for what the
 * answer's reads left out, when they were not complete.
 */
export function Sources({
  citations,
  support,
  unknownNames = [],
  scope,
  answer,
  askAgain,
  blocked = null,
  checkLost = false,
  numbers,
  idPrefix,
  namespace,
  coverage = null,
  clarifying = false,
}: {
  citations: Citation[];
  /** Absent: none came (a server that sends none, or a check that never came back). */
  support?: Support;
  /** The check of this answer's sources never finished: with no support, NOT_CHECKED. */
  checkLost?: boolean;
  unknownNames?: string[];
  /** What the answer's searches covered: an abstention lists it. */
  scope?: AnswerScope;
  answer: number;
  /** "Ask again with sources", offered on an unsupported label. */
  askAgain?: () => void;
  /** Why nothing can be asked now: "Ask again with sources" shows, unavailable. */
  blocked?: string | null;
  /** The number each citation's marker shows in the answer (`citationNumbers`): its row
   *  leads with it, at the id `${idPrefix}-${n}`. */
  numbers?: ReadonlyMap<string, number>;
  idPrefix?: string;
  /** The namespace the answer's conversation is about. */
  namespace?: string | null;
  /** What the answer's reads covered; null from a server that sends none. */
  coverage?: ReadCoverage | null;
  /** The answer asks which reading is meant: its support is none, but it is a question,
   *  not an abstention or an answer cut short, so what it searched, missed or stopped
   *  before is not listed. */
  clarifying?: boolean;
}) {
  const inspect = useStore((s) => s.inspect);
  const openDocument = useStore((s) => s.openDocument);
  const labelId = useId();
  const listId = useId();
  const label = support ? supportLabel(support, citations, unknownNames) : checkLost ? NOT_CHECKED : null;
  // The drawer and the Library read the header's namespace: a memory of a conversation about
  // another opens nothing, as its cards' keys do (cards/linked.tsx), and a document of
  // another loads the Library there.
  const header = useStore((s) => s.identity?.namespace);
  const inHeader = (ns: string | null | undefined) => !ns || !header || ns === header;
  // Where a memory found in Loom opens: in the drawer, any writer's (the wildcard reads it
  // whichever agent, user or session it is filed under).
  const opener = (c: Citation): (() => void) | undefined =>
    c.kind === "memory" && c.verified && c.ref && inHeader(namespace)
      ? () => inspect(c.ref, { agent: "*" })
      : undefined;
  // The namespace a document was read in; a server from before the field names none.
  const docNamespace = (c: Citation) => c.namespace || namespace || header || undefined;
  // A document in this page's namespace opens in place on a plain click; the browser loads
  // any other, and every modified click.
  const openInPlace = (c: Citation) => (e: MouseEvent) => {
    if (isModifiedClick(e) || !inHeader(docNamespace(c))) return;
    e.preventDefault();
    openDocument(c.ref);
  };
  // The rows: in the order their numbers run, each named as the reader knows it; two memory
  // rows that would read the same show their versions.
  const named = citations.map((c) => ({ c, ...sourceName(c) }));
  const count = new Map<string, number>();
  for (const r of named) count.set(r.name, (count.get(r.name) ?? 0) + 1);
  const numberOf = (c: Citation) => numbers?.get(citationKey(c.text));
  const rank = (c: Citation) => numberOf(c) ?? Number.POSITIVE_INFINITY;
  const rows = named
    .map((r) => (r.versioned && (count.get(r.name) ?? 0) > 1 ? { ...r, name: r.versioned } : r))
    .sort((a, b) => rank(a.c) - rank(b.c));
  const lines = support === "none" && scope && !clarifying ? abstentionLines(scope) : null;
  const abstention = lines && (lines.searched !== null || lines.notSearched.length > 0) ? lines : null;
  const gap = !clarifying && coverage?.complete === false && !!coverage.summary;
  const wrapUp = scope && !clarifying ? wrapUpLine(scope) : null;
  if (!label && citations.length === 0 && !abstention && !gap && !wrapUp) return null;
  return (
    <div className="mt-2 space-y-1" data-testid="assistant-sources">
      {label && (
        <div className={`flex flex-wrap items-center gap-1 text-xs ${label.tone}`} data-testid="assistant-support">
          <Icon name={label.icon} size="sm" aria-hidden="true" />
          <span id={labelId}>{label.text}</span>
          <Popover>
            <PopoverTrigger>
              <IconButton
                icon="info-in-circle"
                size="sm"
                label={`Why this label, answer ${answer}`}
                aria-describedby={labelId}
              />
            </PopoverTrigger>
            <Popover.Content align="start" aria-label="Why this label" className="w-[min(320px,90vw)]">
              <p className="text-xs text-text-muted">{label.why}</p>
            </Popover.Content>
          </Popover>
          {askAgain && support === "unsupported" && (
            <Unavailable reason={blocked}>
              <Button type="secondary" htmlType="button" className="ml-1" onClick={askAgain}>
                Ask again with sources
              </Button>
            </Unavailable>
          )}
        </div>
      )}
      {wrapUp && (
        <p className="text-xs text-text-muted" data-testid="assistant-wrapped-up">
          {wrapUp}
        </p>
      )}
      {abstention && (
        <div className="text-xs text-text-muted" data-testid="assistant-abstention">
          {abstention.searched && <p>{abstention.searched}</p>}
          {abstention.notSearched.map((line) => (
            <p key={line}>{line}</p>
          ))}
        </div>
      )}
      {citations.length > 0 && (
        <>
          {/* One label over the rows: a row is its source as the reader knows it. */}
          <p id={listId} className="section-label">
            Sources
          </p>
          <ul className="space-y-1 text-xs" aria-labelledby={listId}>
            {rows.map((r) => {
              const { c } = r;
              const open = opener(c);
              // A document found in Loom reads as its title and the section it cites, then its
              // date's month and year, which its tooltip says is when it was created or last
              // modified.
              const doc = c.kind === "doc" && c.verified && !!c.ref;
              const when = doc ? monthYear(c.date) : "";
              const title = doc && c.title;
              const name = title ? (r.section ? `${title} § ${r.section}` : title) : r.name;
              const detail = r.detail && when && c.dateKind ? `${r.detail}, ${c.dateKind} ${when}` : r.detail;
              const external =
                c.kind === "help" && c.verified && c.ref ? docsUrl(c.ref, c.anchor) : doc ? displayLink(c.link) : null;
              const n = numberOf(c);
              return (
                <li key={c.text} id={n && idPrefix ? `${idPrefix}-${n}` : undefined} className="source-row break-words">
                  {n !== undefined && <span className="text-text-muted">{`${n}. `}</span>}
                  {external ? (
                    // ExternalLink's markup, not the component: Tip passes its trigger a ref
                    // and handlers, which ExternalLink does not forward, and an ExternalLink
                    // that forwards them puts the boot bundle over its budget.
                    <Tip content={detail} disabled={!detail}>
                      <Link href={external} target="_blank" rel="noopener noreferrer" size="sm" className="inline">
                        {name} <span className="sr-only">(opens in a new tab)</span>
                        <Icon name="popout" size="xs" aria-hidden="true" className="inline-block align-middle ml-1" />
                      </Link>
                    </Tip>
                  ) : doc ? (
                    <Tip content={detail} disabled={!detail}>
                      <Link
                        href={loadHref("knowledge", { doc: c.ref }, docNamespace(c))}
                        size="sm"
                        onClick={openInPlace(c)}
                      >
                        {name}
                      </Link>
                    </Tip>
                  ) : open ? (
                    <Tip content={detail} disabled={!detail}>
                      <Link component="button" type="button" size="sm" onClick={open}>
                        {name}
                      </Link>
                    </Tip>
                  ) : (
                    // A tooltip only where it adds something (a kind, a version), and with
                    // it the tab stop that reaches it.
                    <TipTarget tip={detail} disabled={!detail}>
                      <span className={c.verified ? "text-text" : "text-text-muted"}>{name}</span>
                    </TipTarget>
                  )}
                  {when && <span className="text-text-muted">{` · ${when}`}</span>}
                  {c.kind === "live" && c.verified && <span className="text-text-muted">{liveFacts(c)}</span>}
                  {!c.verified && (
                    <span className="text-text-muted">{` · not confirmed${c.reason ? ` (${c.reason})` : ""}`}</span>
                  )}
                  {/* A verified quote: words the answer's own read returned. */}
                  {c.verified && c.quote && (
                    <span className="block text-text-muted" data-testid="assistant-source-quote">
                      “{c.quote}”
                    </span>
                  )}
                </li>
              );
            })}
          </ul>
        </>
      )}
      {gap && <CoverageNote coverage={coverage} />}
    </div>
  );
}

// The `| "<quote>"` a doc, memory or live marker may end with: apart by spaces or tabs, and
// 1 to 2,000 characters holding no double quote or square bracket, as the server parses it.
const QUOTE_SUFFIX = /[ \t]*\|[ \t]*"[^"[\]\n]{1,2000}"[ \t]*$/;

const KINDS: Record<string, string> = {
  memory: "Memory",
  doc: "Document",
  help: "Docs page",
  code: "Code",
  live: "Live operation",
};

/** What a verified live citation's call answered, after its name: how many rows its reply
 *  carried, when they were read, and "partial" when the call did not answer every row. */
function liveFacts(c: Citation): string {
  const rows = c.rowCount ?? 0;
  const read = listTime(c.fetchedAt);
  return ` · ${rows} ${rows === 1 ? "row" : "rows"}${read ? ` · read ${read}` : ""}${c.complete ? "" : " · partial"}`;
}

/** A citation as the reader knows it: a memory's key, a document's address and section, a
 *  docs page, a code path, a SQL query by its first line, a live call by its operation's
 *  title (its operation when it has none); a quote the marker ends with is left out of the
 *  name. `detail` (its tooltip) adds the kind and a memory's version, null where it would
 *  add nothing; `versioned`, a memory's key with its version, tells two rows of one memory
 *  apart; `section`, a document's section, tells two rows of one document apart when they
 *  read as its title. */
export function sourceName(c: Citation): {
  name: string;
  detail: string | null;
  versioned?: string;
  section?: string;
} {
  if (c.kind === "live" && c.operation)
    return { name: c.operationTitle || c.operation, detail: `${KINDS.live} ${c.operation}` };
  if (c.kind === "sql") {
    // The statement's first line tells one query of the answer from another.
    const first =
      c.text
        .replace(/^```sql\s*/i, "")
        .trim()
        .split("\n")[0] ?? "";
    const name = `SQL query: ${first.length > 80 ? `${first.slice(0, 79)}…` : first}`;
    return { name, detail: null };
  }
  if (!new RegExp(`^${CITATION.source}$`).test(c.text)) return { name: c.text, detail: null };
  const body = c.text.slice(1, -1).replace(QUOTE_SUFFIX, "");
  const kind = body.slice(0, body.indexOf(":"));
  const unkinded = body.slice(kind.length + 1);
  const version = kind === "memory" ? /@v(\d+)$/.exec(unkinded)?.[1] : undefined;
  const name = version ? unkinded.slice(0, -(version.length + 2)) : unkinded;
  const detail = version ? `${KINDS[kind]} ${name}, version ${version}` : `${KINDS[kind]} ${name}`;
  if (version) return { name, detail, versioned: `${name}, version ${version}` };
  // A document's address holds no "§", so the first one starts its section.
  const section = kind === "doc" ? /§\s*(.*\S)/.exec(name)?.[1] : undefined;
  return section ? { name, detail, section } : { name, detail };
}
