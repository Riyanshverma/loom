import { REASON_CLASSES } from "./generated/ops.js";
import { DEFAULT_RETRY_AFTER_S } from "./retry-after.js";

/**
 * Typed errors for the Loom wire.
 *
 * Every failed call raises a `LoomError` carrying the HTTP status, the server's
 * `detail.code`, its message, the request id echoed by the server and the raw
 * `detail` object. Subclasses mirror the Python SDK's hierarchy so a caller can
 * `catch (e) { if (e instanceof NotFound) … }` in either language.
 */

export interface LoomErrorDetail {
  code?: string;
  message?: string;
  [key: string]: unknown;
}

const CATEGORIES = ["input", "auth", "capacity", "dependency", "configuration", "internal"] as const;

/** Whose move an error is (`LoomError.category`). */
export type ErrorCategory = (typeof CATEGORIES)[number];

/** Whether `value` names a category. */
export function isErrorCategory(value: unknown): value is ErrorCategory {
  return typeof value === "string" && (CATEGORIES as readonly string[]).includes(value);
}

export interface LoomErrorOptions {
  status?: number;
  code?: string;
  requestId?: string;
  detail?: LoomErrorDetail;
  op?: string;
  cause?: unknown;
}

// The SDK's own `[category, retryable]` for an error whose body names none: kept off the
// error itself, so it is no part of the public API.
const SDK_CLASS = new WeakMap<LoomError, readonly [ErrorCategory, boolean]>();

/** `err`, with the SDK's own class for when the server's `detail` names none. */
export function classed<E extends LoomError>(err: E, category: ErrorCategory, retryable: boolean): E {
  SDK_CLASS.set(err, [category, retryable]);
  return err;
}

/** A sign-in answer that can pass later (a 429 or a 5xx), classed retryable. */
export function busy(message: string, opts: { status: number; code?: string }): BackendUnavailable {
  return classed(new BackendUnavailable(message, opts), opts.status === 429 ? "capacity" : "dependency", true);
}

export class LoomError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string;
  readonly detail: LoomErrorDetail;
  readonly op: string;

  constructor(message: string, opts: LoomErrorOptions = {}) {
    super(message, opts.cause !== undefined ? { cause: opts.cause } : undefined);
    this.name = new.target.name;
    this.status = opts.status ?? 0;
    this.code = opts.code ?? "";
    this.requestId = opts.requestId ?? "";
    this.detail = opts.detail ?? {};
    this.op = opts.op ?? "";
  }

  /**
   * Whose move it is: the server's `detail.category` (`input`, `auth`, `capacity`,
   * `dependency`, `configuration` or `internal`), else the SDK's own class (the Errors
   * section of the TypeScript SDK reference).
   */
  get category(): ErrorCategory {
    const named = this.detail.category;
    return isErrorCategory(named) ? named : fallbackClass(this)[0];
  }

  /**
   * The server's `detail.retryable`: resending the same request unchanged can succeed
   * later. Else the SDK's own class, as for `category`.
   */
  get retryable(): boolean {
    const named = this.detail.retryable;
    return typeof named === "boolean" ? named : fallbackClass(this)[1];
  }

  /**
   * The server's `detail.reason`: which refusal of its code this is, the word to branch on
   * (the errors reference lists each with its next step); "" when the body names none.
   */
  get reason(): string {
    const named = this.detail.reason;
    return typeof named === "string" ? named : "";
  }
}

/**
 * 5xx codes never resent, with their category: a deployment's configuration (the
 * operator's fix is named in the error, /v1/health or loom doctor), a model call that names no
 * customer (a server path to fix, not a passing fault), a write already committed whose
 * rows are still on their way, and a model provider past the server's retry share (a
 * resend adds to the load the share sheds).
 */
export const NEVER_RETRIED: ReadonlyMap<string, ErrorCategory> = new Map<string, ErrorCategory>([
  ["ANALYSIS_UNAVAILABLE", "configuration"],
  ["ASSISTANT_UNAVAILABLE", "configuration"],
  ["CODED_WIDTH_MISMATCH", "configuration"],
  ["EGRESS_REFUSED", "configuration"],
  ["GATEWAY_REQUIRED", "configuration"],
  ["MODEL_CALL_UNATTRIBUTED", "internal"],
  ["MODEL_ENDPOINT_INSECURE", "configuration"],
  ["PUBLICATION_PENDING", "dependency"],
  ["RETRY_BUDGET_EXHAUSTED", "dependency"],
  ["TENANCY_REFUSED", "configuration"],
]);

/**
 * The class of an error whose body names none: one the SDK raised itself (no response
 * or none in time, an unreadable answer, a call it could not send), a code the SDK never
 * retries, else the server's rule by HTTP status (a proxy's page, or a server without the
 * fields).
 */
function fallbackClass(e: LoomError): readonly [ErrorCategory, boolean] {
  const own = SDK_CLASS.get(e);
  if (own) return own;
  const { code, status } = e;
  // A call with no response may have run.
  if (code === NETWORK_ERROR_CODE) return ["dependency", false];
  if (code === INVALID_RESPONSE_CODE) return ["internal", false];
  const never = NEVER_RETRIED.get(code);
  if (never) return [never, false];
  if (status === 0) {
    // Raised before the call was sent: a service the SDK needed first (an identity
    // provider, a secret store) is down, the caller is not signed in, or the call itself
    // is wrong.
    if (e instanceof BackendUnavailable) return ["dependency", true];
    if (e instanceof AuthError) return ["auth", false];
    return ["input", false];
  }
  if (status === 401 || status === 403) return ["auth", false];
  if (status === 408 || status === 429) return ["capacity", true];
  if (status === 502 || status === 503 || status === 504) return ["dependency", true];
  if (status >= 500) return ["internal", false];
  return ["input", false];
}

/** 400 / 422: the request body did not validate. */
export class ValidationError extends LoomError {}
/**
 * 422 with code SECRET_REFUSED: a document write's text holds a credential-shaped value and
 * the secret policy that applies to it is `refuse`; nothing was stored. `detail.kinds` names
 * the detector kinds, never the values, and `detail.entry` the refused entry of a bulk write.
 */
export class SecretRefused extends ValidationError {}
/**
 * 422 VALIDATION_FAILED whose `reason` refuses a write for the label the server would store
 * it under (`derivation_required`, `derivation_unknown`, `derived_from_mirror`,
 * `label_too_wide`): nothing was stored. `namespaces` names the namespaces the write read,
 * as the body lists them; empty when it names none.
 */
export class LabelRefused extends ValidationError {
  get namespaces(): readonly string[] {
    const named = this.detail.namespaces;
    return Array.isArray(named) ? named.map(String) : [];
  }
}
/** 401 / 403: no or insufficient authorization for the op / namespace. */
export class AuthError extends LoomError {}
/**
 * The person has not approved the bot, or their consent ended: thrown by
 * `Delegation.tokenFor`, and for any answer whose `reason` is `delegation_required`. Show
 * them `consentLink`, to them alone; "" when the server signed none. The message never holds
 * the link, and no client renews a token or resends the call for it.
 */
export class DelegationRequired extends AuthError {
  readonly consentLink: string;
  constructor(message: string, consentLink: string, opts: LoomErrorOptions = {}) {
    super(message, { ...opts, detail: { ...opts.detail, reason: "delegation_required", consent_link: consentLink } });
    this.consentLink = consentLink;
  }
}
/** 404: the memory, document or namespace is not there. */
export class NotFound extends LoomError {}
/** 409 / 412: a version, idempotency or lifecycle precondition failed. */
export class PreconditionFailed extends LoomError {}
/** 409 with code IDEMPOTENT_CONFLICT: the Idempotency-Key was reused with a different body. */
export class IdempotentConflict extends PreconditionFailed {}
/**
 * 409 with code WRONG_CELL: the org the call acts in lives in another cell of this
 * deployment, and nothing was written. `cell` names that cell when the server knows it
 * ('' otherwise), `org` the org; `GET /cells/lookup?org=` on the router gives its host.
 */
export class WrongCell extends PreconditionFailed {
  get org(): string {
    return String(this.detail.org ?? "");
  }
  get cell(): string {
    return String(this.detail.cell ?? "");
  }
}
/**
 * 409 with code ANSWER_ALREADY_STARTED: an assistant answer with this request's turn key is
 * running (`reason === "running"`) or completed within the server's turn-key window
 * (`"completed"`), and nothing ran. `runId` names that answer ('' when the server could not
 * tell): use it rather than asking again.
 */
export class AnswerAlreadyStarted extends PreconditionFailed {
  get runId(): string {
    return String(this.detail.run_id ?? "");
  }
}
/**
 * 423 with code LOCKED: nothing was stored because what the call changes is locked. A
 * memory under a lock names `refusedAction`; only its user unlocks it. A document a person
 * protected, or an address under a protected prefix (`reason === "document_protected"`),
 * names `protectedBy`, `protectedAt`, `refusedAction` and `prefix` (the whole namespace's
 * is `""`, and `detail.prefix` is null when no prefix covers it): leave it and tell the
 * user. A document mirrored from a repository file names `repo` and `repoPath`, the file
 * to edit and commit instead. Each field is the `detail` field of that name, `""` when it
 * has none.
 */
export class Locked extends LoomError {
  readonly protectedBy: string;
  readonly protectedAt: string;
  readonly refusedAction: string;
  readonly prefix: string;
  readonly repo: string;
  readonly repoPath: string;

  constructor(message: string, opts: LoomErrorOptions = {}) {
    super(message, opts);
    const text = (name: string): string => String(this.detail[name] ?? "");
    this.protectedBy = text("protected_by");
    this.protectedAt = text("protected_at");
    this.refusedAction = text("refused_action");
    this.prefix = text("prefix");
    this.repo = text("repo");
    this.repoPath = text("repo_path");
  }
}
/**
 * A request asked an op for another time (`known_as_of`, `as_of` or `version`) and the
 * answer carries no coverage block for that time: the server that answered did not read
 * the time field, as an older build during a rolling upgrade does not, and served today's
 * state. The answer is not one for the time asked; send the request again. `fields` names
 * the time fields the request sent. Code `PAST_TIME_NOT_ANSWERED`.
 */
export class PastTimeNotAnswered extends LoomError {
  readonly fields: readonly string[];

  constructor(message: string, fields: readonly string[], opts: LoomErrorOptions = {}) {
    super(message, { ...opts, code: "PAST_TIME_NOT_ANSWERED" });
    this.fields = fields;
  }
}
/**
 * A field the call sent was not applied: the server that answered does not know it, as an
 * older build does during a rolling upgrade. `fields` names them (`field` the first);
 * `stored` says whether a write was made without them. Retryable only when nothing was
 * stored. `answer` is that 2xx answer where the caller needs it because the write stands,
 * such as a minted token, which no later call shows again; `null` otherwise. Code
 * `NOT_APPLIED`.
 */
export class NotAppliedError extends LoomError {
  readonly fields: readonly string[];
  readonly stored: boolean;
  readonly answer: Readonly<Record<string, unknown>> | null;

  constructor(
    message: string,
    fields: readonly string[],
    stored: boolean,
    opts: LoomErrorOptions & { answer?: Readonly<Record<string, unknown>> } = {},
  ) {
    const { answer, ...rest } = opts;
    super(message, { code: "NOT_APPLIED", ...rest });
    this.fields = fields;
    this.stored = stored;
    this.answer = answer ?? null;
    classed(this, "dependency", !stored);
  }

  get field(): string {
    return this.fields[0] ?? "";
  }
}
/**
 * A write sent `expected_revision` and the server that answered did not check it: it
 * stored the write unguarded (an older replica during a rolling upgrade). Read the
 * document back and compare its revision and hash with what you meant to write. Code
 * `GUARD_NOT_APPLIED`.
 */
export class OlderReplicaError extends NotAppliedError {
  constructor(message: string, fields: readonly string[], stored: boolean, opts: LoomErrorOptions = {}) {
    super(message, fields, stored, { ...opts, code: "GUARD_NOT_APPLIED" });
  }
}
/** 429: rate limited past the pacing budget; `retryAfterS` is the server's hint. */
export class RateLimited extends LoomError {
  readonly retryAfterS: number;
  constructor(message: string, retryAfterS: number, opts: LoomErrorOptions = {}) {
    super(message, opts);
    this.retryAfterS = retryAfterS;
  }
}
/** 5xx after the transport's retries, or a connection that never got a response. */
export class BackendUnavailable extends LoomError {}
/**
 * 503 with code IDEMPOTENT_IN_PROGRESS: the first request with this
 * Idempotency-Key still runs. Retried after `retryAfterS` (the transport does,
 * for an idempotent op); the retry gets the first request's answer.
 */
export class IdempotentInProgress extends BackendUnavailable {
  readonly retryAfterS: number;
  constructor(message: string, retryAfterS: number, opts: LoomErrorOptions = {}) {
    super(message, opts);
    this.retryAfterS = retryAfterS;
  }
}
/**
 * `code` of a `BackendUnavailable` whose request got no complete response. Its message
 * names the base URL, which holds no `user:password@`, query or fragment:
 * `<op>: cannot reach <baseUrl>: …` (the connection failed),
 * `no response from <baseUrl>: …` or `response from <baseUrl> cut off: …` (the call may
 * have run); `.retryable` says which. Stable, so a caller can branch on it the way it
 * branches on a server `detail.code`.
 */
export const NETWORK_ERROR_CODE = "NETWORK";
/**
 * `code` of a `LoomError` for a 2xx whose body is not JSON — a proxy or
 * gateway page, most often. The request may have been processed, so it is
 * not retried; `detail.message` holds the first 200 characters of the body.
 */
export const INVALID_RESPONSE_CODE = "INVALID_RESPONSE";
/** The request exceeded the per-call timeout. */
export class TimeoutError extends LoomError {}

/**
 * Map a non-2xx response to the error subclass the Python SDK would raise: a `reason` with
 * a class of its own under its code first (`REASON_CLASSES`), then the code and the status;
 * `retryAfterS` feeds a 429's `RateLimited`.
 */
export function errorFromResponse(
  op: string,
  status: number,
  body: unknown,
  requestId: string,
  retryAfterS = DEFAULT_RETRY_AFTER_S,
): LoomError {
  const detail = extractDetail(body);
  const code = String(detail.code ?? "");
  const message = String(detail.message ?? "") || `${op}: HTTP ${status}`;
  const opts: LoomErrorOptions = { status, code, requestId, detail, op };
  // A 429 is always RateLimited and a 5xx always BackendUnavailable, whatever the reason.
  const byReason =
    typeof detail.reason === "string" && status !== 429 && status < 500 ? REASON_CLASSES.get(detail.reason) : undefined;
  if (byReason === "DelegationRequired" && code === "AUTH_INVALID") {
    return new DelegationRequired(message, String(detail.consent_link ?? ""), opts);
  }
  if (byReason === "LabelRefused" && code === "VALIDATION_FAILED") return new LabelRefused(message, opts);
  if (status === 429) return new RateLimited(message, retryAfterS, opts);
  if (status === 422 && code === "SECRET_REFUSED") return new SecretRefused(message, opts);
  if (status === 400 || status === 422) return new ValidationError(message, opts);
  if (status === 401 || status === 403) return new AuthError(message, opts);
  if (status === 404) return new NotFound(message, opts);
  if (status === 409 && code === "IDEMPOTENT_CONFLICT") return new IdempotentConflict(message, opts);
  if (status === 409 && code === "WRONG_CELL") return new WrongCell(message, opts);
  if (status === 409 && code === "ANSWER_ALREADY_STARTED") return new AnswerAlreadyStarted(message, opts);
  // The store refused an override: no precondition, and not retried.
  if (status === 409 && code === "OVERRIDE_NOT_STORED") return new LoomError(message, opts);
  if (status === 409 || status === 412) return new PreconditionFailed(message, opts);
  if (status === 423) return new Locked(message, opts);
  if (status === 503 && code === "IDEMPOTENT_IN_PROGRESS") return new IdempotentInProgress(message, retryAfterS, opts);
  if (status >= 500) return new BackendUnavailable(message, opts);
  return new LoomError(message, opts);
}

function extractDetail(body: unknown): LoomErrorDetail {
  if (body && typeof body === "object") {
    const d = (body as { detail?: unknown }).detail;
    if (d && typeof d === "object") return d as LoomErrorDetail;
    if (typeof d === "string") return { message: d };
    return body as LoomErrorDetail;
  }
  if (typeof body === "string" && body) return { message: body.slice(0, 500) };
  return {};
}

// Node's fetch failures that come before any byte of the request is sent.
const CONNECT_CODES: ReadonlySet<string> = new Set([
  "ECONNREFUSED",
  "ENOTFOUND",
  "EAI_AGAIN",
  "EHOSTUNREACH",
  "ENETUNREACH",
  "UND_ERR_CONNECT_TIMEOUT",
]);

interface ErrorLike {
  code?: unknown;
  syscall?: unknown;
  cause?: unknown;
  errors?: unknown;
}

// How deep connectFailed follows `cause` and `errors` before giving up.
export const CAUSE_DEPTH = 4;

/**
 * Whether `e`, or an error it wraps, is a failure to connect: the request never left, so
 * resending it is safe. Reads `code` on the error, its causes and each entry of an
 * `AggregateError` (Node's fetch sets it on the cause, node-fetch on the error); a timeout
 * counts when it timed out connecting. Other runtimes' fetch errors name no such code.
 */
export function connectFailed(e: unknown): boolean {
  const seen = (x: unknown, depth: number): boolean => {
    if (!x || typeof x !== "object" || depth > CAUSE_DEPTH) return false;
    const err = x as ErrorLike;
    if (typeof err.code === "string" && CONNECT_CODES.has(err.code)) return true;
    if (err.code === "ETIMEDOUT" && err.syscall === "connect") return true;
    if (Array.isArray(err.errors) && err.errors.some((y) => seen(y, depth + 1))) return true;
    return seen(err.cause, depth + 1);
  };
  return seen(e, 0);
}
