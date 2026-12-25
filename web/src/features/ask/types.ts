/**
 * Meridian — Ask feature contract.
 *
 * Conversation/message shapes, pipeline-stage state and the runtime helpers
 * that turn raw backend payloads into those shapes. The normalizers live here
 * (next to the types they produce) so `useAskStream` and `EvidenceLens` accept
 * exactly the same truth about a chunk or a verification verdict.
 */
import type {
  Entity,
  GuardrailResult,
  QueryResponse,
  SearchResult,
  VerificationSummary,
} from '../../core/types';

/* -------------------------------------------------------------------------- */
/* Conversation                                                               */
/* -------------------------------------------------------------------------- */

export type AskRole = 'user' | 'assistant';

export interface NormalizedQueryResponse extends QueryResponse {
  debug: Record<string, unknown>;
  provider: string | null;
  model: string | null;
}

export type AskMessageStatus = 'streaming' | 'complete' | 'error' | 'aborted';

export interface AskMessage {
  id: string;
  role: AskRole;
  /** Markdown for assistant turns, plain text for user turns. */
  content: string;
  createdAt: number;
  /** Set on assistant turns while (and after) streaming. */
  startedAt: number | null;
  completedAt: number | null;
  status: AskMessageStatus;
  /** Full envelope, populated when the terminal SSE frame (or fallback) lands. */
  response: NormalizedQueryResponse | null;
  sources: SearchResult[];
  verification: VerificationSummary | null;
  pipeline: PipelineStage[];
  elapsedMs: number | null;
  error: string | null;
  degradedReason: string | null;
  retryWarnings: string[];
  refusal: boolean;
  /** True when the SSE transport failed and `POST /v1/query` produced the answer. */
  usedFallback: boolean;
}

/* -------------------------------------------------------------------------- */
/* Pipeline                                                                   */
/* -------------------------------------------------------------------------- */

export type PipelineStageId = 'guardrail' | 'retrieval' | 'rerank' | 'generation' | 'verification';

export type PipelineStageStatus = 'pending' | 'active' | 'complete' | 'failed' | 'aborted' | 'skipped';

export interface PipelineStage {
  id: PipelineStageId;
  label: string;
  status: PipelineStageStatus;
  detail: string | null;
  ms: number | null;
}

/* -------------------------------------------------------------------------- */
/* Controls & lens                                                            */
/* -------------------------------------------------------------------------- */

export interface AskControls {
  top_k: number;
  max_cycles: number;
  enforce_guardrails: boolean;
}

export const DEFAULT_ASK_CONTROLS: AskControls = {
  top_k: 5,
  max_cycles: 3,
  enforce_guardrails: true,
};

export const CONTROL_LIMITS = {
  top_k: { min: 1, max: 20 },
  max_cycles: { min: 1, max: 4 },
} as const;

export type EvidenceTab = 'cited' | 'lab' | 'guardrails';

/** Integer-ms display: backend timings arrive as long floats; never show them raw. */
export function formatMs(ms: number): string {
  return Number.isFinite(ms) ? `${Math.round(ms)}ms` : '—';
}

/** `1 cycle` / `2 cycles` — pluralize without a bespoke helper per call site. */
export function pluralize(count: number, one: string, many = `${one}s`): string {
  return `${count.toLocaleString()} ${count === 1 ? one : many}`;
}

export interface EvidenceLensState {
  open: boolean;
  tab: EvidenceTab;
  /** Assistant message the lens is inspecting; `null` = most recent. */
  messageId: string | null;
  /** 1-based citation marker that was clicked, if any. */
  citation: number | null;
}

export interface SamplePrompt {
  id: string;
  title: string;
  prompt: string;
}

/** Corpus-agnostic fallbacks, used until (or unless) Vault titles load. */
export const GENERIC_SAMPLE_PROMPTS: readonly SamplePrompt[] = [
  {
    id: 'overview',
    title: 'Corpus overview',
    prompt: 'What does this corpus cover? Summarize its main topics and how the documents relate.',
  },
  {
    id: 'comparison',
    title: 'Compare sources',
    prompt: 'Where do these documents agree, and where do they differ?',
  },
  {
    id: 'troubleshoot',
    title: 'Find gaps',
    prompt: 'What key questions does this corpus leave unanswered?',
  },
] as const;

const ACRONYM_CASING: Array<[RegExp, string]> = [
  [/\bfastapi\b/gi, 'FastAPI'],
  [/\blitellm\b/gi, 'LiteLLM'],
  [/\bqdrant\b/gi, 'Qdrant'],
];

/** Strip numeric filename prefixes and normalize common acronym/spelling quirks for display. */
export function cleanDocumentTitle(raw: string): string {
  let title = raw.trim();
  // Drop leading numeric prefixes like "01 ", "03_", "2 - ", "001."
  title = title.replace(/^\d+[\s._-]+/, '').trim();
  // Drop common file extensions for display
  title = title.replace(/\.(pdf|md|txt|docx|html?)$/i, '').trim();
  for (const [pattern, replacement] of ACRONYM_CASING) {
    title = title.replace(pattern, replacement);
  }
  // Normalize British "Summarise" to US "Summarize" in display text
  title = title.replace(/\bSummarise\b/g, 'Summarize').replace(/\bsummarise\b/g, 'summarize');
  // Collapse whitespace
  title = title.replace(/\s+/g, ' ').trim();
  return title || raw.trim();
}

/** Document titles from a Vault payload (`[]`, `{documents|items|results|data}`), deduped. */
export function documentTitlesFromPayload(raw: unknown): string[] {
  const list = Array.isArray(raw)
    ? raw
    : isRecord(raw)
      ? (['documents', 'items', 'results', 'data'] as const).reduce<unknown[]>(
          (found, key) => (found.length > 0 ? found : Array.isArray(raw[key]) ? raw[key] : found),
          [],
        )
      : [];
  const seen = new Set<string>();
  const titles: string[] = [];
  for (const item of list) {
    if (!isRecord(item)) continue;
    const title = asString(item['title'] ?? item['name'] ?? item['filename']).trim();
    if (!title || title === 'Untitled document') continue;
    const key = title.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    titles.push(title);
  }
  return titles;
}

const PROMPT_TEMPLATES = [
  (title: string) => `Give me a clear overview of "${title}" — main points, key takeaways, and what matters most.`,
  (title: string) => `How does "${title}" compare to the rest of this corpus? Call out what is unique or conflicting.`,
  (title: string) => `What setup steps or practical actions does "${title}" recommend? Summarize them clearly.`,
  (title: string) => `What problems or troubleshooting guidance does "${title}" cover? List the likely fixes.`,
] as const;

/**
 * Welcome cards derived from loaded document titles, padded with generic
 * corpus prompts. Uses varied templates and cleaned display titles.
 */
export function samplePromptsForTitles(
  titles: readonly string[],
  limit = 3,
): SamplePrompt[] {
  const seen = new Set<string>();
  const cleaned: string[] = [];
  for (const raw of titles) {
    const title = cleanDocumentTitle(raw);
    if (!title) continue;
    const key = title.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    cleaned.push(title);
  }
  const prompts: SamplePrompt[] = cleaned.slice(0, limit).map((title, index) => {
    const shortTitle = title.length > 120 ? `${title.slice(0, 119)}…` : title;
    const cardTitle = title.length > 48 ? `${title.slice(0, 47)}…` : title;
    const template = PROMPT_TEMPLATES[index % PROMPT_TEMPLATES.length] ?? PROMPT_TEMPLATES[0];
    return {
      id: `doc-${index}`,
      title: cardTitle,
      prompt: template(shortTitle),
    };
  });
  for (const generic of GENERIC_SAMPLE_PROMPTS) {
    if (prompts.length >= limit) break;
    prompts.push(generic);
  }
  return prompts.slice(0, limit);
}

/** True when the serving/provider metadata indicates the deterministic mock. */
export function isMockServing(
  response: Pick<NormalizedQueryResponse, 'serving' | 'serving_model' | 'serving_provider'> | null | undefined,
): boolean {
  if (!response) return false;
  const provider = (response.serving?.provider ?? response.serving_provider ?? '').toLowerCase();
  const model = (response.serving?.model ?? response.serving_model ?? '').toLowerCase();
  return provider === 'mock' || model.startsWith('deterministic-mock');
}

/* -------------------------------------------------------------------------- */
/* Primitive guards                                                           */
/* -------------------------------------------------------------------------- */

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

export function asNumber(value: unknown, fallback: number): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function asNullableNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const parsed = asNumber(value, Number.NaN);
  return Number.isFinite(parsed) ? parsed : null;
}

function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.map((item) => (typeof item === 'string' ? item : String(item))).filter(Boolean);
}

function asNumberArray(value: unknown): number[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) => asNumber(item, Number.NaN))
    .filter((item): item is number => Number.isFinite(item));
}

/* -------------------------------------------------------------------------- */
/* Search results                                                             */
/* -------------------------------------------------------------------------- */

const RESULT_ENVELOPE_KEYS = [
  'results',
  'chunks',
  'hits',
  'source_chunks',
  'sources',
  'matches',
  'fused',
  'hybrid',
  'dense',
  'sparse',
] as const;

/** One chunk → `SearchResult`, filling every required field defensively. */
function normalizeSearchResult(raw: unknown, index: number): SearchResult | null {
  if (!isRecord(raw)) return null;

  const metadata = isRecord(raw.metadata) ? raw.metadata : {};
  const chunkId = asString(raw.chunk_id ?? raw.id ?? raw.chunkId);
  const text = asString(raw.text ?? raw.content ?? raw.chunk_text);
  if (!chunkId && !text) return null;

  return {
    chunk_id: chunkId || `chunk_${index}`,
    document_id: asString(raw.document_id ?? raw.doc_id ?? raw.documentId),
    text,
    score: asNumber(raw.score ?? raw.relevance_score ?? raw.fused_score, 0),
    retrieval_method: asString(raw.retrieval_method ?? raw.method ?? raw.retriever, 'unknown'),
    metadata,
    rank: asNullableNumber(raw.rank) ?? index + 1,
    filename: asString(raw.filename ?? raw.file_name ?? metadata['filename'], 'unknown'),
    title: asString(raw.title ?? raw.document_title ?? metadata['title'], 'Untitled document'),
    page_start: asNullableNumber(raw.page_start ?? raw.page ?? metadata['page']),
    heading_path: asString(raw.heading_path ?? raw.section ?? raw.heading),
    scores: isRecord(raw.scores) ? raw.scores : {},
    chunk_index: asNullableNumber(raw.chunk_index),
  };
}

/**
 * Normalize anything the backend calls a chunk list: a bare array, an envelope
 * (`results` / `chunks` / `dense` / `hybrid` / …), or a single chunk object.
 */
export function normalizeSearchResults(input: unknown): SearchResult[] {
  if (Array.isArray(input)) {
    return input
      .map((item, index) => normalizeSearchResult(item, index))
      .filter((item): item is SearchResult => item !== null);
  }

  if (isRecord(input)) {
    for (const key of RESULT_ENVELOPE_KEYS) {
      const nested = input[key];
      if (Array.isArray(nested) && nested.length > 0) {
        const normalized = normalizeSearchResults(nested);
        if (normalized.length > 0) return normalized;
      }
    }
    const single = normalizeSearchResult(input, 0);
    return single ? [single] : [];
  }

  return [];
}

/* -------------------------------------------------------------------------- */
/* Verification                                                               */
/* -------------------------------------------------------------------------- */

const VERIFICATION_STATUSES = [
  'citations_ok',
  'citations_failed',
  'supported',
  'unsupported',
  'unchecked',
] as const;

const VERIFICATION_SCOPES = [
  'format_and_numeric_consistency',
  'llm_judgment',
  'unchecked',
] as const;

function isVerificationStatus(value: string): value is VerificationSummary['status'] {
  return (VERIFICATION_STATUSES as readonly string[]).includes(value);
}

function isVerificationScope(value: string): value is VerificationSummary['scope'] {
  return (VERIFICATION_SCOPES as readonly string[]).includes(value);
}

/** Always returns a verdict — unknown payloads degrade to `unchecked`. */
export function normalizeVerification(input: unknown): VerificationSummary {
  const raw = isRecord(input) ? input : {};
  const status = asString(raw.status);
  const scope = asString(raw.scope);

  return {
    status: isVerificationStatus(status) ? status : 'unchecked',
    scope: isVerificationScope(scope) ? scope : 'unchecked',
    invalid_citations: asNumberArray(raw.invalid_citations),
    uncited_claims: asStringArray(raw.uncited_claims),
    numeric_mismatches: asStringArray(raw.numeric_mismatches),
    unsupported_claims: asStringArray(raw.unsupported_claims),
    contradictions: asStringArray(raw.contradictions),
    details: raw.details === null || raw.details === undefined ? null : asString(raw.details),
  };
}

/* -------------------------------------------------------------------------- */
/* Query envelope                                                             */
/* -------------------------------------------------------------------------- */

function normalizeEntities(input: unknown): Entity[] {
  if (!Array.isArray(input)) return [];
  return input.flatMap((item): Entity[] => {
    if (!isRecord(item)) return [];
    const name = asString(item.name);
    if (!name) return [];
    return [
      {
        name,
        normalized_name: asString(item.normalized_name, name.toLowerCase()),
        entity_type: asString(item.entity_type, 'unknown'),
        properties: isRecord(item.properties) ? item.properties : {},
        document_ids: asStringArray(item.document_ids),
        chunk_ids: asStringArray(item.chunk_ids),
      },
    ];
  });
}

export type RefusalAnswerStatus = 'refused' | 'insufficient';

/** Explicit refusal-family outcomes from `answer_status`, when reported. */
export function answerStatusRefusal(
  status: string | null | undefined,
): RefusalAnswerStatus | null {
  const value = (status ?? '').trim().toLowerCase();
  if (value === 'refused') return 'refused';
  if (value.startsWith('insufficient')) return 'insufficient';
  return null;
}

function normalizeRetryWarnings(input: unknown): string[] {
  if (typeof input === 'string') return input.trim().length > 0 ? [input.trim()] : [];
  return asStringArray(input);
}

/**
 * A terminal SSE frame may carry the whole envelope, a partial one, or only an
 * answer string. This produces a complete `QueryResponse` either way, so callers
 * never have to guard field-by-field.
 */
export function normalizeQueryResponse(input: unknown): NormalizedQueryResponse | null {
  if (!isRecord(input)) return null;

  const sourceChunks = normalizeSearchResults(input.source_chunks ?? input.sources);
  const sources = normalizeSearchResults(input.sources ?? input.source_chunks);
  const verification = normalizeVerification(input.verification);
  const answer = asString(input.answer);

  const looksLikeResponse =
    typeof input.answer === 'string' ||
    sourceChunks.length > 0 ||
    isRecord(input.verification) ||
    typeof input.verified === 'boolean' ||
    typeof input.answer_status === 'string';

  if (!looksLikeResponse) return null;

  const answerStatus = asString(input.answer_status, 'answered');
  const serving = isRecord(input.serving) ? input.serving : {};
  const review = isRecord(input.review_status) ? input.review_status : {};
  const timings = isRecord(input.timings_ms) ? input.timings_ms : {};

  const timingsMs: Record<string, number> = {};
  for (const [key, value] of Object.entries(timings)) {
    const parsed = asNumber(value, Number.NaN);
    if (Number.isFinite(parsed)) timingsMs[key] = parsed;
  }

  return {
    query: asString(input.query),
    answer,
    source_chunks: sourceChunks,
    entities: normalizeEntities(input.entities),
    cycle_count: asNumber(input.cycle_count, 0),
    verified: input.verified === true,
    refusal: input.refusal === true || answerStatusRefusal(answerStatus) !== null,
    execution_time_ms: asNumber(input.execution_time_ms, 0),
    degraded_reason:
      input.degraded_reason === null || input.degraded_reason === undefined
        ? null
        : asString(input.degraded_reason),
    serving_provider:
      input.serving_provider === null || input.serving_provider === undefined
        ? null
        : asString(input.serving_provider),
    serving_model:
      input.serving_model === null || input.serving_model === undefined
        ? null
        : asString(input.serving_model),
    serving: {
      provider:
        serving.provider === null || serving.provider === undefined
          ? null
          : asString(serving.provider),
      model:
        serving.model === null || serving.model === undefined ? null : asString(serving.model),
      fresh: serving.fresh === true,
    },
    answer_status: answerStatus,
    retry_warnings: normalizeRetryWarnings(input.retry_warnings),
    verification,
    debug: isRecord(input.debug) ? input.debug : {},
    sources,
    request_id:
      input.request_id === null || input.request_id === undefined
        ? null
        : asString(input.request_id),
    trace_id:
      input.trace_id === null || input.trace_id === undefined ? null : asString(input.trace_id),
    review_status: { flagged_chunk_ids: asStringArray(review.flagged_chunk_ids) },
    provider:
      input.provider === null || input.provider === undefined ? null : asString(input.provider),
    model: input.model === null || input.model === undefined ? null : asString(input.model),
    timings_ms: timingsMs,
    usage: isRecord(input.usage) ? input.usage : null,
  };
}

/* -------------------------------------------------------------------------- */
/* Retrieval Lab                                                              */
/* -------------------------------------------------------------------------- */

/**
 * Effective retrieval parameters echoed by `POST /v1/retrieve` after a run.
 * `null` means the backend did not report that field.
 */
export interface RetrievalParams {
  top_k: number | null;
  pool: number | null;
  rrf_k: number | null;
  rerank: boolean | null;
  review_penalty: number | null;
  expand_adjacent: boolean | null;
  adjacent_window: number | null;
  /** Reported from settings; `/v1/retrieve` reports it but does not apply it. */
  min_dense_score: number | null;
}

export const EMPTY_RETRIEVAL_PARAMS: RetrievalParams = {
  top_k: null,
  pool: null,
  rrf_k: null,
  rerank: null,
  review_penalty: null,
  expand_adjacent: null,
  adjacent_window: null,
  min_dense_score: null,
};

function asNullableBoolean(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null;
}

export function normalizeRetrievalParams(input: unknown): RetrievalParams {
  if (!isRecord(input)) return EMPTY_RETRIEVAL_PARAMS;
  return {
    top_k: asNullableNumber(input.top_k),
    pool: asNullableNumber(input.pool),
    rrf_k: asNullableNumber(input.rrf_k),
    rerank: asNullableBoolean(input.rerank),
    review_penalty: asNullableNumber(input.review_penalty),
    expand_adjacent: asNullableBoolean(input.expand_adjacent),
    adjacent_window: asNullableNumber(input.adjacent_window),
    min_dense_score: asNullableNumber(input.min_dense_score),
  };
}

/** The overrides `/v1/retrieve` accepts on top of `query` and `top_k`. */
export interface RetrievalOverrides {
  top_k: number;
  expand: boolean;
  adjacent_window: number;
  /** `null` leaves reranking to the backend's configured default. */
  rerank: boolean | null;
}

export const DEFAULT_RETRIEVAL_OVERRIDES: RetrievalOverrides = {
  top_k: 5,
  expand: false,
  adjacent_window: 1,
  rerank: null,
};

export const RETRIEVAL_LIMITS = {
  top_k: { min: 1, max: 20 },
  adjacent_window: { min: 1, max: 5 },
} as const;

/**
 * Request body for `POST /v1/retrieve`.
 * `adjacent_window` is only valid together with `expand: true`.
 */
export function buildRetrievePayload(
  query: string,
  overrides: RetrievalOverrides,
): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    query: query.trim(),
    top_k: overrides.top_k,
    debug: true,
  };
  if (overrides.expand) {
    payload.expand = true;
    payload.adjacent_window = overrides.adjacent_window;
  }
  if (overrides.rerank !== null) payload.rerank = overrides.rerank;
  return payload;
}

/* -------------------------------------------------------------------------- */
/* Guardrails                                                                 */
/* -------------------------------------------------------------------------- */

export function normalizeGuardrailResult(input: unknown): GuardrailResult | null {
  if (!isRecord(input)) return null;
  const hasSignal =
    typeof input.allowed === 'boolean' ||
    typeof input.sanitized_text === 'string' ||
    Array.isArray(input.policy_violations);
  if (!hasSignal) return null;

  const railsRaw = input.rails_checked ?? input.rails;
  const railsChecked = Array.isArray(railsRaw)
    ? railsRaw.flatMap((rail): string[] =>
        typeof rail === 'string' && rail.trim().length > 0
          ? [rail.trim()]
          : typeof rail === 'number'
            ? [String(rail)]
            : [],
      )
    : typeof railsRaw === 'string' && railsRaw.trim().length > 0
      ? [railsRaw.trim()]
      : null;

  return {
    allowed: input.allowed === true,
    sanitized_text: asString(input.sanitized_text),
    policy_violations: asStringArray(input.policy_violations),
    action_taken: asString(input.action_taken, input.allowed === true ? 'allow' : 'block'),
    rails_checked: railsChecked !== null && railsChecked.length > 0 ? railsChecked : null,
    mode:
      typeof input.mode === 'string' && input.mode.trim().length > 0 ? input.mode.trim() : null,
  };
}
