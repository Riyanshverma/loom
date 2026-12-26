/**
 * Settings → Structure → one term's row, rendered alone: the reason each of a decision
 * relation's actions is offered under is the one of the op it sends.
 */
import { render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { RELATION_DEFAULTS, type OntologyEntry } from "../../api/structure";
import { TermRow } from "./TermRows";

// A decision relation over the namespace's own row of its name, which keeps a copy of
// relation fields links ignore.
const shadowed: OntologyEntry = {
  kind: "relation_verb",
  name: "supersedes",
  status: "accepted",
  description: "",
  cardinality: "",
  created_by: "ana@acme.com",
  updated_at: "2026-11-02T10:00:00Z",
  usage_notes: "",
  code_refs: [],
  code_refs_declared: [],
  code_refs_hidden: 0,
  code_refs_unread: false,
  transitive: false,
  rejected: false,
  ...RELATION_DEFAULTS,
  inverse: "superseded_by",
  origin: "seed",
  reserved: true,
  shadowed: true,
  copy_of: "seed",
  memory_facts: true,
  memory_facts_own: true,
  sha256: "d".repeat(64),
};

// Fails if Drop this namespace's copy, which sends namespace.set_inherited_ontology, is
// offered or withheld on the register's reason.
it("offers Drop this namespace's copy under the reason of the op it sends", async () => {
  render(
    <ul>
      <TermRow
        scope={{ org: "acme", namespace: "team" }}
        entry={shadowed}
        namesakes={new Set()}
        decisions={new Set(["supersedes", "superseded_by"])}
        registerReason={null}
        confirmReason={null}
        inheritedReason="Needs the inherited-term role."
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={vi.fn()}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  await userEvent.click(screen.getByRole("button", { name: "Actions for supersedes" }));
  const drop = await screen.findByRole("menuitem", { name: "Drop this namespace's copy" });
  expect(drop).toHaveAttribute("aria-disabled", "true");
  expect(drop).toHaveAccessibleDescription("Needs the inherited-term role.");
});

// Fails if a subtype's row names it without its parent type, whose indent the eye alone sees.
it("names a subtype with its parent type and indents it by the parent types above it", () => {
  const subtype: OntologyEntry = {
    ...shadowed,
    kind: "entity_type",
    name: "microservice",
    parent_type: "service",
    origin: "namespace",
    reserved: false,
    shadowed: false,
    copy_of: undefined,
    memory_facts: undefined,
    inverse: "",
  };
  render(
    <ul>
      <TermRow
        scope={{ org: "acme", namespace: "team" }}
        entry={subtype}
        depth={2}
        namesakes={new Set()}
        decisions={new Set()}
        registerReason={null}
        confirmReason={null}
        inheritedReason={null}
        busy={false}
        expanded={false}
        settled={null}
        onEdit={vi.fn()}
        onEditKind={vi.fn()}
        onAct={vi.fn()}
        onInherited={vi.fn()}
        onToggle={vi.fn()}
        onConfirmed={vi.fn()}
        onChanged={vi.fn()}
        onDropCopy={vi.fn()}
      />
    </ul>,
  );
  expect(screen.getByRole("button", { name: "Edit microservice, a kind of service" })).toBeInTheDocument();
  expect(screen.getByText("a kind of service")).toBeInTheDocument();
  // Indented by the components layer's class, a step per parent type above it.
  const row = screen.getByRole("listitem");
  expect(row).toHaveClass("term-depth");
  expect(row.style.getPropertyValue("--depth")).toBe("2");
});
