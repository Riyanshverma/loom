import type { RefObject } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { OntologyEntry } from "../../api/structure";
import { ChoiceGroup, type ChoiceOption, Unavailable } from "../../components/ui";
import { toastError } from "../../components/Toast";
import { MenuTrigger } from "../../components/ui/Menu";
import { openAssistantSoon, useDock } from "../../lib/assistantDock";
import { roleReason } from "../../lib/callReason";
import { docsText } from "../../lib/docsText";
import { fmtInt } from "../../lib/format";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { useIdentity, useStore } from "../../lib/state";

export type Filter = "live" | "stale" | "retired";
/** The filters, Possibly stale with its count. */
const filters = (stale: number): ChoiceOption<Filter>[] => [
  { value: "live", label: docsText("ui.structure.filter.live") },
  { value: "stale", label: docsText("ui.trust.possibly_stale", { n: fmtInt(stale) }) },
  { value: "retired", label: docsText("ui.structure.filter.retired") },
];
/** The filter the address names (`?filter=stale`, `?filter=retired`), else the default. */
export const filterOf = (value: string | null): Filter => (value === "stale" || value === "retired" ? value : "live");

/** Where the listed terms come from: any, the namespace's own, or Loom's seed. */
export type Origin = "all" | "namespace" | "seed";
const ORIGINS: readonly Origin[] = ["all", "namespace", "seed"];
/** The origin the address names (`?origin=namespace`, `?origin=seed`), else All. */
export const originOf = (value: string | null): Origin => (value === "namespace" || value === "seed" ? value : "all");
/** Whether `origin` lists the term: one from a server that serves no origin is the namespace's own. */
export const fromOrigin = (e: OntologyEntry, origin: Origin) =>
  origin === "all" || (e.origin ?? "namespace") === origin;

/** Add term: the register's, so unavailable with its role reason to anyone else. */
export function AddTermButton({
  reason,
  primary = false,
  onAdd,
}: {
  reason: string | null;
  primary?: boolean;
  onAdd: () => void;
}) {
  return (
    <Unavailable reason={reason}>
      <Button type={primary ? "primary" : "secondary"} htmlType="button" iconLeft="plus" onClick={onAdd}>
        {docsText("ui.structure.add")}
      </Button>
    </Unavailable>
  );
}

/** Draft from code: the Assistant opens on a tune card of entity types drafted from the
 *  domain types in the namespace's indexed repositories alone, read with no model call, its
 *  controls offering the memories' drafts too. The server drafts from code for any reader,
 *  but accepting or rejecting a draft takes an admin, so the button is an admin's, as the
 *  card's own toggle is. The card's code loads with the panel's, not with this page. */
export function DraftFromCode() {
  const namespace = useIdentity().namespace;
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(namespace);
  // While an answer comes in, no card joins the conversation.
  const answering = useDock((s) => s.working);
  const reason =
    roleReason("admin", roleRead, whoami, namespace) ??
    (answering ? docsText("ui.structure.draft_from_code_answering") : null);
  const start = () =>
    void import("../assistant/cards/cardStore")
      .then((m) => {
        m.startCodeDrafts(namespace, roleRead, whoami);
        openAssistantSoon();
      })
      .catch((e: unknown) => toastError("Couldn't open the Assistant", e));
  return (
    <Unavailable reason={reason} tip={docsText("ui.structure.draft_from_code_tip")}>
      <Button type="secondary" htmlType="button" onClick={start}>
        {docsText("ui.structure.draft_from_code")}
      </Button>
    </Unavailable>
  );
}

/** More: Add starter vocabulary, Apply file and Export vocabulary, for any reader (a viewer
 *  previews a starter or a file). A dialog opened from it gives the focus back to its
 *  button when it closes (`Modal`). */
function MoreMenu({
  more,
  onStarter,
  onExport,
  onApply,
}: {
  more: RefObject<HTMLButtonElement>;
  onStarter: () => void;
  onExport: () => void;
  onApply: () => void;
}) {
  return (
    <Dropdown modal={false}>
      <MenuTrigger ref={more}>
        <Button type="secondary" htmlType="button" iconRight="chevron-down">
          {docsText("ui.structure.more")}
        </Button>
      </MenuTrigger>
      <Dropdown.Content align="end" aria-label={docsText("ui.structure.more")} aria-labelledby={undefined}>
        <Dropdown.Item onSelect={onStarter}>{docsText("ui.structure.starter.open")}</Dropdown.Item>
        <Dropdown.Item onSelect={onApply}>{docsText("ui.structure.review.open")}</Dropdown.Item>
        <Dropdown.Item onSelect={onExport}>{docsText("ui.structure.export.open")}</Dropdown.Item>
      </Dropdown.Content>
    </Dropdown>
  );
}

/** The team vocabulary's toolbar, on one row: Find, Show, Origin, Add term, Draft from code
 *  and More. The page owns every value; `filterBox` holds Show, whose checked choice takes
 *  the focus when the last possibly stale row leaves, and `more` holds More's button, which
 *  takes it after an apply. */
export function VocabularyToolbar({
  namespace,
  find,
  onFind,
  filter,
  onFilter,
  staleCount,
  origin,
  onOrigin,
  filterBox,
  more,
  registerReason,
  onAdd,
  onStarter,
  onExport,
  onApply,
}: {
  namespace: string;
  find: string;
  onFind: (text: string) => void;
  filter: Filter;
  onFilter: (next: Filter) => void;
  staleCount: number;
  origin: Origin;
  onOrigin: (next: Origin) => void;
  filterBox: RefObject<HTMLDivElement>;
  more: RefObject<HTMLButtonElement>;
  registerReason: string | null;
  onAdd: () => void;
  onStarter: () => void;
  onExport: () => void;
  onApply: () => void;
}) {
  return (
    <div className="mt-3 flex flex-wrap items-end gap-x-4 gap-y-2">
      <div className="w-56">
        <TextField id="structure-find" label={docsText("ui.structure.find")} value={find} onChange={onFind} />
      </div>
      <div ref={filterBox}>
        <ChoiceGroup
          inline
          label={docsText("ui.structure.filter")}
          value={filter}
          onChange={onFilter}
          options={filters(staleCount)}
        />
      </div>
      <div className="w-44">
        <Select label={docsText("ui.structure.origin")} value={origin} onSelect={(v) => onOrigin(originOf(v))}>
          {ORIGINS.map((o) => (
            <Select.Item key={o} value={o}>
              {docsText(`ui.structure.origin.${o}`, { namespace })}
            </Select.Item>
          ))}
        </Select>
      </div>
      <AddTermButton reason={registerReason} onAdd={onAdd} />
      <DraftFromCode />
      <MoreMenu more={more} onStarter={onStarter} onExport={onExport} onApply={onApply} />
    </div>
  );
}
