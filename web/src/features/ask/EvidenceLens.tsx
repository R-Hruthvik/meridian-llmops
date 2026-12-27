/**
 * Meridian — Evidence Lens.
 *
 * A right-hand slide-over that answers one question: "where did that sentence
 * come from?". Three tabs, three backend surfaces:
 *
 *   1. Cited Evidence  — the chunks behind this answer + the verification verdict.
 *   2. Retrieval Lab   — `POST /v1/retrieve` with `debug: true`, no LLM involved.
 *   3. Guardrail Check — `POST /v1/guardrails/check` against arbitrary text.
 */
import { AnimatePresence, motion } from 'framer-motion';
import {
  Ban,
  Check,
  ChevronDown,
  FileText,
  Files,
  FlaskConical,
  Hash,
  Loader2,
  Search,
  ShieldCheck,
  Sparkles,
  X,
  type LucideIcon,
} from 'lucide-react';
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

import { StatusBadge, type StatusTone } from '../../components/shell/StatusBadge';
import { useBodyScrollLock, useCloseOnNavigate, useModalA11y } from '../../components/ui/SideDrawer';
import { ApiError, apiFetch } from '../../core/api';
import { DRAWER_SLIDE, SCRIM_FADE, SPRING_GENTLE, SPRING_SNAPPY } from '../../core/motion';
import type { GuardrailResult, SearchResult, VerificationSummary } from '../../core/types';
import {
  asNumber,
  buildRetrievePayload,
  DEFAULT_RETRIEVAL_OVERRIDES,
  formatMs,
  EMPTY_RETRIEVAL_PARAMS,
  isRecord,
  normalizeGuardrailResult,
  normalizeRetrievalParams,
  normalizeSearchResults,
  RETRIEVAL_LIMITS,
  type EvidenceTab,
  type RetrievalOverrides,
  type RetrievalParams,
} from './types';

/* -------------------------------------------------------------------------- */
/* Shared presentation helpers                                                */
/* -------------------------------------------------------------------------- */

function cx(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(' ');
}

/** Verdict → badge tone. Exported so AskView renders the same verdict identically. */
export function verificationTone(verification: VerificationSummary | null): StatusTone {
  if (!verification || verification.status === 'unchecked') return 'neutral';
  if (verification.status === 'citations_ok' || verification.status === 'supported') return 'ok';
  return 'fail';
}

export function verificationLabel(verification: VerificationSummary | null): string {
  if (!verification) return 'unverified';
  if (verification.status === 'unchecked') return 'not checked';
  return verification.status.replace(/_/g, ' ');
}

/** Citation markers in an answer (`[1]`, `[2,4]`, `[3-5]`) → 1-based source indices. */
export function citationIndices(answer: string): Set<number> {
  const indices = new Set<number>();
  const pattern = /\[(\d+(?:\s*[,\u2013\u2014-]\s*\d+)*)\]/g;
  let match = pattern.exec(answer);
  while (match) {
    for (const part of (match[1] ?? '').split(/\s*[,\u2013\u2014-]\s*/)) {
      const value = Number(part);
      if (Number.isInteger(value) && value > 0) indices.add(value);
    }
    match = pattern.exec(answer);
  }
  return indices;
}

function plural(count: number, one: string, many = `${one}s`): string {
  return `${count.toLocaleString()} ${count === 1 ? one : many}`;
}

function scorePercent(score: number): number {
  if (!Number.isFinite(score)) return 0;
  const scaled = score <= 1 ? score * 100 : score;
  return Math.max(0, Math.min(100, Math.round(scaled)));
}

/** Max attainable RRF score: a chunk ranked first by both retrievers. */
export function rrfCeiling(rrfK: number | null | undefined): number {
  const k =
    typeof rrfK === 'number' && Number.isFinite(rrfK) && rrfK > 0 ? rrfK : 60;
  return 2 / (k + 1);
}

/** Display-only cleanup for headings/metadata that may contain leaked Markdown/HTML. */
export function sanitizeHeading(value: string): string {
  if (!value) return value;
  return value
    .replace(/\s*\[¶\]\((https?:[^\s)]+)\)\s*/gi, ' ')
    .replace(/\[([^\]]+)\]\((https?:[^\s)]+)\)/g, '$1')
    .replace(/\\([.()\[\]{}*_`#>!|-])/g, '$1')
    .replace(/\s+/g, ' ')
    .trim();
}

function formatRankLabel(key: string): string {
  const rank = key.match(/^(dense|bm25|sparse|hybrid|rerank)_rank$/i);
  if (rank) {
    const name = rank[1].toLowerCase();
    const pretty = name === 'bm25' ? 'BM25' : name.charAt(0).toUpperCase() + name.slice(1);
    return `${pretty} rank`;
  }
  return key.replace(/_/g, ' ');
}

function formatScoreValue(key: string, value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return String(value);
  if (/_rank$/i.test(key)) return `#${Math.round(value)}`;
  return value.toFixed(3);
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/** Highlight the meaningful words of the question inside a chunk. */
function HighlightedText({ text, query }: { text: string; query: string }): ReactNode {
  const terms = useMemo(() => {
    const words = query
      .toLowerCase()
      .split(/[^a-z0-9]+/g)
      .filter((word) => word.length > 3);
    return new Set(words.slice(0, 10));
  }, [query]);

  const parts = useMemo(() => {
    if (terms.size === 0) return null;
    // Word boundaries + longest-first: "stores" must not light up the
    // "store" inside other words, and vice versa.
    const ordered = [...terms].sort((a, b) => b.length - a.length);
    const pattern = new RegExp(`\\b(${ordered.map(escapeRegExp).join('|')})\\b`, 'gi');
    return text.split(pattern);
  }, [text, terms]);

  if (!parts) return text;

  return parts.map((part, index) =>
    terms.has(part.toLowerCase()) ? (
      <mark key={index} className="rounded-[3px] bg-warn/25 px-0.5 text-ink">
        {part}
      </mark>
    ) : (
      <Fragment key={index}>{part}</Fragment>
    ),
  );
}

/* -------------------------------------------------------------------------- */
/* Small primitives                                                           */
/* -------------------------------------------------------------------------- */

function ScoreBar({
  score,
  ceiling,
  muted = false,
  label = 'RRF',
}: {
  score: number;
  ceiling?: number;
  muted?: boolean;
  label?: string;
}) {
  const percent =
    ceiling !== undefined && ceiling > 0 && Number.isFinite(score)
      ? Math.max(0, Math.min(100, Math.round((score / ceiling) * 100)))
      : scorePercent(score);
  const showMax = ceiling !== undefined && ceiling > 0 && Number.isFinite(ceiling);
  return (
    <div className="flex items-center gap-2">
      <div
        className={cx(
          'h-1.5 flex-1 overflow-hidden rounded-full',
          muted ? 'bg-ink/10 dark:bg-white/10' : 'bg-subtle dark:bg-white/10',
        )}
      >
        <motion.div
          className={cx(
            'h-full rounded-full',
            muted ? 'bg-ink/35 dark:bg-white/30' : 'bg-gradient-to-r from-accent/70 to-accent',
          )}
          initial={{ width: 0 }}
          animate={{ width: `${percent}%` }}
          transition={SPRING_GENTLE}
        />
      </div>
      <span
        className={cx(
          'tabular shrink-0 text-right text-[10px]',
          muted ? 'text-ink-faint' : 'text-ink-muted',
        )}
        title={showMax ? `${label} ${score.toFixed(3)} / ${ceiling.toFixed(3)} max` : score.toFixed(3)}
      >
        {showMax ? `${label.toLowerCase()} ${score.toFixed(3)} / ${ceiling.toFixed(3)} max` : score.toFixed(3)}
      </span>
    </div>
  );
}

function IssueList({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <div className="mt-2">
      <p className="text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint">{title}</p>
      <ul className="mt-1 flex flex-col gap-1">
        {items.map((item, index) => (
          <li key={`${title}-${index}`} className="flex gap-1.5 text-[11.5px] leading-snug text-ink-muted">
            <span className="mt-[5px] h-1 w-1 shrink-0 rounded-full bg-fail/70" aria-hidden="true" />
            <span className="min-w-0 break-words">{item}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Verification panel                                                         */
/* -------------------------------------------------------------------------- */

function VerificationPanel({
  verification,
  refusalLike = false,
}: {
  verification: VerificationSummary | null;
  refusalLike?: boolean;
}) {
  if (!verification) {
    return (
      <div className="rounded-md border border-hairline bg-subtle/50 px-3 py-2.5">
        <p className="text-[11.5px] text-ink-muted">
          Not verified · {refusalLike ? 'skipped on refusal' : 'verification skipped'}.
        </p>
      </div>
    );
  }

  const issues =
    verification.invalid_citations.length +
    verification.uncited_claims.length +
    verification.numeric_mismatches.length +
    verification.unsupported_claims.length +
    verification.contradictions.length;
  const unchecked = verification.status === 'unchecked' || verification.scope === 'unchecked';

  if (unchecked) {
    return (
      <div className="rounded-md border border-hairline bg-subtle/50 px-3 py-2.5">
        <p className="text-[11.5px] text-ink-muted">
          Not verified · {refusalLike ? 'skipped on refusal' : 'verification skipped'}
        </p>
      </div>
    );
  }

  return (
    <div className="rounded-md border border-hairline bg-subtle/50 px-3 py-2.5">
      <div className="flex flex-wrap items-center gap-1.5">
        <StatusBadge
          tone={verificationTone(verification)}
          size="sm"
          label={verificationLabel(verification)}
        />
        <span className="font-mono text-[10px] text-ink-faint">
          scope · {verification.scope.replace(/_/g, ' ')}
        </span>
        {issues === 0 ? (
          <span className="ml-auto inline-flex items-center gap-1 text-[10px] font-medium text-ok-ink">
            <Check className="h-3 w-3" strokeWidth={2.6} />
            no issues
          </span>
        ) : (
          <span className="ml-auto text-[10px] font-semibold text-fail-ink">{issues} issues</span>
        )}
      </div>

      {verification.invalid_citations.length > 0 ? (
        <div className="mt-2 flex flex-wrap items-center gap-1">
          <span className="text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint">
            invalid
          </span>
          {verification.invalid_citations.map((citation) => (
            <span
              key={`invalid-${citation}`}
              className="rounded-pill border border-fail/30 bg-fail-soft px-1.5 text-[10px] font-semibold tabular text-fail-ink"
            >
              [{citation}]
            </span>
          ))}
        </div>
      ) : null}

      <IssueList title="Uncited claims" items={verification.uncited_claims} />
      <IssueList title="Unsupported claims" items={verification.unsupported_claims} />
      <IssueList title="Numeric mismatches" items={verification.numeric_mismatches} />
      <IssueList title="Contradictions" items={verification.contradictions} />

      {verification.details ? (
        <p className="mt-2 border-t border-hairline pt-2 text-[11px] leading-snug text-ink-muted">
          {verification.details}
        </p>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Chunk card                                                                 */
/* -------------------------------------------------------------------------- */

interface ChunkCardProps {
  result: SearchResult;
  index: number;
  query: string;
  highlighted?: boolean;
  flagged?: boolean;
  /** Effective RRF constant for this result set; defaults to 60. */
  rrfK?: number | null;
  /** Muted rendering for uncited/refusal chunks (de-emphasize relevance). */
  muted?: boolean;
}

/** Scores worth surfacing first: fused/stage scores, then ranks. */
const SCORE_ORDER = ['final', 'dense', 'bm25', 'rerank', 'dense_rank', 'bm25_rank', 'rrf'] as const;

function ChunkCard({
  result,
  index,
  query,
  highlighted = false,
  flagged = false,
  rrfK = null,
  muted = false,
}: ChunkCardProps) {
  const [expanded, setExpanded] = useState(false);
  const rank = result.rank ?? index + 1;
  const isLong = result.text.length > 460;
  const scoreEntries = useMemo(() => {
    const order = (key: string): number => {
      const position = (SCORE_ORDER as readonly string[]).indexOf(key);
      return position === -1 ? SCORE_ORDER.length : position;
    };
    return Object.entries(result.scores)
      // Absent/null stage scores (e.g. no rerank run) render no chip at all.
      .filter(([key, value]) => key !== 'rrf' && value !== null && value !== undefined && value !== '')
      .sort(([left], [right]) => order(left) - order(right))
      .slice(0, 6);
  }, [result.scores]);

  const heading = sanitizeHeading(result.heading_path);
  const ceiling = rrfCeiling(rrfK);
  const rrfScore =
    typeof result.scores?.rrf === 'number' && Number.isFinite(result.scores.rrf)
      ? (result.scores.rrf as number)
      : result.score;
  const bm25Rank = typeof result.scores?.bm25_rank === 'number' && Number.isFinite(result.scores.bm25_rank) ? Math.round(result.scores.bm25_rank) : null;
  const denseRank = typeof result.scores?.dense_rank === 'number' && Number.isFinite(result.scores.dense_rank) ? Math.round(result.scores.dense_rank) : null;
  const hybridRank = Number.isFinite(rank) ? Math.round(rank) : null;
  const showRankLift = bm25Rank !== null || denseRank !== null;

  return (
    <article
      data-chunk-id={result.chunk_id}
      className={cx(
        'group relative rounded-md border bg-elevated px-3 py-2.5 transition-colors',
        highlighted
          ? 'border-accent/50 ring-1 ring-accent/25'
          : 'border-hairline hover:border-accent/25',
        muted && !highlighted && 'opacity-[0.92]',
      )}
    >
      {highlighted ? (
        <motion.span
          layoutId="lens-active-chunk"
          className="absolute inset-y-0 left-0 w-[2px] rounded-full bg-accent"
          transition={SPRING_SNAPPY}
        />
      ) : null}

      <div className="flex items-start justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <span className="grid h-5 min-w-5 shrink-0 place-items-center rounded-[5px] border border-hairline bg-subtle px-1 text-[10px] font-semibold tabular text-ink-muted">
            {rank}
          </span>
          <span className="min-w-0">
            <span className="block truncate text-[12.5px] font-medium text-ink">{result.title}</span>
            <span className="block truncate font-mono text-[10px] text-ink-faint">
              {result.filename}
              {result.page_start !== null ? ` · p.${result.page_start}` : ''}
              {heading ? ` · ${heading}` : ''}
            </span>
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-1">
          {flagged ? (
            <StatusBadge tone="warn" size="sm" label="flagged" className="hidden sm:inline-flex" />
          ) : null}
          <span className="rounded-pill border border-hairline bg-subtle px-1.5 py-[2px] font-mono text-[9.5px] uppercase tracking-wide text-ink-muted">
            {result.retrieval_method}
          </span>
        </div>
      </div>

      <p
        className={cx(
          'mt-2 text-[12px] leading-[1.6] text-ink-muted',
          !expanded && isLong && 'line-clamp-4',
        )}
      >
        <HighlightedText text={result.text} query={query} />
      </p>

      {(showRankLift || scoreEntries.length > 0) ? (
        <div className="mt-2 flex flex-wrap items-center gap-1 border-t border-hairline pt-2">
          {showRankLift ? (
            <span
              className="inline-flex items-center gap-1 rounded-[5px] border border-accent/20 bg-accent-soft/60 px-1.5 py-[2px] font-mono text-[9.5px] text-accent"
              title="Why Hybrid Won: rank lift from lexical + dense retrieval into hybrid fusion"
            >
              <span className="font-semibold">Why Hybrid Won</span>
              <span className="text-accent/80">
                BM25 #{bm25Rank ?? '—'} · Dense #{denseRank ?? '—'} → Hybrid #{hybridRank ?? '—'}
              </span>
            </span>
          ) : null}
          {scoreEntries.map(([key, value]) => (
            <span
              key={key}
              className="rounded-[5px] border border-hairline/70 bg-subtle/80 px-1.5 py-[1px] font-mono text-[9.5px] text-ink-muted dark:bg-white/[0.04]"
            >
              <span className="text-ink-faint">{formatRankLabel(key)}</span>{' '}
              <span className="font-semibold text-ink-muted">{formatScoreValue(key, value)}</span>
            </span>
          ))}
        </div>
      ) : null}

      <div className="mt-2">
        <ScoreBar score={rrfScore} ceiling={ceiling} muted={muted} label="RRF" />
      </div>

      {isLong ? (
        <button
          type="button"
          onClick={() => setExpanded((current) => !current)}
          className="mt-1.5 inline-flex items-center gap-1 text-[10.5px] font-medium text-accent hover:underline"
        >
          <ChevronDown
            className={cx('h-3 w-3 transition-transform', expanded && 'rotate-180')}
            strokeWidth={2.4}
          />
          {expanded ? 'Collapse chunk' : 'Show full chunk'}
        </button>
      ) : null}

      <div className="mt-1.5 flex items-center gap-1 font-mono text-[9.5px] text-ink-faint">
        <Hash className="h-2.5 w-2.5" strokeWidth={2.4} />
        <span className="truncate" title={result.chunk_id}>{result.chunk_id}</span>
      </div>
    </article>
  );
}

/* -------------------------------------------------------------------------- */
/* Tab 1 — Cited Evidence                                                     */
/* -------------------------------------------------------------------------- */

interface CitedEvidenceTabProps {
  sources: SearchResult[];
  verification: VerificationSummary | null;
  /** The answer text, read for `[n]` citation markers. */
  answer: string;
  query: string;
  highlightedChunkId: string | null;
  flaggedChunkIds: string[];
}

function CitedEvidenceTab({
  sources,
  verification,
  answer,
  query,
  highlightedChunkId,
  flaggedChunkIds,
}: CitedEvidenceTabProps) {
  const rowRefs = useRef(new Map<string, HTMLElement>());

  /* The answer decides which chunks are actually cited; retrieval may have
     returned far more than the model used. */
  const citedIndices = useMemo(() => citationIndices(answer), [answer]);
  const cited = useMemo(
    () =>
      sources.flatMap((source, index) =>
        citedIndices.has(index + 1) ? [{ source, index }] : [],
      ),
    [citedIndices, sources],
  );
  const retrievedOnly = useMemo(
    () =>
      sources.flatMap((source, index) =>
        citedIndices.has(index + 1) ? [] : [{ source, index }],
      ),
    [citedIndices, sources],
  );
  const verificationUnchecked =
    !verification || verification.status === 'unchecked' || verification.scope === 'unchecked';
  const refusalLike = verificationUnchecked && cited.length === 0;
  const renderRows = (rows: Array<{ source: SearchResult; index: number }>, muted = false) =>
    rows.map(({ source, index }) => (
      <div
        key={`${source.chunk_id}-${index}`}
        ref={(node) => {
          if (node) rowRefs.current.set(source.chunk_id, node);
          else rowRefs.current.delete(source.chunk_id);
        }}
      >
        <ChunkCard
          result={source}
          index={index}
          query={query}
          highlighted={source.chunk_id === highlightedChunkId}
          flagged={flaggedChunkIds.includes(source.chunk_id)}
          muted={muted}
        />
      </div>
    ));

  useEffect(() => {
    if (!highlightedChunkId) return;
    const node = rowRefs.current.get(highlightedChunkId);
    if (!node) return;
    const timer = window.setTimeout(() => {
      if (typeof node.scrollIntoView === 'function') {
        node.scrollIntoView({ block: 'center', behavior: 'smooth' });
      }
    }, 260);
    return () => window.clearTimeout(timer);
  }, [highlightedChunkId]);

  return (
    <div className="flex flex-col gap-3">
      <VerificationPanel verification={verification} refusalLike={refusalLike} />

      {sources.length === 0 ? (
        <div className="flex flex-col items-center gap-2 rounded-md border border-dashed border-hairline px-4 py-10 text-center">
          <Files className="h-5 w-5 text-ink-faint" strokeWidth={1.6} />
          <p className="text-[12.5px] font-medium text-ink">No cited chunks yet</p>
          <p className="max-w-[15rem] text-[11px] leading-relaxed text-ink-muted">
            This turn produced no retrievable evidence. Use Search Inspector to inspect raw
            retrieval for the same question.
          </p>
        </div>
      ) : (
        <div className="flex flex-col gap-3">
          <p className="text-[10.5px] text-ink-muted">
            Used top <span className="font-semibold text-ink">{cited.length}</span> cited of{' '}
            <span className="font-semibold text-ink">{sources.length}</span> retrieved passages.
          </p>
          <section className="flex flex-col gap-2" aria-label="Cited sources">
            <p className="flex items-baseline gap-1.5 text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint">
              Cited sources
              <span className="tabular font-mono text-[10px] normal-case tracking-normal text-accent">
                {cited.length}
              </span>
            </p>
            {cited.length > 0 ? (
              renderRows(cited, refusalLike)
            ) : (
              <p className="rounded-md border border-dashed border-hairline px-3 py-4 text-center text-[11px] leading-relaxed text-ink-muted">
                No citation markers in this response. Retrieved chunks are listed below.
              </p>
            )}
          </section>

          {retrievedOnly.length > 0 ? (
            <details
              open={cited.length === 0}
              className="group rounded-md border border-hairline bg-subtle/40 px-2.5 py-2"
            >
              <summary className="flex cursor-pointer list-none items-center gap-1.5 text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint marker:hidden">
                <ChevronDown
                  className="h-3 w-3 transition-transform group-open:rotate-180"
                  strokeWidth={2.4}
                />
                Retrieved passages · not cited
                <span className="tabular font-mono text-[10px] normal-case tracking-normal text-ink-muted">
                  {retrievedOnly.length}
                </span>
              </summary>
              <div className="mt-2 flex flex-col gap-2">{renderRows(retrievedOnly, true)}</div>
            </details>
          ) : null}
        </div>
      )}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Tab 2 — Retrieval Lab                                                      */
/* -------------------------------------------------------------------------- */

interface LabState {
  status: 'idle' | 'loading' | 'done' | 'error';
  results: SearchResult[];
  params: RetrievalParams;
  error: string | null;
  ms: number | null;
  timings: Record<string, number>;
}

const EMPTY_LAB: LabState = {
  status: 'idle',
  results: [],
  params: EMPTY_RETRIEVAL_PARAMS,
  error: null,
  ms: null,
  timings: {},
};

/** Params the backend reports on every Retrieve run, in display order. */
const PARAM_ROWS: ReadonlyArray<{
  key: keyof RetrievalParams;
  label: string;
  note?: string;
}> = [
  { key: 'top_k', label: 'top_k' },
  { key: 'pool', label: 'pool' },
  { key: 'rrf_k', label: 'rrf_k' },
  { key: 'rerank', label: 'rerank' },
  { key: 'review_penalty', label: 'review_penalty' },
  { key: 'expand_adjacent', label: 'expand_adjacent' },
  { key: 'adjacent_window', label: 'adjacent_window' },
  { key: 'min_dense_score', label: 'min_dense_score', note: 'from settings · not applied here' },
];

function formatParamValue(value: number | boolean): string {
  if (typeof value === 'boolean') return value ? 'on' : 'off';
  return Number.isInteger(value) ? String(value) : value.toFixed(3);
}

/** Read-only echo of the parameters the backend actually used for a run. */
function RetrievalParamsPanel({ params }: { params: RetrievalParams }) {
  const rows = PARAM_ROWS.flatMap(({ key, label, note }) => {
    const value = params[key];
    return value === null ? [] : [{ key, label, note, value }];
  });
  if (rows.length === 0) return null;

  return (
    <div
      data-testid="retrieval-params"
      className="rounded-md border border-hairline bg-subtle/40 px-2.5 py-2"
    >
      <p className="text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint">
        Effective params
      </p>
      <dl className="mt-1.5 flex flex-wrap gap-1">
        {rows.map(({ key, label, note, value }) => (
          <div
            key={key}
            className="inline-flex items-baseline gap-1 rounded-[5px] border border-hairline bg-elevated px-1.5 py-[2px]"
          >
            <dt className="font-mono text-[9.5px] text-ink-faint">{label}</dt>
            <dd className="font-mono text-[9.5px] font-semibold text-ink">
              {formatParamValue(value)}
            </dd>
            {note ? <span className="text-[9px] text-ink-faint">({note})</span> : null}
          </div>
        ))}
      </dl>
    </div>
  );
}

function extractTimings(raw: unknown): Record<string, number> {
  if (!isRecord(raw)) return {};
  const source = isRecord(raw.timings_ms) ? raw.timings_ms : isRecord(raw.timings) ? raw.timings : null;
  if (!source) return {};
  const timings: Record<string, number> = {};
  for (const [key, value] of Object.entries(source)) {
    const parsed = asNumber(value, Number.NaN);
    if (Number.isFinite(parsed)) timings[key] = parsed;
  }
  return timings;
}

function RetrievalLabTab({ defaultQuery }: { defaultQuery: string }) {
  const [query, setQuery] = useState(defaultQuery);
  const [overrides, setOverrides] = useState<RetrievalOverrides>(DEFAULT_RETRIEVAL_OVERRIDES);
  const [state, setState] = useState<LabState>(EMPTY_LAB);
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    setQuery((current) => (current.trim().length === 0 ? defaultQuery : current));
  }, [defaultQuery]);

  useEffect(
    () => () => {
      controllerRef.current?.abort();
    },
    [],
  );

  const run = useCallback(async () => {
    const trimmed = query.trim();
    if (!trimmed) return;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;

    const startedAt = performance.now();
    setState({ ...EMPTY_LAB, status: 'loading' });

    try {
      const raw = await apiFetch<unknown>('/v1/retrieve', {
        method: 'POST',
        body: JSON.stringify(buildRetrievePayload(trimmed, overrides)),
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      setState({
        status: 'done',
        results: normalizeSearchResults(raw),
        params: normalizeRetrievalParams(isRecord(raw) ? raw.params : null),
        error: null,
        ms: Math.round(performance.now() - startedAt),
        timings: extractTimings(raw),
      });
    } catch (error) {
      if (controller.signal.aborted) return;
      setState({
        ...EMPTY_LAB,
        status: 'error',
        error:
          error instanceof ApiError
            ? (error.detailMessage ?? error.message)
            : error instanceof Error
              ? error.message
              : 'Retrieval failed',
      });
    }
  }, [query, overrides]);

  const methodCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const result of state.results) {
      counts.set(result.retrieval_method, (counts.get(result.retrieval_method) ?? 0) + 1);
    }
    return [...counts.entries()];
  }, [state.results]);

  return (
    <div className="flex flex-col gap-3">
      <div className="rounded-md border border-hairline bg-subtle/50 p-2.5">
        <label className="text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint" htmlFor="lab-query">
          Search query
        </label>
        <textarea
          id="lab-query"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey) {
              event.preventDefault();
              void run();
            }
          }}
          rows={2}
          placeholder="Query the index without generation…"
          className="mt-1.5 w-full resize-none rounded-[7px] border border-hairline bg-elevated px-2 py-1.5 text-[12px] leading-relaxed text-ink outline-none placeholder:text-ink-faint focus:border-accent/40"
        />

        <div className="mt-2 flex items-center gap-2">
          <span className="shrink-0 text-[10px] font-medium uppercase tracking-[0.12em] text-ink-faint">
            top_k
          </span>
          <input
            type="range"
            min={RETRIEVAL_LIMITS.top_k.min}
            max={RETRIEVAL_LIMITS.top_k.max}
            step={1}
            value={overrides.top_k}
            aria-label="Chunks to retrieve"
            onChange={(event) =>
              setOverrides((current) => ({ ...current, top_k: Number(event.target.value) }))
            }
            className="h-1 min-w-0 flex-1 cursor-pointer appearance-none rounded-full bg-hairline [accent-color:var(--accent)]"
          />
          <span className="tabular w-5 shrink-0 text-right text-[11px] font-semibold text-ink">
            {overrides.top_k}
          </span>
          <button
            type="button"
            onClick={() => void run()}
            disabled={state.status === 'loading' || query.trim().length === 0}
            aria-label="Run search"
            className="inline-flex h-8 shrink-0 items-center gap-1 rounded-[7px] bg-accent px-2.5 text-[11px] font-semibold text-accent-contrast transition-colors hover:bg-accent-hover disabled:cursor-not-allowed disabled:opacity-45"
          >
            {state.status === 'loading' ? (
              <Loader2 className="h-3 w-3 animate-spin" strokeWidth={2.4} />
            ) : (
              <Search className="h-3 w-3" strokeWidth={2.4} />
            )}
            Search
          </button>
        </div>

        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-hairline pt-2">
          <label className="inline-flex cursor-pointer items-center gap-1.5 text-[10.5px] font-medium text-ink-muted">
            <input
              type="checkbox"
              checked={overrides.expand}
              onChange={(event) =>
                setOverrides((current) => ({ ...current, expand: event.target.checked }))
              }
              className="h-3 w-3 cursor-pointer accent-[var(--accent)]"
            />
            expand
          </label>

          <span className="text-[10px] font-medium uppercase tracking-[0.12em] text-ink-faint">
            adjacent_window
          </span>
          <input
            type="range"
            min={RETRIEVAL_LIMITS.adjacent_window.min}
            max={RETRIEVAL_LIMITS.adjacent_window.max}
            step={1}
            value={overrides.adjacent_window}
            disabled={!overrides.expand}
            aria-label="Adjacent chunk window"
            onChange={(event) =>
              setOverrides((current) => ({
                ...current,
                adjacent_window: Number(event.target.value),
              }))
            }
            className="h-1 w-20 cursor-pointer appearance-none rounded-full bg-hairline [accent-color:var(--accent)] disabled:cursor-not-allowed disabled:opacity-40"
          />
          <span className="tabular text-[11px] font-semibold text-ink">
            {overrides.expand ? overrides.adjacent_window : 'off'}
          </span>

          <label className="ml-auto inline-flex items-center gap-1.5 text-[10.5px] font-medium text-ink-muted">
            rerank
            <select
              value={overrides.rerank === null ? 'default' : overrides.rerank ? 'on' : 'off'}
              onChange={(event) =>
                setOverrides((current) => ({
                  ...current,
                  rerank:
                    event.target.value === 'default' ? null : event.target.value === 'on',
                }))
              }
              aria-label="Rerank override"
              className="rounded-[5px] border border-hairline bg-elevated px-1 py-[2px] font-mono text-[10px] text-ink outline-none focus:border-accent/40"
            >
              <option value="default">default (off)</option>
              <option value="on">on</option>
              <option value="off">off</option>
            </select>
          </label>
        </div>
      </div>

      {state.status === 'idle' ? (
        <div className="flex flex-col items-center gap-2 rounded-md border border-dashed border-hairline px-4 py-8 text-center">
          <FlaskConical className="h-5 w-5 text-ink-faint" strokeWidth={1.6} />
          <p className="max-w-[18rem] text-[11px] leading-relaxed text-ink-muted">
            Run a raw search to inspect dense, lexical, and{' '}
            {state.params.rerank === true ? 'reranked' : 'fused'} passage scores without calling an
            LLM.
          </p>
        </div>
      ) : null}

      {state.status === 'error' && state.error ? (
        <p className="rounded-md border border-fail/30 bg-fail-soft px-3 py-2 text-[11.5px] text-fail-ink">
          {state.error}
        </p>
      ) : null}

      {state.status === 'done' ? (
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <StatusBadge
              tone={state.results.length > 0 ? 'ok' : 'warn'}
              size="sm"
              label={`${state.results.length} passages`}
            />
            {state.ms !== null ? (
              <span className="tabular text-[10px] text-ink-muted">{formatMs(state.ms)} round trip</span>
            ) : null}
            {methodCounts.map(([method, count]) => (
              <span
                key={method}
                className="rounded-pill border border-hairline bg-subtle px-1.5 py-[1px] font-mono text-[9.5px] uppercase text-ink-muted"
              >
                {method} {count}
              </span>
            ))}
            {Object.entries(state.timings).map(([key, value]) => (
              <span key={key} className="rounded-pill bg-subtle px-1.5 py-[1px] font-mono text-[9.5px] text-ink-muted">
                {key} {formatMs(value)}
              </span>
            ))}
          </div>
          <RetrievalParamsPanel params={state.params} />
        </div>
      ) : null}

      {state.status === 'loading' ? (
        <div className="flex flex-col gap-2">
          {[0, 1, 2].map((index) => (
            <div
              key={index}
              className="h-20 animate-pulse rounded-md border border-hairline bg-subtle/60"
            />
          ))}
        </div>
      ) : null}

      {state.status === 'done' && state.results.length === 0 ? (
        <p className="rounded-md border border-dashed border-hairline px-3 py-6 text-center text-[11.5px] text-ink-muted">
          No passages matched. Try a broader query or raise top_k.
        </p>
      ) : null}

      {state.results.length > 0 ? (
        <div className="flex flex-col gap-2">
          {state.results.map((result, index) => (
            <ChunkCard
              key={`${result.chunk_id}-${index}`}
              result={result}
              index={index}
              query={query}
              rrfK={state.params.rrf_k}
            />
          ))}
        </div>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Tab 3 — Guardrail Check                                                    */
/* -------------------------------------------------------------------------- */

interface GuardrailState {
  status: 'idle' | 'loading' | 'done' | 'error';
  result: GuardrailResult | null;
  error: string | null;
}

function GuardrailTab({ sampleText }: { sampleText: string }) {
  const [text, setText] = useState(sampleText);
  const [state, setState] = useState<GuardrailState>({ status: 'idle', result: null, error: null });
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(
    () => () => {
      controllerRef.current?.abort();
    },
    [],
  );

  const run = useCallback(async () => {
    const trimmed = text.trim();
    if (!trimmed) return;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;

    setState({ status: 'loading', result: null, error: null });
    try {
      const raw = await apiFetch<unknown>('/v1/guardrails/check', {
        method: 'POST',
        body: JSON.stringify({ text: trimmed }),
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      const result = normalizeGuardrailResult(raw);
      if (!result) throw new Error('Guardrail response was not a guardrail result');
      setState({ status: 'done', result, error: null });
    } catch (error) {
      if (controller.signal.aborted) return;
      setState({
        status: 'error',
        result: null,
        error:
          error instanceof ApiError
            ? (error.detailMessage ?? error.message)
            : error instanceof Error
              ? error.message
              : 'Guardrail check failed',
      });
    }
  }, [text]);

  return (
    <div className="flex flex-col gap-3">
      <div className="rounded-md border border-hairline bg-subtle/50 p-2.5">
        <div className="flex items-center justify-between gap-2">
          <label
            className="text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint"
            htmlFor="guardrail-text"
          >
            Policy evaluation
          </label>
          <span className="tabular text-[10px] text-ink-faint">{text.length} chars</span>
        </div>

        <textarea
          id="guardrail-text"
          value={text}
          onChange={(event) => setText(event.target.value)}
          rows={4}
          placeholder="Paste prompt or model output to test against the guardrail policy…"
          className="mt-1.5 w-full resize-none rounded-[7px] border border-hairline bg-elevated p-2 text-[12px] leading-relaxed text-ink outline-none placeholder:text-ink-faint focus:border-accent/40"
        />

        <div className="mt-2 flex items-center justify-between gap-2">
          {sampleText ? (
            <button
              type="button"
              onClick={() => setText(sampleText)}
              className="inline-flex items-center gap-1 text-[10.5px] font-medium text-ink-muted transition-colors hover:text-accent"
            >
              <Sparkles className="h-3 w-3" strokeWidth={2.2} />
              Use last answer
            </button>
          ) : (
            <span />
          )}
          <button
            type="button"
            onClick={() => void run()}
            disabled={state.status === 'loading' || text.trim().length === 0}
            className="inline-flex h-8 items-center gap-1 rounded-[7px] bg-accent px-2.5 text-[11px] font-semibold text-accent-contrast transition-colors hover:bg-accent-hover disabled:cursor-not-allowed disabled:opacity-45"
          >
            {state.status === 'loading' ? (
              <Loader2 className="h-3 w-3 animate-spin" strokeWidth={2.4} />
            ) : (
              <ShieldCheck className="h-3 w-3" strokeWidth={2.4} />
            )}
            Evaluate
          </button>
        </div>
      </div>

      {state.error ? (
        <p className="rounded-md border border-fail/30 bg-fail-soft px-3 py-2 text-[11.5px] text-fail-ink">
          {state.error}
        </p>
      ) : null}

      {state.result ? (
        <div className="flex flex-col gap-2.5 rounded-md border border-hairline bg-elevated px-3 py-2.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <StatusBadge
              tone={state.result.allowed ? 'ok' : 'fail'}
              size="sm"
              pulse={false}
              label={state.result.allowed ? 'allowed' : 'blocked'}
            />
            <span className="rounded-pill border border-hairline bg-subtle px-1.5 py-[1px] font-mono text-[9.5px] uppercase tracking-wide text-ink-muted">
              {state.result.action_taken}
            </span>
            {state.result.policy_violations.length > 0 ? (
              <span className="ml-auto text-[10px] font-semibold text-fail-ink">
                {state.result.policy_violations.length} violations
              </span>
            ) : null}
          </div>

          {state.result.rails_checked?.length || state.result.mode ? (
            <p className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[10px] text-ink-faint">
              {state.result.rails_checked?.length ? (
                <span>
                  rails checked:{' '}
                  <span className="font-mono text-ink-muted">
                    {state.result.rails_checked.join(', ')}
                  </span>
                </span>
              ) : null}
              {state.result.mode ? (
                <span>
                  mode ·{' '}
                  <span className="font-mono uppercase text-ink-muted">{state.result.mode}</span>
                </span>
              ) : null}
            </p>
          ) : null}

          {state.result.policy_violations.length > 0 ? (
            <ul className="flex flex-col gap-1">
              {state.result.policy_violations.map((violation, index) => (
                <li
                  key={`${violation}-${index}`}
                  className="flex items-start gap-1.5 rounded-[6px] border border-fail/25 bg-fail-soft px-2 py-1 text-[11px] text-fail-ink"
                >
                  <Ban className="mt-[2px] h-3 w-3 shrink-0" strokeWidth={2.2} />
                  <span className="min-w-0 break-words">{violation}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-[11px] text-ink-muted">No policy violations detected.</p>
          )}

          <div>
            <p className="text-[10px] font-semibold uppercase tracking-[0.12em] text-ink-faint">
              Sanitized text
            </p>
            <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded-[7px] border border-hairline bg-subtle/60 p-2 font-mono text-[10.5px] leading-relaxed text-ink-muted">
              {state.result.sanitized_text || '∅'}
            </pre>
          </div>
        </div>
      ) : null}

      {state.status === 'idle' ? (
        <p className="rounded-md border border-dashed border-hairline px-3 py-5 text-center text-[11px] leading-relaxed text-ink-muted">
          Runs the same input/output safety check the query pipeline applies — nothing is sent to an LLM.
        </p>
      ) : null}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Drawer                                                                     */
/* -------------------------------------------------------------------------- */

const TABS: ReadonlyArray<{ id: EvidenceTab; label: string; short: string; icon: LucideIcon }> = [
  { id: 'cited', label: 'Sources / Answer Breakdown', short: 'Sources', icon: Files },
  { id: 'lab', label: 'Search Inspector', short: 'Search', icon: FlaskConical },
  { id: 'guardrails', label: 'Safety Check', short: 'Safety', icon: ShieldCheck },
] as const;

export interface EvidenceLensProps {
  open: boolean;
  onClose: () => void;
  tab: EvidenceTab;
  onTabChange: (tab: EvidenceTab) => void;
  sources: SearchResult[];
  verification: VerificationSummary | null;
  /** The question this evidence answers — used for term highlighting and lab prefill. */
  query: string;
  highlightedChunkId?: string | null;
  flaggedChunkIds?: string[];
  /** The answer text: drives cited-vs-retrieved split and the guardrail prefill. */
  answerText?: string;
  /** Prefills the guardrail tab (usually the last answer). */
  sampleText?: string;
}

export function EvidenceLens({
  open,
  onClose,
  tab,
  onTabChange,
  sources,
  verification,
  query,
  highlightedChunkId = null,
  flaggedChunkIds = [],
  answerText = '',
  sampleText = '',
}: EvidenceLensProps) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLElement>(null);

  /**
   * Portals cannot be server rendered, so mount ours only after hydration.
   * Stays true after the first open so the exit spring can still play.
   */
  const [clientReady] = useState(() => typeof document !== 'undefined');
  const [everOpened, setEverOpened] = useState(open);


  useEffect(() => {
    if (open) setEverOpened(true);
  }, [open]);

  useBodyScrollLock(open);
  useModalA11y({ open, onClose, containerRef: dialogRef, initialFocusRef: closeRef });
  useCloseOnNavigate(open, onClose);

  const activeTab = TABS.find((entry) => entry.id === tab) ?? TABS[0];
  const tabRefs = useRef<Partial<Record<EvidenceTab, HTMLButtonElement | null>>>({});
  const onTabKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const order = TABS.map((entry) => entry.id);
    const index = order.indexOf(tab);
    let nextIndex: number | null = null;
    if (event.key === 'ArrowRight') nextIndex = (index + 1) % order.length;
    else if (event.key === 'ArrowLeft') nextIndex = (index - 1 + order.length) % order.length;
    else if (event.key === 'Home') nextIndex = 0;
    else if (event.key === 'End') nextIndex = order.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    const next = order[nextIndex];
    onTabChange(next);
    tabRefs.current[next]?.focus();
  };

  if (!clientReady || !everOpened) return null;

  return createPortal(
    <AnimatePresence>
      {open ? (
        <motion.div
          key="evidence-lens"
          variants={SCRIM_FADE}
          initial="initial"
          animate="animate"
          exit="exit"
          className="fixed inset-0 z-50"
        >
          <div
            aria-hidden="true"
            onClick={onClose}
            className="absolute inset-0 bg-ink/25 backdrop-blur-[2px] dark:bg-black/60"
          />

          <motion.aside
            ref={dialogRef}
            tabIndex={-1}
            role="dialog"
            aria-modal="true"
            aria-label="Sources and answer breakdown"
            variants={DRAWER_SLIDE}
            initial="initial"
            animate="animate"
            exit="exit"
            transition={SPRING_GENTLE}
            className="drawer-panel absolute inset-y-0 right-0 flex w-[min(560px,100vw)] flex-col border-l border-hairline bg-elevated/95 shadow-palette backdrop-blur-2xl sm:w-[min(560px,92vw)]"
          >
            {/* header */}
            <header className="flex items-start justify-between gap-3 border-b border-hairline px-4 py-3">
              <div className="min-w-0">
                <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-ink-faint">
                  Sources
                </p>
                <h2 className="truncate text-[15px] font-semibold tracking-[-0.02em] text-ink">
                  {activeTab.label}
                </h2>
                {tab === 'cited' ? (
                  <p className="mt-0.5 truncate text-[11px] text-ink-muted">
                    {plural(sources.length, 'passage')} · {verification && verification.status !== 'unchecked' ? verificationLabel(verification) : 'not verified'}
                  </p>
                ) : null}
              </div>
              <button
                ref={closeRef}
                type="button"
                onClick={onClose}
                aria-label="Close sources panel"
                className="grid h-7 w-7 shrink-0 place-items-center rounded-pill border border-hairline bg-elevated text-ink-muted transition-colors hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
              >
                <X className="h-3.5 w-3.5" strokeWidth={2.2} />
              </button>
            </header>

            {/* tabs */}
            <div className="border-b border-hairline px-3 py-2">
              <div
                role="tablist"
                aria-label="Sources and inspection sections"
                onKeyDown={onTabKeyDown}
                className="flex gap-0.5 rounded-pill bg-subtle p-1"
              >
                {TABS.map((entry) => {
                  const isActive = entry.id === tab;
                  const Icon = entry.icon;
                  return (
                    <button
                      key={entry.id}
                      ref={(node) => {
                        tabRefs.current[entry.id] = node;
                      }}
                      type="button"
                      role="tab"
                      id={`evidence-tab-${entry.id}`}
                      aria-selected={isActive}
                      aria-controls={`evidence-panel-${entry.id}`}
                      tabIndex={isActive ? 0 : -1}
                      onClick={() => onTabChange(entry.id)}
                      className={cx(
                        'relative flex h-7 flex-1 items-center justify-center gap-1.5 rounded-pill px-2 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40',
                        isActive ? 'text-accent' : 'text-ink-muted hover:text-ink',
                      )}
                    >
                      {isActive ? (
                        <motion.span
                          layoutId="lens-tab-active"
                          transition={SPRING_SNAPPY}
                          className="absolute inset-0 rounded-pill border border-accent/20 bg-elevated shadow-hairline"
                        />
                      ) : null}
                      <Icon className="relative h-3.5 w-3.5 shrink-0" strokeWidth={2} />
                      <span className="relative hidden sm:inline">{entry.label}</span>
                      <span className="relative sm:hidden">{entry.short}</span>
                    </button>
                  );
                })}
              </div>
            </div>

            {/* body */}
            <div
              role="tabpanel"
              id={`evidence-panel-${tab}`}
              aria-labelledby={`evidence-tab-${tab}`}
              className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3 pb-10 pt-3"
            >
              {tab === 'cited' ? (
                <CitedEvidenceTab
                  sources={sources}
                  verification={verification}
                  answer={answerText}
                  query={query}
                  highlightedChunkId={highlightedChunkId}
                  flaggedChunkIds={flaggedChunkIds}
                />
              ) : tab === 'lab' ? (
                <RetrievalLabTab defaultQuery={query} />
              ) : (
                <GuardrailTab sampleText={sampleText} />
              )}
            </div>

            {/* footer */}
            <footer className="flex items-center justify-between gap-2 border-t border-hairline bg-subtle/60 px-4 py-2">
              <span className="flex items-center gap-1.5 text-[10px] text-ink-faint">
                <FileText className="h-3 w-3" strokeWidth={2} />
                Every claim should trace to a chunk.
              </span>
              <button
                type="button"
                onClick={onClose}
                aria-label="Close evidence lens (Esc)"
                className="inline-flex items-center gap-1 rounded-[7px] border border-hairline bg-elevated px-2 py-1 text-[10.5px] font-medium text-ink-muted transition-colors hover:bg-subtle hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
              >
                Close <span className="font-mono text-[9.5px] text-ink-faint">(esc)</span>
              </button>
            </footer>
          </motion.aside>
        </motion.div>
      ) : null}
    </AnimatePresence>,
    document.body,
  );
}

export default EvidenceLens;
