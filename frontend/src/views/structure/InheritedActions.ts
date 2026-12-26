import type { InheritedAction, OntologyEntry, RelationFields } from "../../api/structure";

/**
 * The actions a row offers on a term the namespace inherits from the seed. A seed term is
 * never retired or rejected here: a hidden one is shown again, and a visible one can be
 * hidden, a copy can follow the seed again (a pending copy is dropped so), and a seed
 * relation's memory-facts use can be switched once it applies (a pending copy is accepted
 * by its row's register). An own term offers none of them. The first action of a hidden
 * term is its row's inline action; the others go to the row's menu, in this order.
 */
export function inheritedActions(e: OntologyEntry): InheritedAction[] {
  if (e.origin !== "seed") return [];
  if (e.hidden) return ["show"];
  const out: InheritedAction[] = [];
  if (e.copy_of === "seed") out.push("follow");
  if (e.status !== "pending" && typeof e.memory_facts === "boolean")
    out.push(e.memory_facts ? "stop_using_for_memory_facts" : "use_for_memory_facts");
  out.push("hide");
  return out;
}

/**
 * What an Undo of `action` sends, from the term as the answer's `previous` carried it: an
 * action, "copy" for a register of the copy's fields (`copyFields`), or null when nothing
 * gives that state back. Hide and show undo each other: a pending copy shown again is
 * pending again, and a decision relation, which is never hidden, has no undo of its show.
 * Use or Stop using undoes to the seed's default when the namespace had made no choice, else
 * to the choice it had; Inherit undoes to the choice it dropped. A follow is undone by
 * registering the copy again, except a pending copy's: over the followed row a register
 * refuses a pending status.
 */
export function undoOf(action: InheritedAction, previous: OntologyEntry): InheritedAction | "copy" | null {
  const choice = previous.memory_facts ? "use_for_memory_facts" : "stop_using_for_memory_facts";
  switch (action) {
    case "hide":
      return "show";
    case "show":
      return previous.reserved ? null : "hide";
    case "follow":
      return previous.status === "pending" ? null : "copy";
    case "inherit_memory_facts":
      return choice;
    default:
      return previous.memory_facts_own ? choice : "inherit_memory_facts";
  }
}

/** The relation fields of the copy a follow dropped, as `previous` served them: registered
 *  again, the fields that differ from the seed's make the copy again. */
export function copyFields(previous: OntologyEntry): RelationFields {
  const {
    inverse = "",
    direction = "",
    authority_class = "",
    from_types = [],
    to_types = [],
    attributes = [],
    aliases = [],
  } = previous;
  return { inverse, direction, authority_class, from_types, to_types, attributes, aliases };
}
