/**
 * Finding a passage inside the Library's documents (`knowledge.search`), each hit cited
 * as an agent would cite it: its document, the revision it was read from and where it
 * sits (lines, a key, pages or slides, a sheet's rows). A hit opens its document, and
 * one whose document names a link at its source has that link beside it. Each hit offers
 * "Report a problem…", which files a report of the revision cited in the place that holds
 * the document. Beside the count, an answer whose response carried a request id offers
 * "Report missing knowledge…", with passages or with none: the report names that response
 * and the documents it served, in the one place searched. An answer that left something
 * out lists the server's notes under the count and never reads as matching nothing; one
 * whose coverage is not complete says why under the passages, in the server's sentence.
 * Each hit says when its item was created at its source, where a copy was synced from
 * and its source's grade. With connected sources picked ("Live sources"), the same call
 * searches them now: their hits and one line per source show under the passages, and
 * nothing of them is stored, on the server or in the browser. One filter row narrows and
 * orders the search (LibraryPassageFilters.tsx), and the facet panel beside it filters by
 * facets and counts their values (LibraryFacets.tsx); a change to either searches again
 * from the first page.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import {
  type Coverage,
  type FacetFieldCounts,
  type Identity,
  type ReadCoverageLeg,
  type KnowledgeHit,
  type KnowledgeLive,
  type KnowledgeSearchResult,
  type LiveSourceRef,
  type SyncedFrom,
  passageFilterFields,
  searchKnowledge,
  searchKnowledgeLive,
} from "../api";
import { type NewReportSearch, searchReference } from "../api/reports";
import { NOT_ANSWERED, pastCoverage, SINCE } from "../lib/pastTimeWords";
import { Alert } from "../components/ui/Alert";
import { AuthorityBadge, CreatedAt, RerankScore } from "../components/ReadEvidence";
import { BusyButton } from "../components/ui/BusyButton";
import { CoverageNote } from "../components/ui/CoverageNote";
import { DegradedNotes } from "../components/ui/DegradedNotes";
import {
  DiscussionCitation,
  DiscussionCitationLink,
  DiscussionExcerpt,
  discussionLabel,
  LowConfidenceLine,
} from "../components/DiscussionCitation";
import { ExternalLink } from "../components/ui/ExternalLink";
import { ListRow } from "../components/ui/ListRow";
import { ListTime } from "../components/ui/ListTime";
import { TipTarget } from "../components/ui/TipTarget";
import { Tip } from "../components/ui/Tooltip";
import { ReportMissingButton, ReportProblemButton } from "../flows/ReportProblemButton";
import { citedLink } from "../lib/discussion";
import { displayLink } from "../lib/displayLink";
import { andList, relativeTime, truncate } from "../lib/format";
import { parseChTime } from "../lib/chTime";
import {
  type RefusedSearchControl,
  cursorFiltersChanged,
  errorLine,
  humanizeError,
  refusedSearchControl,
  topKLimit,
} from "../lib/errorWords";
import { citation } from "../lib/locator";
import { isCollectionName } from "../lib/namespace";
import { NO_MATCH, SEVERAL_PLACES, TIE_LINE } from "../lib/passageWords";
import { ARCHIVED, archivedLine } from "../lib/sourceArchive";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { usePlaceSources } from "../lib/usePlaceSources";
import { useRowNav } from "../lib/useRowNav";
import { MAYBE_DELETED } from "./DocumentAtTime";
import { facetTypes, LibraryFacets, personGroupingRefusal, useCountedFields, useFacetFields } from "./LibraryFacets";
import { PassageFilterRow, passageFiltersSent, usePassageFilters } from "./LibraryPassageFilters";
import { LiveSourcePicker, LiveSourceResults } from "./LiveSourcePicker";

// The passages a search lists first, and how many more each "Show more" adds.
const TOP_K = 10;
// The most hits a Show more asks for. A server whose `search_top_k_max` setting is lower
// refuses past it and names its limit (`topKLimit`), which bounds Show more from then on.
const MAX_TOP_K = 100;

// A change to the filter row is sent this long after the last one, so typing an exact text
// sends one search.
const FILTER_DEBOUNCE_MS = 250;
// Said in place of the hits when filters are on and none matched, with "Clear filters".
const NO_MATCH_FILTERED = "No passage matches these filters.";
// Said of an answer from a server that did not read a filter sent.
const NOT_ALL_APPLIED = "Not every filter was applied. Search again.";

// What a hit shows of its passage; the document holds the rest.
const EXCERPT_CHARS = 280;

function excerpt(text: string): string {
  return truncate(text.replace(/\s+/g, " ").trim(), EXCERPT_CHARS);
}

/** What the facet panel shows of an answer: its counts and their coverage leg. */
interface Counted {
  counts: Record<string, FacetFieldCounts> | null;
  leg: ReadCoverageLeg | null;
}

function countedOf(found: KnowledgeSearchResult): Counted {
  return {
    counts: found.facet_counts ?? null,
    leg: readLegs(found)?.find((l) => l.leg === "facet_counts") ?? null,
  };
}

/** The legs of an answer's block of the sources read; undefined at a record time, whose
 *  block names none, and from a server that sends none. */
function readLegs(found: KnowledgeSearchResult): ReadCoverageLeg[] | undefined {
  return found.coverage && "legs" in found.coverage ? found.coverage.legs : undefined;
}

/** What the hits on screen answer: the query, how many were asked for, whether asking for
 *  more found none, and what the filter row sent with it. */
interface Asked {
  query: string;
  topK: number;
  done: boolean;
  /** A filter was sent: no hit is then "No passage matches these filters." */
  filtered: boolean;
  /** Ordered by date: paged by the answer's cursor, not by asking for more. */
  recent: boolean;
  /** The server named a filter sent among the fields it ignored. */
  stale: boolean;
}

/** The status line: what the hits on screen are. While more may be behind them (a read
 *  that asked for more has not come back with none new), they are the best so far. An
 *  answer that left something out (`partial`) and lists nothing is a count of none, never
 *  a claim that nothing matches; one that left a filter out counts nothing. */
function countText(hits: KnowledgeHit[] | null, asked: Asked, partial: boolean): string {
  if (hits === null || asked.stale) return "";
  const passages = `${hits.length} passage${hits.length === 1 ? "" : "s"}`;
  if (hits.length === 0) return partial ? passages : asked.filtered ? NO_MATCH_FILTERED : NO_MATCH;
  if (asked.recent) return `${passages}, newest first`;
  if (!asked.done) return hits.length === 1 ? "The best passage" : `The best ${hits.length} passages`;
  return passages;
}

// The methods that rank a search's vector leg, by the settings dialog's names without
// the gloss on brute force, the approximate one first.
const METHOD_LABELS = [
  ["hnsw", "HNSW index"],
  ["brute_force", "Brute force"],
] as const;

// Why a search ranked a namespace by brute force rather than by its method, for each word
// the server sends. A word a later server sends has none and is not shown.
const SKIP_WORDS = new Map([
  ["building", "index building"],
  ["merging", "index merging"],
  ["filtered", "filtered search"],
  ["permission", "label removals"],
  ["page_size", "large page"],
  ["version_resolved", "past record time"],
  ["requested", "brute force requested"],
  ["unverified", "index not verified"],
  ["failed", "index failed"],
  ["cold", "index not loaded"],
  ["below_min_size", "below graph minimum"],
]);

// What ranks a search's lexical leg: a namespace's stored term counts, or its chunks'
// text. A word a later server sends has no label and is not shown.
const LEXICAL_LABELS = [
  ["postings", "Postings"],
  ["text", "Text"],
] as const;

/** What ranked the vector leg of the search on screen, and why any namespace was scanned
 *  rather than ranked by its method (in a search of several places, with the place), then
 *  what ranked its lexical leg; "" for a search with neither leg and for a server that does
 *  not say. Engine detail: the count holds it behind a tip, for whoever asks. */
function methodText(found: KnowledgeSearchResult, placeLabel?: (namespace: string) => string): string {
  const ranked = found.vector_methods ?? [];
  const methods = METHOD_LABELS.filter(([method]) => ranked.includes(method)).map(([, label]) => label);
  const why = (found.vector_index_skipped ?? []).flatMap((skip) => {
    const words = SKIP_WORDS.get(skip.reason);
    return words ? [placeLabel ? `${words} in ${placeLabel(skip.namespace)}` : words] : [];
  });
  const lexical = LEXICAL_LABELS.filter(([method]) => found.lexical_methods?.includes(method)).map(
    ([, label]) => label,
  );
  return [
    methods.length ? `Vector search method: ${andList(methods)}${why.length ? ` (${why.join(", ")})` : ""}.` : "",
    lexical.length ? `Lexical search method: ${andList(lexical)}.` : "",
    rerankText(found),
  ]
    .filter(Boolean)
    .join(" ");
}

/** The reranker of the answer: who ordered its head, else the server's sentence for one it
 *  skipped, shown as sent; "" when the answer names none. */
function rerankText(found: KnowledgeSearchResult): string {
  if (found.reranked_by) return `Reranked by ${found.reranked_by}.`;
  const rerank = readLegs(found)?.find((leg) => leg.leg === "knowledge")?.rerank;
  return rerank?.state === "skipped" ? (rerank.words ?? "") : "";
}

/** A hit's name among the others: its document and its chunk. */
function hitKey(h: KnowledgeHit): string {
  // Two places can hold the same address.
  return `${h.namespace ?? ""}/${h.source_uri}#${h.chunk_idx}`;
}

/** The last path segment of a source URI, its document's short name. */
function shortName(uri: string): string {
  return (
    uri
      .replace(/[?#].*$/, "")
      .replace(/\/+$/, "")
      .split("/")
      .pop() || uri
  );
}

/** Where an imported copy is from and how old its text is at most: its source, and
 *  `synced_at` (an assigned source's last verified turn, an MCP worker copy's last read
 *  that matched its text), never later than now, whatever the two clocks say. A copy
 *  whose source is not syncing says so: its text may be behind the source's. */
function fromText(synced: SyncedFrom, notSyncing: boolean): string {
  const at = parseChTime(synced.synced_at);
  const checked = at ? relativeTime(new Date(Math.min(at.getTime(), Date.now())).toISOString()) : "";
  return [
    synced.name && `synced from ${synced.name}`,
    checked ? `checked ${checked}` : "last check unknown",
    notSyncing && "source not syncing",
  ]
    .filter(Boolean)
    .join(", ");
}

/** What a search reads: this place, a collection and the collections inside it, or every
 *  place (how many once the places are known). `notSearched`: the places it leaves out, or
 *  the collections inside that the last answer left out. */
function hint(
  everywhere: boolean,
  waiting: boolean,
  places: number,
  notSearched: number,
  tagged: boolean,
  collection: boolean,
): string {
  const where = !everywhere
    ? collection
      ? "this collection and the collections inside it"
      : "this place"
    : waiting
      ? "every place you read"
      : `${places} place${places === 1 ? "" : "s"}`;
  const left =
    notSearched <= 0 || (everywhere && waiting)
      ? ""
      : everywhere
        ? `; ${notSearched} other place${notSearched === 1 ? " is" : "s are"} not searched`
        : `; ${notSearched} collection${notSearched === 1 ? "" : "s"} inside ${notSearched === 1 ? "is" : "are"} not searched`;
  // With "All of these tags" on, the list's tags narrow the search too.
  return tagged
    ? `Searches the documents in ${where} that carry every tag chosen${left}.`
    : `Searches every document in ${where}, whatever the tag filter${left}.`;
}

const NO_TAGS: string[] = [];

/** The panel's id, for the toggle in the Library's toolbar that opens it (`aria-controls`). */
export const PASSAGES_PANEL_ID = "library-passages";

/** The open panel below the Library's toolbar; its toggle is the toolbar's. */
export function LibraryPassages({
  identity,
  namespaces = [],
  waiting = false,
  everywhere = false,
  unavailable = null,
  notSearched = 0,
  nested = false,
  placeLabel,
  navEnabled,
  knownAsOf = null,
  tags = NO_TAGS,
  onCoverage,
  onHitsShown,
  onOpen,
}: {
  identity: Pick<Identity, "org" | "namespace">;
  /** The other places searched beside `identity`'s, in a search everywhere. */
  namespaces?: string[];
  /** The places to search are still being read: a search waits for them. */
  waiting?: boolean;
  /** A search of every place the person reads, whatever is known of them yet. */
  everywhere?: boolean;
  /** Why the places to search are not known (the list's read failed): a search says it. */
  unavailable?: string | null;
  /** Places a search everywhere leaves out (refused, past the most one read takes). */
  notSearched?: number;
  /** The place is a collection with collections inside it the person reads: its search
   *  reads them too. */
  nested?: boolean;
  /** A place's name, for the hits of a search of several: each says where it is. */
  placeLabel?: (namespace: string) => string;
  /** The arrows move through the hits (off while a dialog is open). */
  navEnabled: boolean;
  /** The record time the search reads at; null searches the documents as they are now. */
  knownAsOf?: string | null;
  /** The tags chosen in the Library's list, as its documents store them: "All of these
   *  tags" searches the documents that carry every one. */
  tags?: string[];
  /** Told the coverage of the answer on screen; null when it has none. */
  onCoverage?: (coverage: Coverage | null) => void;
  /** Told whether hits show, so the list below hands its row keys over to them. */
  onHitsShown: (shown: boolean) => void;
  /** Open the document a hit is from, in the place it is in. */
  onOpen: (sourceUri: string, namespace?: string) => void;
}) {
  const { org, namespace: home } = identity;
  // One object per place: the filter row is drawn again only when it changes.
  const place = useMemo(() => ({ org, namespace: home }), [org, home]);
  const [query, setQuery] = useState("");
  // The answer on screen: its hits, how their legs were ranked, what the live sources it
  // named answered (null: it named some and holds no live section), and its facet counts,
  // which a later page keeps from the first.
  const [answer, setAnswer] = useState<
    (KnowledgeSearchResult & { live?: KnowledgeLive | null; counted?: Counted }) | null
  >(null);
  const hits = answer?.results ?? null;
  // Each hit names its place where the answer spans several: a search everywhere, or a
  // collection's, which reads the collections inside it.
  const spans = [...(hits ?? []), ...(answer?.vector_index_skipped ?? [])].some(
    (h) => h.namespace && h.namespace !== home,
  );
  const placeOf = everywhere || spans ? placeLabel : undefined;
  // What a report of missing knowledge says of the last response; null when that response
  // cannot be reported (none yet, it failed, it carried no request id, a record time).
  const [unfound, setUnfound] = useState<NewReportSearch | null>(null);
  // What the hits on screen answer: the query searched, how many were asked for, and
  // whether asking for more found none (the op keeps one hit per section, so a short
  // answer is no sign that nothing is left).
  const [asked, setAsked] = useState<Asked>({
    query: "",
    topK: TOP_K,
    done: false,
    filtered: false,
    recent: false,
    stale: false,
  });
  // The filter row and the facet fields counted, and what a search sends for them. The
  // place's source list is read once, for the fields its sources declare and the live
  // source picker; a search at a record time takes neither, so it is not read for one.
  const filters = usePassageFilters();
  const placeSources = usePlaceSources(org, home, !!knownAsOf);
  const facetFields = useFacetFields(org, home, placeSources.read);
  const counting = useCountedFields(facetFields, `${org}\n${home}`);
  const types = useMemo(() => facetTypes(facetFields), [facetFields]);
  const sent = passageFiltersSent(filters.state, tags, !!knownAsOf, { counted: counting.counted, types });
  const sentKey = JSON.stringify(passageFilterFields(sent));
  // The server's words for a refused search, and the control its code names.
  const [refused, setRefused] = useState<{ control: RefusedSearchControl; text: string } | null>(null);
  // The most hits a search asks for: MAX_TOP_K, or the server's lower setting once it named it.
  const [mostTopK, setMostTopK] = useState(MAX_TOP_K);
  const [busy, setBusy] = useState(false);
  // The search running reads a later page of the answer on screen, and counts nothing.
  const [paging, setPaging] = useState(false);
  // The search running names live sources.
  const [liveBusy, setLiveBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The live sources picked, in the order picked, and the org they were picked in; kept
  // in no browser store.
  const [picked, setPicked] = useState<{ org: string; sources: LiveSourceRef[] }>({ org, sources: [] });
  // The picks of another org are none of this one's.
  const here = picked.org === org ? picked.sources : [];
  const selection = here.filter((s) => s.namespace === home || namespaces.includes(s.namespace));
  // A picked source whose place is no longer searched is dropped. A search at a record
  // time reads one place and takes no live source: the picks wait for the time to clear.
  // While the places are not known none is named, and the picks wait for them.
  const kept = knownAsOf || waiting || unavailable ? here : selection;
  if (picked.org !== org || kept.length !== picked.sources.length) setPicked({ org, sources: kept });
  const live = knownAsOf ? [] : selection;
  const searching = useRef<AbortController | null>(null);
  // The places the hits on screen were searched in.
  const searchedFor = useRef("");
  // A search still running when the panel goes (another place) is dropped, and the
  // coverage reported for its hits goes with them.
  const reportCoverage = useRef(onCoverage);
  reportCoverage.current = onCoverage;
  useEffect(
    () => () => {
      searching.current?.abort();
      reportCoverage.current?.(null);
    },
    [],
  );
  const shown = !!hits?.length;
  const rowNav = useRowNav({ enabled: navEnabled && shown });
  const listEl = useRef<HTMLOListElement | null>(null);
  const fieldEl = useRef<HTMLInputElement | null>(null);
  const entryEl = useRef<HTMLSpanElement | null>(null);
  // Opened from the toolbar, which stays at the top as the list scrolls: the field takes
  // the focus, which brings the panel into view wherever the list was.
  useEffect(() => {
    fieldEl.current?.focus();
  }, []);
  const nav = useCallback(
    (el: HTMLOListElement | null) => {
      rowNav(el);
      listEl.current = el;
    },
    [rowNav],
  );
  useEffect(() => {
    onHitsShown(shown);
    return () => onHitsShown(false);
  }, [shown, onHitsShown]);

  // The search last asked for: run again on the new places when they change, or once they
  // are known, so the hits always answer the places named.
  const want = useRef<string | null>(null);
  // A search asked for while the places were still being read.
  const parked = useRef(false);
  const placesKey = [
    identity.org,
    everywhere ? "everywhere" : "here",
    knownAsOf ?? "",
    identity.namespace,
    ...namespaces,
  ].join("\n");
  // The entry leaves with its reference: a focus on it goes to the query.
  const dropUnfound = () => {
    if (entryEl.current?.contains(document.activeElement)) fieldEl.current?.focus();
    setUnfound(null);
  };
  // `cursor` reads the page after the hits on screen, for the same query and filters.
  const search = async (q: string, topK: number, cursor?: string) => {
    if (!q) return;
    want.current = q;
    searching.current?.abort();
    // A later page of the answer on screen, by its cursor or as more of its hits, asks no
    // facet counts: no ranking moves them, so the first page's stay.
    const later = !!cursor || topK > TOP_K;
    // Parked until the places are known; said, not spun, when they could not be read. Hits of
    // other places would read as these places' answer, so they go.
    parked.current = waiting || !!unavailable;
    setBusy(!unavailable);
    setPaging(later);
    // A parked search sends nothing yet.
    setLiveBusy(!parked.current && live.length > 0);
    setError(unavailable ?? null);
    setRefused(null);
    if (parked.current) {
      setAnswer(null);
      dropUnfound();
      onCoverage?.(null);
      return;
    }
    // Hits of other places do not stand for these: a failure here keeps only these places'.
    // Their coverage goes with them: it describes the answer that left the screen. So does
    // the reference to their search, which a report would file in the place now shown.
    if (searchedFor.current !== placesKey) {
      setAnswer(null);
      dropUnfound();
      onCoverage?.(null);
    }
    searchedFor.current = placesKey;
    const ctrl = new AbortController();
    searching.current = ctrl;
    const sending = later ? { ...sent, facetCounts: [], ...(cursor ? { cursor } : {}) } : sent;
    // The `X-Request-Id` of this search's response, which a report of it names.
    let requestId = "";
    const onRequestId = (id: string) => {
      requestId = id;
    };
    try {
      const found = live.length
        ? await searchKnowledgeLive(identity, q, topK, {
            signal: ctrl.signal,
            // Every picked source is in a place the request reads: `selection` holds no other.
            namespaces,
            liveSources: live,
            filters: sending,
            onRequestId,
          })
        : await searchKnowledge(identity, q, topK, {
            signal: ctrl.signal,
            namespaces,
            filters: sending,
            onRequestId,
            ...(knownAsOf ? { knownAsOf } : {}),
          });
      // No block: today's passages from a server that did not read the time.
      if (knownAsOf && !found.coverage) throw new Error(NOT_ANSWERED);
      if (!ctrl.signal.aborted) {
        onCoverage?.(pastCoverage(found.coverage));
        // A server a release behind names the filters it did not read: its hits are not the
        // filtered ones, so none is shown, and a page it answered is no next page.
        const fields = passageFilterFields(sending);
        const stale = (found.ignored_args ?? []).some((name) => name in fields);
        const before = new Set(q === asked.query ? (hits ?? []).map(hitKey) : []);
        const added = found.results.some((h) => !before.has(hitKey(h)));
        // A later page keeps the counts of the first, which it did not ask for.
        const counted = later ? answer?.counted : countedOf(found);
        // A page added by cursor keeps the notes of the pages before it: the list on screen
        // is theirs too.
        setAnswer(
          stale
            ? { ...found, results: [], counted }
            : cursor
              ? {
                  ...found,
                  results: [...(hits ?? []), ...found.results],
                  degraded: [...(answer?.degraded ?? []), ...(found.degraded ?? [])],
                  counted,
                }
              : { ...found, counted },
        );
        // The last response alone: after a page by cursor, that page's id, notes and hits.
        // A report is filed in this place, and a hit's address names no namespace: a hit of a
        // collection inside would be read as this place's document of that address. An
        // answer that left a filter out is not reported.
        if (requestId && !knownAsOf && !stale)
          setUnfound(
            searchReference(requestId, "knowledge.search", {
              ...found,
              results: found.results.filter((h) => !h.namespace || h.namespace === home),
            }),
          );
        else dropUnfound();
        setAsked({
          query: q,
          topK,
          done: topK > TOP_K && !added,
          // The fields counted narrow nothing.
          filtered: Object.keys(fields).some((name) => name !== "facet_counts"),
          recent: !!sent.recent,
          stale,
        });
      }
    } catch (e) {
      if (ctrl.signal.aborted) return;
      // The cursor was made for other filters: the list starts again from its first page.
      if (cursor && cursorFiltersChanged(e)) {
        void search(q, TOP_K);
        return;
      }
      // A Show more past the server's setting: its most is asked for instead, if the hits on
      // screen are fewer, and no more is offered after it.
      const most = topKLimit(e);
      if (most !== null && most < topK) {
        setMostTopK(most);
        if (most > asked.topK) void search(q, most);
        return;
      }
      // A namespace read denies person grouping: the fields counted change, and the filter
      // row's change searches once more without them.
      const personRefusal = personGroupingRefusal(e);
      if (personRefusal && counting.personRefused(personRefusal)) return;
      // A report names a response, and the last one failed.
      dropUnfound();
      // The hits it would have replaced stay (a failed Show more, say).
      const control = refusedSearchControl(e);
      if (control) setRefused({ control, text: errorLine(e, { read: true }) });
      else setError(humanizeError(e, { read: true }));
    } finally {
      if (!ctrl.signal.aborted) setBusy(false);
    }
  };

  // The search of the latest render: one that starts after a wait reads the places, the
  // picks and the filters on screen then, not those of the render that asked for it.
  const latestSearch = useRef(search);
  latestSearch.current = search;

  // Runs when the places change or arrive (the search reads the latest render's).
  useEffect(() => {
    if (!want.current) return;
    if (searchedFor.current === placesKey && !parked.current && !waiting && !unavailable) return;
    void search(want.current, TOP_K);
  }, [placesKey, waiting, unavailable]);

  // A change to the filter row drops the answer on its way, which is for the filters before,
  // and searches the query on screen again from its first page.
  const filtersSeen = useRef(sentKey);
  useEffect(() => {
    if (filtersSeen.current === sentKey) return;
    filtersSeen.current = sentKey;
    if (!want.current) return;
    searching.current?.abort();
    setBusy(true);
    setPaging(false);
    const timer = setTimeout(() => void latestSearch.current(want.current ?? "", TOP_K), FILTER_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [sentKey]);

  // A search by date is paged by its cursor. More may be behind any other answer until
  // asking for more adds none, up to the most the op lists. An answer that left a filter
  // out offers no more of itself.
  const nextCursor = asked.recent ? (answer?.next_cursor ?? null) : null;
  const more = !asked.stale && (asked.recent ? !!nextCursor : !!hits?.length && !asked.done && asked.topK < mostTopK);
  // The last Show more removes the button that held the focus: it goes to the first hit
  // that read added, else the last hit, else the field.
  const markShown = useLastPageFocus({
    loading: busy,
    more,
    rows: () =>
      Array.from(listEl.current?.querySelectorAll<HTMLElement>("[data-hit-key]") ?? [], (el) => [
        el.dataset.hitKey ?? "",
        el,
      ]),
    fallback: () => fieldEl.current,
  });
  // The answer carries a note, or its coverage is not complete: part of it is missing.
  const partial = (answer?.degraded ?? []).length > 0 || answer?.coverage?.complete === false;
  const count = countText(hits, asked, partial);
  // A partial answer with no hit blames no filter, nor does one that left a filter out.
  const noMatchFiltered = hits?.length === 0 && asked.filtered && !partial && !asked.stale;
  // Beside the count of the hits it ranked; a search that found none says only that.
  const method = shown && answer ? methodText(answer, placeOf) : "";
  // That the lexical leg's last score was a tie cut by meaning, which says why these hits:
  // in the count's words. A leg a later server names as tied adds nothing.
  const tie = shown && answer?.tie_shortlisted_legs?.includes("lexical") ? `. ${TIE_LINE}` : "";

  // Built once per answer, not per keystroke in the field above it.
  const list = useMemo(
    () =>
      hits && (
        <ol
          ref={nav}
          // Dimmed while the next answer is read.
          className={`space-y-2 ${busy ? "opacity-60" : ""}`}
          aria-label="Passages found"
          aria-busy={busy || undefined}
        >
          {hits.map((h, i) => {
            const cited = citation(h);
            const synced = h.synced_from;
            // A passage is headed by its document's title, else its address's last part.
            const name = h.title || shortName(h.source_uri);
            // The whole address too, so two documents of one name tell apart; an imported
            // copy's address is a hash, which tells a reader nothing.
            const address = !synced && name !== h.source_uri ? h.source_uri : "";
            const from = synced ? fromText(synced, h.use_guidance?.freshness?.source === "not_syncing") : "";
            // Only a link that passed the check becomes an `href`.
            const said = h.discussion ?? null;
            // A meeting's or chat's passage opens where it was said; the row's link is not
            // shown again when it is that one (a recording a search gave the hit as its link).
            const turnHref = said ? citedLink(said, h.source_link)?.href : undefined;
            const link = displayLink(h.source_link);
            const sourceShown = link && link !== turnHref ? link : null;
            const dated = parseChTime(h.source_modified_at) ? h.source_modified_at : null;
            // A key the citation already names is not named again.
            const matched = (h.keys_matched ?? []).filter((k) => k !== h.locator?.key_path);
            // A passage of an archived source or place: its date and its replacements.
            const lifecycle = h.use_guidance?.lifecycle;
            const archived = lifecycle?.status === "archived" ? archivedLine(lifecycle) : "";
            const excerptId = `${PASSAGES_PANEL_ID}-excerpt-${i}`;
            return (
              <li key={hitKey(h)}>
                <ListRow>
                  <button
                    type="button"
                    data-row-open=""
                    data-hit-key={hitKey(h)}
                    // Named by what the row shows but the excerpt, which is its description.
                    aria-label={[
                      `Open ${h.title || h.source_uri}`,
                      h.title && address,
                      from,
                      h.section,
                      said ? discussionLabel(said) : "",
                      placeOf && h.namespace ? `in ${placeOf(h.namespace)}` : "",
                      cited,
                      matched.length ? `matched ${matched.join(", ")}` : "",
                      h.since === "changed" ? SINCE.changed.text : "",
                      h.restored_since ? MAYBE_DELETED : "",
                      archived,
                    ]
                      .filter(Boolean)
                      .join(", ")}
                    aria-describedby={excerptId}
                    onClick={() => onOpen(h.source_uri, h.namespace || undefined)}
                    className="list-row-open block w-full"
                  >
                    <span className="flex flex-wrap items-center gap-2 text-sm">
                      <span className="font-medium break-all">{name}</span>
                      {address && <span className="min-w-0 truncate font-mono text-xs text-text-muted">{address}</span>}
                      {from && <span className="text-text-muted">{from}</span>}
                      {h.section && <span className="text-text-muted">{h.section}</span>}
                      {said && <DiscussionCitation discussion={said} />}
                      {placeOf && h.namespace && <span className="text-text-muted">in {placeOf(h.namespace)}</span>}
                      {cited && <Badge size="sm" state="neutral" text={cited} />}
                      {h.since === "changed" && (
                        <Badge size="sm" state={SINCE.changed.state} text={SINCE.changed.text} />
                      )}
                      {h.restored_since && <Badge size="sm" state="warning" text={MAYBE_DELETED} />}
                      {/* Inside the open button: no tab stop; the tooltip opens on hover and
                          the button's name carries its text. */}
                      {archived && (
                        <Tip content={archived} describes={false}>
                          <span className="inline-flex shrink-0 list-row-control">
                            <Badge size="sm" state="warning" text={ARCHIVED} aria-hidden="true" />
                          </span>
                        </Tip>
                      )}
                      {matched.map((k) => (
                        <Badge key={k} size="sm" state="neutral" text={k} />
                      ))}
                    </span>
                    <span id={excerptId} className="mt-1 line-clamp-2 text-sm text-text-muted">
                      {said?.low_confidence_spans.length ? (
                        <DiscussionExcerpt content={h.content} discussion={said} max={EXCERPT_CHARS} />
                      ) : (
                        excerpt(h.content)
                      )}
                    </span>
                  </button>
                  {/* Beside the open button, never inside it: the row opens the document in
                      Loom, the link opens it at its source. */}
                  <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-muted">
                    {dated && (
                      <span>
                        Source date <ListTime time={dated} quiet />
                      </span>
                    )}
                    <CreatedAt time={h.created_at} />
                    <AuthorityBadge authority={h.authority} />
                    <RerankScore score={h.rerank_score} />
                    {said && <LowConfidenceLine content={h.content} discussion={said} />}
                    {said && (
                      <DiscussionCitationLink
                        discussion={said}
                        sourceLink={h.source_link}
                        name={name}
                        id={`${PASSAGES_PANEL_ID}-turn-${i}`}
                      />
                    )}
                    {sourceShown && (
                      <ExternalLink href={sourceShown} size="sm" className="list-row-control">
                        Source link<span className="sr-only">{`: ${name}`}</span>
                      </ExternalLink>
                    )}
                    {/* A hit carries the revision it was read from and no `doc_id`: the
                        dialog reads that from the document, in the place the hit is in. */}
                    <span className="list-row-control">
                      <ReportProblemButton
                        place={{ org, namespace: h.namespace || home }}
                        // A collection by its title in the role's reason; a namespace by its address.
                        placeName={
                          isCollectionName(h.namespace || home) ? placeLabel?.(h.namespace || home) : undefined
                        }
                        target={{ kind: "document", uri: h.source_uri }}
                        name={name}
                        read={{ write: { kind: "document", docId: "", revision: h.revision ?? 0 } }}
                      />
                    </span>
                  </div>
                </ListRow>
              </li>
            );
          })}
        </ol>
      ),
    [hits, busy, nav, onOpen, placeOf, placeLabel, org, home],
  );

  return (
    <section id={PASSAGES_PANEL_ID} aria-label="Find a passage" className="mb-4 rounded-sm border border-border p-3">
      <div className="space-y-3">
        <p id={`${PASSAGES_PANEL_ID}-hint`} className="text-xs text-text-muted">
          {/* No claim of what it searches while the places could not be read. */}
          {!unavailable &&
            (knownAsOf
              ? "Searches the passages this place held at the time set. "
              : `${hint(
                  everywhere,
                  waiting,
                  namespaces.length + 1,
                  everywhere ? notSearched : (answer?.namespaces_skipped?.length ?? 0),
                  !!sent.tagsEvery?.length,
                  nested,
                )} `)}
          Each passage is cited by the revision it was read from and its place.
        </p>
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void search(query.trim(), TOP_K);
          }}
        >
          <div className="min-w-0 flex-1">
            <SearchField
              ref={fieldEl}
              value={query}
              onChange={setQuery}
              placeholder="What the passage says or names, e.g. retention period"
              aria-label="Passage to find"
              aria-describedby={
                refused?.control === "query"
                  ? `${PASSAGES_PANEL_ID}-hint ${PASSAGES_PANEL_ID}-refused`
                  : `${PASSAGES_PANEL_ID}-hint`
              }
            />
            {refused?.control === "query" && (
              <p id={`${PASSAGES_PANEL_ID}-refused`} role="alert" className="mt-1 text-xs text-danger">
                {refused.text}
              </p>
            )}
          </div>
          <BusyButton type="secondary" htmlType="submit" disabled={!query.trim()} busy={busy}>
            Find
          </BusyButton>
        </form>
        <PassageFilterRow
          place={place}
          state={filters.state}
          set={filters.set}
          tags={tags}
          pastTime={!!knownAsOf}
          refused={refused}
        />
        {!knownAsOf && (
          <LibraryFacets
            read={facetFields}
            onRetryRead={placeSources.retry}
            counted={counting.counted}
            onToggleCount={counting.toggle}
            note={counting.note}
            picksText={filters.state.facets}
            onPicksText={(facets) => filters.set({ facets })}
            counts={asked.stale ? null : (answer?.counted?.counts ?? null)}
            leg={answer?.counted?.leg ?? null}
            searching={busy && !paging && !!want.current}
            onRetry={() => void search(want.current ?? "", TOP_K)}
            personOff={counting.personOff}
          />
        )}
        {!knownAsOf && (
          <LiveSourcePicker
            org={org}
            places={[home, ...namespaces]}
            own={placeSources.read}
            placeLabel={placeLabel}
            // The picks held count toward the most, and a change keeps them.
            picked={kept}
            onChange={(sources) => setPicked({ org, sources })}
          />
        )}
        {error && <Alert role="alert" state="danger" text={error} />}
        {asked.stale && hits && <Alert role="alert" state="warning" text={NOT_ALL_APPLIED} />}
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {/* In the page from the start, so a screen reader announces each new count. */}
          <p role="status" className="text-xs text-text-muted">
            {busy && liveBusy ? (
              "Searching live sources"
            ) : (
              <>
                {method ? (
                  <TipTarget tip={method} underline>
                    {count}
                  </TipTarget>
                ) : (
                  count
                )}
                {tie}
              </>
            )}
          </p>
          {noMatchFiltered && (
            <Button
              type="empty"
              htmlType="button"
              onClick={() => {
                // The button leaves with the filters: focus goes to the query.
                fieldEl.current?.focus();
                filters.clear();
              }}
            >
              Clear filters
            </Button>
          )}
          {/* One entry for an answer with hits and for one with none: this row is the
              panel's empty state. A report belongs to one place: a collection's search,
              the collections inside it included, is one, and under a search everywhere
              the entry is unavailable and says why. */}
          {unfound && (
            <span ref={entryEl} className="ml-auto">
              <ReportMissingButton
                place={{ org, namespace: home }}
                search={unfound}
                unavailable={namespaces.length > 0 ? SEVERAL_PLACES : null}
              />
            </span>
          )}
        </div>
        <DegradedNotes notes={answer?.degraded ?? []} />
        {shown && list}
        {more && hits && (
          <BusyButton
            type="secondary"
            htmlType="button"
            busy={busy}
            onClick={() => {
              markShown(hits.map(hitKey));
              if (nextCursor) void search(asked.query, TOP_K, nextCursor);
              else void search(asked.query, Math.min(asked.topK + TOP_K, mostTopK));
            }}
          >
            Show more
          </BusyButton>
        )}
        {/* Under the passages. At a record time the time control shows the block. */}
        {!knownAsOf && !asked.stale && <CoverageNote coverage={answer?.coverage} />}
        {answer?.live !== undefined && <LiveSourceResults live={answer.live} placeLabel={placeLabel} />}
      </div>
    </section>
  );
}
