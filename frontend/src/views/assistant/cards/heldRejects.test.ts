import { beforeEach, expect, it, vi } from "vitest";
import type { TuneProposal } from "../../../api";
import { applyOntology } from "../../../api/structure";
import { hold } from "./heldRejects";

vi.mock("../../../api/structure", () => ({ applyOntology: vi.fn(async () => ({})) }));

/** An entity type draft of `namespace`, with only the reject the page sends. */
const draft = (namespace: string, name: string, description = "") =>
  ({
    reject: {
      op: "namespace.register_ontology",
      args: { org: "dev", namespace, kind: "entity_type", name, description, status: "tombstoned" },
    },
  }) as unknown as TuneProposal;

const held = (...drafts: TuneProposal[]) => hold({ turnId: "t", drafts, toastId: 0, failed: () => {} });

/** Each apply sent: its namespace and the names of the terms its document holds. */
const sent = () =>
  vi
    .mocked(applyOntology)
    .mock.calls.map(([id, request]) => [
      id.namespace,
      (JSON.parse(request.document) as { terms: { name: string }[] }).terms.map((t) => t.name),
    ]);

beforeEach(() => {
  vi.mocked(applyOntology).mockClear();
});

it("sends each namespace's held rejects as one keepalive apply that adds each draft retired", () => {
  held(draft("team", "customer", "One row per paying customer."), draft("ops", "host"));
  held(draft("team", "order"));
  window.dispatchEvent(new Event("pagehide"));
  expect(sent()).toEqual([
    ["team", ["customer", "order"]],
    ["ops", ["host"]],
  ]);
  const [id, request, planned, opts] = vi.mocked(applyOntology).mock.calls[0];
  expect(id).toEqual({ org: "dev", namespace: "team" });
  expect({ ...request, document: JSON.parse(request.document) }).toEqual({
    document: {
      format: "loom-ontology/1",
      terms: [
        { kind: "entity_type", name: "customer", status: "retired", description: "One row per paying customer." },
        { kind: "entity_type", name: "order", status: "retired", description: "" },
      ],
    },
    format: "json",
    mode: "create_only",
    onRefusal: "skip",
    keepSource: true,
  });
  expect([planned, opts]).toEqual([undefined, { keepalive: true }]);
});

it("sends the held rejects in order until the keepalive budget is used", () => {
  // Past what a server drafts, so two terms fill the page's 64 KiB of keepalive body.
  const long = "x".repeat(40_000);
  held(draft("team", "customer", long), draft("team", "order", long), draft("ops", "host"));
  window.dispatchEvent(new Event("pagehide"));
  expect(sent()).toEqual([["team", ["customer"]]]);
});

it("sends nothing for a page that holds no reject", () => {
  window.dispatchEvent(new Event("pagehide"));
  expect(applyOntology).not.toHaveBeenCalled();
});
