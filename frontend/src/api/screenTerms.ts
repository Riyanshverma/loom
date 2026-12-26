// The Guardrails page's outbound screen terms: the terms and detector actions the outbound
// screen applies to answers for a wider audience (an org admin's).
import { post } from "../api";
import type { RequestOpts } from "../api";

export type ScreenAction = "redact" | "block";
export type ScreenDetector = "email" | "phone" | "card";

/** `server/knowledge/api/models_content_screen.py::ScreenTermOut`. */
export interface ScreenTerm {
  term_id: string;
  term: string;
  action: ScreenAction;
  author: string;
  created_at: string;
}

/** `ContentScreenTermsListOutput`: one page of terms, with the whole list's count and revision. */
export interface ScreenTermsPage {
  terms: ScreenTerm[];
  detectors: Partial<Record<ScreenDetector, ScreenAction>>;
  count: number;
  revision: string;
  /** The `after` of the next page; "" when the list is complete. */
  next_after: string;
}

export interface ScreenTermsChange {
  add?: Array<{ term: string; action: ScreenAction }>;
  remove?: string[];
  detectors?: Partial<Record<ScreenDetector, ScreenAction>>;
}

export async function screenTermsList(
  org: string,
  page: { after?: string; limit?: number; contains?: string },
  opts: RequestOpts = {},
): Promise<ScreenTermsPage> {
  return post("/v1/content.screen_terms.list", { org, ...page }, opts.signal);
}

export async function screenTermsSet(
  org: string,
  change: ScreenTermsChange,
): Promise<{ added: number; removed: number; count: number; revision: string }> {
  return post("/v1/content.screen_terms.set", { org, ...change });
}
