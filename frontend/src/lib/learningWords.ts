// What filed a learning candidate, in words: the Review queue's Learnings tab and the
// worklist card name a candidate's producer by them.
const SOURCE: Record<string, string> = {
  assistant_turn: "A bot's rule about itself",
  conversation_seeder: "Seen in conversations",
  curator_draft: "Drafted by the curator from a shared document",
  knowledge_gap: "Drafted from a knowledge gap",
  live_operation: "Proposed from proven queries",
  memory_supporters: "Backed by several writers",
  query_history: "Drafted from query history",
};

/** A producer in words: an empty one reads as the supporters seeder's, and an unknown one
 *  shows its own name. */
export const learningSource = (sourceKind: string | undefined) => {
  const kind = sourceKind || "memory_supporters";
  return Object.hasOwn(SOURCE, kind) ? SOURCE[kind] : kind;
};
