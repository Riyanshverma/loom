import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { inspectKnowledgeSource, previewSourceProfile, setSourceProfile } from "../api/knowledgeSources";
import { Alert } from "../components/ui/Alert";
import { described, fieldError } from "../components/ui/fieldError";
import { SectionHeading } from "../components/ui/SectionHeading";
import { errorRequestId } from "../lib/errors";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import type { ExtractorDefault, KnowledgeSourceDetail } from "../lib/knowledgeSources";
import {
  canonicalJson,
  changedKeys,
  type PreviewBlock,
  type PreviewItem,
  type PreviewLink,
  type PreviewMatch,
  type ProfileAnswer,
  type ProfilePreview,
  type ProfileRule,
  profileRefusal,
  profileUnread,
  refusedRow,
  type SourceProfile,
  unservedKeyLine,
  unservedKeyRetry,
  unservedProfileKey,
} from "../lib/sourceProfile";
import { PROFILE_RULE_KINDS, type ProfileRuleKind } from "./profileRuleKinds";
import { ProfileRuleList } from "./ProfileRuleList";

export const PROFILE_PREVIEWING = "Previewing up to 200 items…";
export const PROFILE_UNSERVED = "This server does not run source profiles yet.";
export const PROFILE_UNREAD = "This source's stored link profile could not be read.";
export const PROFILE_READ_AGAIN = "Read again";

/** The part of a source's inspect answer the section reads; without its `kind` the section
 *  leaves out the rule keys only some kinds hold. */
export type ProfileDetail = Pick<KnowledgeSourceDetail, "name" | "profile" | "degraded"> &
  Partial<Pick<KnowledgeSourceDetail, "kind">>;

/** The rule keys a source of `kind` holds (`ProfileRuleKind.kinds`, `.exceptKinds`). */
const kindsFor = (kind: string | undefined) =>
  PROFILE_RULE_KINDS.filter((k) =>
    kind === undefined ? !k.kinds : (k.kinds ?? [kind]).includes(kind) && !k.exceptKinds?.includes(kind),
  );

const SWITCHES = [
  {
    key: "link_edges",
    label: "Write links",
    help: "Off: the profile writes no link of this source's items.",
  },
  {
    key: "person_edges",
    label: "Write person edges",
    help: "Links from an item to the people its fields name. Off by default.",
  },
] as const;

const SCHEMES = "unresolvable_schemes";
export const SCHEMES_HELP =
  "One per line: a scheme as a link's address spells it (legacy, issue), or a site as https://host. Links to them are counted apart and never looked up.";

/** The schemes the input's text holds: one a line, blank lines dropped. */
const schemesOf = (text: string) =>
  text
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);
const schemesText = (profile: SourceProfile | undefined) => (profile?.unresolvable_schemes ?? []).join("\n");

/** "Previewed 1 item", "Previewed 200 items". */
export const previewedLine = (n: number) => `Previewed ${fmtInt(n)} ${n === 1 ? "item" : "items"}`;
/** How many stored items the apply's backfill would re-derive. */
export const backfillLine = (n: number) => `${fmtInt(n)} ${n === 1 ? "item" : "items"} will be re-derived`;

const counted = (counts: Readonly<Record<string, number>> | undefined) =>
  Object.entries(counts ?? {})
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([reason, n]) => `${reason.replaceAll("_", " ")} ${fmtInt(n)}`)
    .join(", ");

/** One previewed link, with its asserter: a field rule and the text may state the same link. */
const linkLine = (sign: string, l: PreviewLink) =>
  `${sign} ${l.relation} ${l.from} -> ${l.to} (${l.authority}${l.authority_rule ? `, ${l.authority_rule}` : ""}, ${l.asserter})`;

/** One extractor's match: its text marked in its context, then where it came from and
 *  what it asserted. */
function MatchLine({ match }: { match: PreviewMatch }) {
  const asserted = match.address ? ` -> ${match.address}` : "";
  return (
    <li className="py-0.5">
      <div className="break-all font-mono">
        <span className="text-text-muted">{match.before}</span>
        <mark className="bg-accent/15 font-medium text-text">{match.text}</mark>
        <span className="text-text-muted">{match.after}</span>
      </div>
      <div className="break-all text-text-muted">
        {match.extractor} in {match.field}: {match.outcome.replaceAll("_", " ")}
        {asserted}
      </div>
    </li>
  );
}

/** An item's matches, and how many more its extractors found than are listed. */
function Matches({ item }: { item: PreviewItem }) {
  const matches = item.matches ?? [];
  const more = (item.matches_total ?? matches.length) - matches.length;
  if (matches.length === 0 && more <= 0) return null;
  return (
    <>
      {matches.length > 0 && (
        <ul aria-label={`Matches in ${item.source_uri}`}>
          {matches.map((m, i) => (
            <MatchLine key={`${i}:${m.extractor}`} match={m} />
          ))}
        </ul>
      )}
      {more > 0 && (
        <div className="text-text-muted">
          {fmtInt(more)} more {more === 1 ? "match" : "matches"}
        </div>
      )}
    </>
  );
}

/** The exact keys a write under the previewed profile gives an item's chunks, and how many
 *  more it would get than are listed; nothing when no extractor has a key output. */
function Keys({ item }: { item: PreviewItem }) {
  const keys = item.keys ?? [];
  const more = (item.keys_total ?? keys.length) - keys.length;
  if (keys.length === 0 && more <= 0) return null;
  return (
    <div>
      <span className="text-text-muted">Keys: </span>
      <ul aria-label={`Keys of ${item.source_uri}`} className="inline">
        {keys.map((k, i) => (
          <li key={`${i}:${k.kind}:${k.value}`} className="mr-2 inline break-all font-mono">
            {k.kind}:{k.value}
          </li>
        ))}
      </ul>
      {more > 0 && <span className="text-text-muted">+{fmtInt(more)} more</span>}
    </div>
  );
}

/** The prefix of a facet rule's drop in a previewed item's `dropped`. */
const FACET_DROP = "facet:";
const FACET_SIGN = { added: "+", removed: "-", unchanged: " " } as const;

/** An item's facet values under the change, added (+), removed (-) and kept, then what each
 *  facet rule dropped, by reason; nothing when no facet rule ran. */
function Facets({ item }: { item: PreviewItem }) {
  const facets = item.facets ?? [];
  const drops = Object.entries(item.dropped ?? {}).filter(([k]) => k.startsWith(FACET_DROP));
  if (facets.length === 0 && drops.length === 0) return null;
  return (
    <ul aria-label={`Facets of ${item.source_uri}`}>
      {facets.map((f) => (
        <li key={`${f.change}:${f.field}:${f.value}`} className="break-all font-mono whitespace-pre-wrap">
          {`${FACET_SIGN[f.change]} facet ${f.field}=${f.value}  (${f.rule_id})`}
        </li>
      ))}
      {drops.map(([key, n]) => {
        const [rule, reason] = key.slice(FACET_DROP.length).split(":");
        return (
          <li key={key} className="text-text-muted">
            dropped {rule}: {(reason ?? "").replaceAll("_", " ")} {fmtInt(n)}
          </li>
        );
      })}
    </ul>
  );
}

/** What the change's strip rules would remove from an item's stored text: each passage's
 *  rule, characters and first characters; nothing when no strip rule ran. */
function Stripped({ item }: { item: PreviewItem }) {
  const strips = item.stripped ?? [];
  if (strips.length === 0) return null;
  return (
    <div>
      <span className="text-text-muted">Stripped: </span>
      <ul aria-label={`Stripped from ${item.source_uri}`}>
        {strips.map((st) => (
          <li key={`${st.start}:${st.rule}`} className="break-all font-mono whitespace-pre-wrap">
            {`${st.rule} [${st.start}, ${st.end}) ${fmtInt(st.chars)} chars: ${st.excerpt}`}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** How one previewed block reads: why it is ignored, or whether its author counts. */
const blockState = (b: PreviewBlock) =>
  b.state === "valid" ? (b.trusted ? "counts" : "untrusted") : (b.reason ?? b.state);

/** The machine blocks the change's block rules read in an item, each with its author and
 *  whether it counts; nothing when no block rule ran. */
function Blocks({ item }: { item: PreviewItem }) {
  const blocks = item.blocks ?? [];
  if (blocks.length === 0) return null;
  return (
    <div>
      <span className="text-text-muted">Blocks: </span>
      <ul aria-label={`Blocks in ${item.source_uri}`}>
        {blocks.map((b, i) => (
          <li key={`${i}:${b.block}`} className="break-all font-mono">
            {`${b.block} by ${b.author || "unknown author"}: ${blockState(b).replaceAll("_", " ")}`}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** "2 items need a fetch": the sampled items a changed strip rule left lacking text. */
export const refetchLine = (n: number) =>
  `${fmtInt(n)} ${n === 1 ? "item needs" : "items need"} a fetch: a changed strip rule removed text it now keeps`;

/** An item's drops past its facet rules', which `Facets` lists. */
const linkDrops = (dropped: Readonly<Record<string, number>> | undefined) =>
  Object.fromEntries(Object.entries(dropped ?? {}).filter(([k]) => !k.startsWith(FACET_DROP)));

/** A dry run's answer: how many items it read, how many the apply would re-derive, how
 *  many need a fetch, the rule changes, the totals and each listed item's extractor
 *  matches, keys, links, added (+), rewritten (~) and removed (-), facet values, stripped
 *  passages and machine blocks. */
function Preview({ preview }: { preview: ProfilePreview }) {
  const rules = Object.entries(preview.rules ?? {}).flatMap(([key, changes]) =>
    (["added", "removed", "changed"] as const)
      .filter((word) => changes[word]?.length)
      .map((word) => `${key} ${word}: ${changes[word].join(", ")}`),
  );
  const totals = counted(preview.totals);
  return (
    <div className="space-y-1 text-xs">
      <p className="text-sm font-semibold">{previewedLine(preview.sampled)}</p>
      {!!preview.backfill?.items && <p>{backfillLine(preview.backfill.items)}</p>}
      {!!preview.totals?.refetch && <p>{refetchLine(preview.totals.refetch)}</p>}
      {rules.length > 0 && (
        <ul aria-label="Rule changes">
          {rules.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
      {totals && <p className="text-text-muted">{totals}</p>}
      {preview.items.length > 0 && (
        <ul aria-label="Items previewed" className="divide-y divide-border">
          {preview.items.map((item) => (
            <li key={item.source_uri} className="space-y-0.5 py-1">
              <div className="break-all font-mono">{item.source_uri}</div>
              {item.title && <div>{item.title}</div>}
              <Matches item={item} />
              <Keys item={item} />
              {(
                [
                  ["+", item.added],
                  ["~", item.changed],
                  ["-", item.removed],
                ] as const
              ).flatMap(([sign, links]) =>
                links.map((l, i) => (
                  <div key={`${sign}${i}:${l.asserter}`} className="break-all font-mono">
                    {linkLine(sign, l)}
                  </div>
                )),
              )}
              <div className="text-text-muted">{fmtInt(item.unchanged)} unchanged</div>
              {(
                [
                  ["refused", item.refused],
                  ["invalid", item.invalid],
                  ["dropped", linkDrops(item.dropped)],
                ] as const
              ).map(
                ([word, counts]) =>
                  Object.keys(counts ?? {}).length > 0 && (
                    <div key={word} className="text-text-muted">
                      {word}: {counted(counts)}
                    </div>
                  ),
              )}
              <Facets item={item} />
              <Stripped item={item} />
              <Blocks item={item} />
              {item.refetch && <div className="text-text-muted">Only a fetch makes this item whole.</div>}
            </li>
          ))}
        </ul>
      )}
      {preview.truncated && (
        <p className="text-text-muted">More items, links, facets, keys, strips or blocks than listed.</p>
      )}
    </div>
  );
}

/** What the editor's error line says of a failed dry run or apply. */
function errorText(error: unknown): string {
  const key = unservedProfileKey(error);
  return key ? unservedKeyRetry(key) : humanizeError(error);
}

/** The row of a kind's list a refusal's `field` names: a single kind's one row for any
 *  field under its key (`profile.container.pattern`). */
function kindRow(field: string, kind: ProfileRuleKind): number | null {
  if (!field) return null;
  if (!kind.single) return refusedRow(field, kind.key);
  const key = `profile.${kind.key}`;
  return field === key || field.startsWith(`${key}.`) ? 0 : null;
}

/** The refusal text under each list's rows, by list key and row. */
function rowRefusals(error: unknown): Map<string, Map<number, string>> {
  const out = new Map<string, Map<number, string>>();
  const refusal = profileRefusal(error);
  if (refusal === null) return out;
  const text = refusal.message || humanizeError(error);
  for (const kind of PROFILE_RULE_KINDS) {
    const row = kindRow(refusal.field, kind);
    if (row !== null) out.set(kind.key, new Map([[row, text]]));
  }
  return out;
}

/** A kind's rules in the draft: a single kind's rule as a list of at most one. */
function draftRules(draft: SourceProfile, kind: ProfileRuleKind): ProfileRule[] {
  const value = draft[kind.key];
  if (kind.single) return value ? [value as ProfileRule] : [];
  return (value as ProfileRule[] | undefined) ?? [];
}

/** The draft with a kind's rules replaced: a single kind's first rule, or null. */
const withRules = (draft: SourceProfile, kind: ProfileRuleKind, rules: ProfileRule[]): SourceProfile => ({
  ...draft,
  [kind.key]: kind.single ? (rules[0] ?? null) : rules,
});

/** The field classes a facet rule's dialog offers: every class the deployment defines and
 *  every class the stored or edited profile names, which a deployment may have stopped
 *  defining; none (no picker) while the defined ones are not known. */
function fieldClassChoices(defined: readonly string[] | null | undefined, ...profiles: SourceProfile[]) {
  if (!defined) return undefined;
  const named = profiles.flatMap((p) => (p.facets ?? []).map((r) => r.field_class));
  return [...new Set([...defined, ...named.filter((c): c is string => typeof c === "string" && !!c)])];
}

/**
 * A source's link profile, for a namespace admin: the edge switches and a list per rule
 * key, edited as a copy of the stored profile the dialog's inspect answer holds, and of a
 * later answer whose profile differs. "Dry run" previews the keys that differ from it;
 * "Apply" writes exactly the body the last successful dry run previewed, and the profile
 * is read again after it, with no edit and no dry run until that read lands or the dialog
 * passes a later profile: the read replaces the profile edited, and an edit of the one
 * read before the apply would be lost. A read that lands replaces the profile edited only
 * when its profile differs, so an edit of the same profile, made once a dialog answer
 * settled the read, is kept. A read that fails is said under the editor, beside what the
 * apply answered, with a button that reads it again: a dry run against the profile read
 * before the apply would leave out a change that reverts the apply. A read that fails
 * once a dialog answer settled it is not said. The Extractors list offers each of
 * `extractorDefaults` the profile does not name.
 */
export function SourceProfileSection({
  org,
  namespace,
  detail,
  extractorDefaults,
  onApplied,
  fieldClasses,
}: {
  org: string;
  namespace: string;
  detail: ProfileDetail;
  /** The reference extractors the server ships, from its list answer; absent before that
   *  answer, and from an older server. */
  extractorDefaults?: readonly ExtractorDefault[] | null;
  /** The server stored a change: what the source runs may differ. */
  onApplied?: () => void;
  /** The field classes the deployment defines (`grants.list`'s `defined_field_classes`);
   *  absent before that answer, and from an older server. */
  fieldClasses?: readonly string[] | null;
}) {
  const { name } = detail;
  const headingId = useId();
  // The answer the editor edits: the dialog's, then the one read after each apply.
  const [read, setRead] = useState<ProfileDetail>(detail);
  const [readError, setReadError] = useState<unknown>(null);
  const [draft, setDraft] = useState<SourceProfile>(detail.profile ?? {});
  // The schemes input's text as typed; the draft holds its lines.
  const [schemes, setSchemes] = useState(schemesText(detail.profile));
  const [applies, setApplies] = useState(0);
  // The last apply whose read settled, by landing or by a dialog answer adopted: behind
  // `applies` while that read is pending or failed.
  const [readFor, setReadFor] = useState(0);
  // The reads asked again after one failed.
  const [rereads, setRereads] = useState(0);
  // The apply's read that landed, adopted below as a dialog answer is.
  const [landed, setLanded] = useState<ProfileDetail | null>(null);
  const [busy, setBusy] = useState<"dry" | "apply" | null>(null);
  const [previewed, setPreviewed] = useState<{ body: string; preview: ProfilePreview } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [applied, setApplied] = useState<ProfileAnswer | null>(null);
  // The dialog's profile last adopted: a later answer whose profile differs from it and
  // from the one edited replaces the one edited.
  const givenText = canonicalJson(detail.profile ?? null);
  const [given, setGiven] = useState(givenText);
  // Edit `profile` in place of the one edited: what a dry run previewed or refused was of
  // the edits it drops.
  const editAnew = (profile: SourceProfile | undefined) => {
    setDraft(profile ?? {});
    setSchemes(schemesText(profile));
    setPreviewed(null);
    setError(null);
  };
  if (givenText !== given) {
    setGiven(givenText);
    if (givenText !== canonicalJson(read.profile ?? null)) {
      setRead(detail);
      editAnew(detail.profile);
      // A stored profile read by the dialog settles a pending or failed apply's read.
      setReadFor(applies);
      setReadError(null);
    }
  }
  if (landed !== null) {
    setLanded(null);
    setRead(landed);
    // The profile edited may be the same one, a dialog answer adopted while the read was
    // pending: its edits are kept.
    if (canonicalJson(landed.profile ?? null) !== canonicalJson(read.profile ?? null)) editAnew(landed.profile);
  }

  useAbortableEffect(
    async (signal, live) => {
      // Inspect is the dialog's heavy read: only an apply asks for the new version.
      if (applies === 0) return;
      try {
        const fresh = await inspectKnowledgeSource({ org, namespace }, name, { signal });
        if (!live()) return;
        setLanded(fresh);
        setReadFor(applies);
        setReadError(null);
      } catch (e) {
        if (live()) setReadError(e);
      }
    },
    [org, namespace, name, applies, rereads],
  );

  const loaded = read.profile;
  if (!loaded) {
    // A server that answers no profile, or one that could not read the stored one.
    const line = profileUnread(read.degraded) ? PROFILE_UNREAD : PROFILE_UNSERVED;
    return <p className="text-sm text-text-muted">{line}</p>;
  }

  const body = changedKeys(loaded, draft);
  const bodyText = canonicalJson(body);
  const differs = Object.keys(body).length > 0;
  // A dry run compares with the stored profile, and the read replaces the profile edited:
  // neither while the apply's read is pending or failed.
  const rereading = readFor !== applies;
  const locked = busy !== null || rereading;
  // A failure of a read a dialog answer settled since says nothing of the profile edited.
  const unread = rereading ? readError : null;
  const refusals = rowRefusals(error);
  const edit = (next: SourceProfile) => {
    setDraft(next);
    // Apply writes what a dry run previewed: an edit asks for a new one.
    setPreviewed(null);
    setError(null);
    setApplied(null);
  };
  const dryRun = async () => {
    setBusy("dry");
    setError(null);
    setApplied(null);
    setPreviewed(null);
    try {
      const preview = await previewSourceProfile({ org, namespace }, name, body);
      setPreviewed({ body: bodyText, preview });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };
  const apply = async () => {
    setBusy("apply");
    setError(null);
    try {
      const answer = await setSourceProfile({ org, namespace }, name, body);
      setApplied(answer);
      setPreviewed(null);
      // Drop a failure of an earlier read that a dialog answer settled, so the read this
      // apply starts is the only one shown.
      setReadError(null);
      setApplies((n) => n + 1);
      if (answer.changed) onApplied?.();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };
  const refusal = profileRefusal(error);
  const field = refusal?.field ?? "";
  const requestId = errorRequestId(error);
  const schemesRefused = field.startsWith(`profile.${SCHEMES}`) ? refusal?.message || humanizeError(error) : "";
  return (
    <section aria-labelledby={headingId} className="space-y-3">
      <SectionHeading id={headingId} label="Link profile" level={4} />
      <p className="text-sm text-text-muted">
        How this source's items link to each other and to people. A dry run previews a change on a sample of the items;
        an apply writes it and starts a backfill that derives the stored items again, which Jobs shows and cancels.
      </p>
      {SWITCHES.map((s) =>
        s.key in loaded ? (
          <div key={s.key}>
            <Switch
              label={s.label}
              checked={draft[s.key] === true}
              disabled={locked}
              onCheckedChange={(on) => edit({ ...draft, [s.key]: on === true })}
              aria-describedby={`${headingId}-${s.key}`}
            />
            <p id={`${headingId}-${s.key}`} className="mt-1 text-xs text-text-muted">
              {s.help}
            </p>
          </div>
        ) : (
          <p key={s.key} className="text-xs text-text-muted">
            {unservedKeyLine(s.key)}
          </p>
        ),
      )}
      {kindsFor(read.kind).map((kind) => {
        if (!(kind.key in loaded))
          return (
            <p key={kind.key} className="text-xs text-text-muted">
              {unservedKeyLine(kind.key)}
            </p>
          );
        const rules = draftRules(draft, kind);
        return (
          <ProfileRuleList
            key={kind.key}
            kind={kind}
            rules={rules}
            onChange={(next) => edit(withRules(draft, kind, next))}
            refusals={refusals.get(kind.key)}
            disabled={locked}
            presets={kind.presets?.(rules, extractorDefaults ?? undefined)}
            fieldClasses={kind.key === "facets" ? fieldClassChoices(fieldClasses, loaded, draft) : undefined}
          />
        );
      })}
      {SCHEMES in loaded ? (
        <div>
          <TextAreaField
            id={`${headingId}-schemes`}
            label="Unresolvable schemes"
            rows={3}
            value={schemes}
            disabled={locked}
            onChange={(v) => {
              setSchemes(v);
              edit({ ...draft, [SCHEMES]: schemesOf(v) });
            }}
            {...described(`${headingId}-schemes-help`, fieldError(`${headingId}-schemes-error`, schemesRefused))}
          />
          <p id={`${headingId}-schemes-help`} className="mt-1 text-xs text-text-muted">
            {SCHEMES_HELP}
          </p>
        </div>
      ) : (
        <p className="text-xs text-text-muted">{unservedKeyLine(SCHEMES)}</p>
      )}
      {error !== null && (
        <div role="alert" className="space-y-1">
          <Alert state="danger" text={errorText(error)} />
          {field && (
            <p className="text-xs text-text-muted">
              field <code className="font-mono">{field}</code>
            </p>
          )}
          {requestId && (
            <p className="text-xs text-text-muted">
              request id <code className="font-mono">{requestId}</code>
            </p>
          )}
        </div>
      )}
      {busy === "dry" && (
        <p role="status" className="text-xs text-text-muted">
          {PROFILE_PREVIEWING}
        </p>
      )}
      {previewed && <Preview preview={previewed.preview} />}
      {applied && (
        <p role="status" className="text-sm">
          {applied.changed
            ? `Applied: profile version ${fmtInt(applied.profile_version)}.`
            : "Nothing changed: the profile sent equals the stored one."}
        </p>
      )}
      {unread !== null && (
        <div className="space-y-2">
          <Alert role="alert" state="danger" text={humanizeError(unread, { read: true })} />
          <Button
            type="secondary"
            htmlType="button"
            disabled={busy !== null}
            onClick={() => {
              setReadError(null);
              setRereads((n) => n + 1);
            }}
          >
            {PROFILE_READ_AGAIN}
          </Button>
        </div>
      )}
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="secondary" htmlType="button" disabled={!differs || locked} onClick={() => void dryRun()}>
          Dry run
        </Button>
        <Button
          type="primary"
          htmlType="button"
          disabled={busy !== null || previewed?.body !== bodyText}
          onClick={() => void apply()}
        >
          Apply
        </Button>
      </div>
    </section>
  );
}
