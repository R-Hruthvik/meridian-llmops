/**
 * Meridian — Ask workspace.
 *
 * One surface, two states:
 *
 *   Launchpad  A calm hero canvas — editorial headline, three sample prompts,
 *              and the composer sitting in the middle of the page.
 *   Thread     The composer morphs (`layoutId="ask-composer"`) into a floating
 *              bottom capsule; answers arrive with a live pipeline ribbon,
 *              grounded Markdown and inline citation chips.
 *
 * Clicking a citation chip opens the Evidence Lens and highlights that chunk.
 */
import { AnimatePresence, motion } from 'framer-motion';
import DOMPurify from 'dompurify';
import {
  ArrowUp,
  Files,
  FlaskConical,
  Loader2,
  Plus,
  ShieldCheck,
  SlidersHorizontal,
  Square,
  Wrench,
} from 'lucide-react';
import { marked } from 'marked';
import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FocusEvent as ReactFocusEvent,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';

import { StatusBadge } from '../../components/shell/StatusBadge';
import { apiFetch, parseLlmSummary, type LlmSummary } from '../../core/api';
import SpotlightCard from '../../components/ui/SpotlightCard';
import { useAuth } from '../../core/auth';
import {
  prefersReducedMotion,
  SPRING_GENTLE,
  SPRING_SNAPPY,
  STAGGER_CONTAINER,
  STAGGER_ITEM,
} from '../../core/motion';
import type { QueryResponse, SearchResult, VerificationSummary } from '../../core/types';
import EvidenceLens, {
  citationIndices,
  verificationLabel,
  verificationTone,
} from './EvidenceLens';
import PipelinePulse from './PipelinePulse';
import {
  answerStatusRefusal,
  DEFAULT_ASK_CONTROLS,
  documentTitlesFromPayload,
  formatMs,
  GENERIC_SAMPLE_PROMPTS,
  pluralize,
  samplePromptsForTitles,
  type AskControls,
  type AskMessage,
  type EvidenceLensState,
  type EvidenceTab,
  type PipelineStage,
  type SamplePrompt,
} from './types';
import { useAskStream } from './useAskStream';

function cx(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(' ');
}

/* -------------------------------------------------------------------------- */
/* Markdown → safe HTML with interactive citation chips                       */
/* -------------------------------------------------------------------------- */

const SANITIZE_CONFIG = {
  ALLOWED_TAGS: [
    'p',
    'br',
    'strong',
    'em',
    'b',
    'i',
    'del',
    's',
    'code',
    'pre',
    'ul',
    'ol',
    'li',
    'blockquote',
    'h1',
    'h2',
    'h3',
    'h4',
    'hr',
    'a',
    'table',
    'thead',
    'tbody',
    'tr',
    'th',
    'td',
    'sup',
    'sub',
  ],
  ALLOWED_ATTR: ['href', 'title', 'target', 'rel', 'colspan', 'rowspan'],
  // No user-supplied buttons: the only buttons in an answer are ours.
  FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'button', 'img', 'svg'],
  FORBID_ATTR: ['style', 'onerror', 'onload', 'srcdoc'],
  ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto|tel):|[^a-z]|[a-z+.-]+(?:[^a-z+.\-:]|$))/i,
};

const CITATION_CHIP_CLASS =
  'relative mx-[1px] inline-flex h-[1.05rem] min-w-[1.05rem] -translate-y-[1px] items-center justify-center rounded-full border border-accent/30 bg-accent-soft px-[3px] text-[9.5px] font-semibold leading-none text-accent transition-colors hover:border-accent hover:bg-accent hover:text-accent-contrast focus:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 after:absolute after:-top-1 after:-bottom-1 after:left-0 after:right-0 after:content-[""]';

/** Id of the portalled preview, referenced by `aria-describedby` on the focused chip. */
const CITATION_PREVIEW_ID = 'ask-citation-preview';

const CITATION_PATTERN = /\[(\d+(?:\s*[,–—-]\s*\d+)*)\]/;

function createCitationChip(doc: Document, citation: number): HTMLButtonElement {
  const chip = doc.createElement('button');
  chip.type = 'button';
  chip.dataset.citation = String(citation);
  chip.className = CITATION_CHIP_CLASS;
  chip.setAttribute('aria-label', `Open evidence ${citation}`);
  chip.setAttribute('title', `Citation ${citation}`);
  chip.textContent = String(citation);
  return chip;
}

function replaceCitationsInText(doc: Document, node: Text): void {
  const value = node.nodeValue ?? '';
  const pattern = new RegExp(CITATION_PATTERN.source, 'g');
  const fragment = doc.createDocumentFragment();
  let cursor = 0;
  let match = pattern.exec(value);

  while (match) {
    if (match.index > cursor) {
      fragment.appendChild(doc.createTextNode(value.slice(cursor, match.index)));
    }
    const numbers = (match[1] ?? '')
      .split(/\s*[,–—-]\s*/)
      .map((part) => Number(part))
      .filter((part) => Number.isFinite(part) && part > 0);

    numbers.forEach((citation, index) => {
      if (index > 0) fragment.appendChild(doc.createTextNode(' '));
      fragment.appendChild(createCitationChip(doc, citation));
    });

    cursor = pattern.lastIndex;
    match = pattern.exec(value);
  }

  if (cursor < value.length) fragment.appendChild(doc.createTextNode(value.slice(cursor)));
  node.replaceWith(fragment);
}

/** Walk the sanitized DOM once and swap `[n]` markers for real buttons. */
function injectCitationChips(html: string): string {
  const doc = new DOMParser().parseFromString(`<body>${html}</body>`, 'text/html');
  const body = doc.body;
  if (!body) return html;

  body.querySelectorAll('a').forEach((anchor) => {
    anchor.setAttribute('target', '_blank');
    anchor.setAttribute('rel', 'noopener noreferrer');
  });

  const walker = doc.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  const targets: Text[] = [];
  for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) {
    const text = node as Text;
    if (!CITATION_PATTERN.test(text.nodeValue ?? '')) continue;
    const parent = text.parentElement;
    if (parent && parent.closest('pre, code, a')) continue;
    targets.push(text);
  }

  for (const target of targets) replaceCitationsInText(doc, target);

  // Wide answer tables must scroll inside the card, not push the page sideways.
  body.querySelectorAll('table').forEach((table) => {
    const wrapper = doc.createElement('div');
    wrapper.className = 'overflow-x-auto';
    table.parentNode?.insertBefore(wrapper, table);
    wrapper.appendChild(table);
  });

  return body.innerHTML;
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

const markdownCache = new Map<string, string>();

/**
 * Markdown → sanitized HTML with `[n]` markers replaced by citation buttons.
 * Exported so the pipeline (including its XSS filtering) is unit-testable.
 */
export function renderAnswerMarkdown(markdown: string): string {
  if (!markdown.trim()) return '';
  const cached = markdownCache.get(markdown);
  if (cached !== undefined) return cached;

  let html: string;
  if (typeof window === 'undefined') {
    html = escapeHtml(markdown).replace(/\n/g, '<br/>');
  } else {
    const parsed = marked.parse(markdown, { async: false, gfm: true, breaks: true });
    const clean = DOMPurify.sanitize(String(parsed), SANITIZE_CONFIG);
    html = injectCitationChips(clean);
  }

  if (markdownCache.size > 80) markdownCache.clear();
  markdownCache.set(markdown, html);
  return html;
}

const PROSE_CLASSES = cx(
  'text-[15px] leading-[1.8] text-ink',
  '[&_p]:mb-3 [&_p:last-child]:mb-0',
  '[&_strong]:font-semibold [&_em]:italic [&_del]:opacity-70',
  '[&_a]:text-accent [&_a]:underline [&_a]:decoration-accent/40 [&_a]:underline-offset-2 [&_a:hover]:decoration-accent',
  '[&_ul]:mb-3 [&_ul]:list-disc [&_ul]:pl-5 [&_ol]:mb-3 [&_ol]:list-decimal [&_ol]:pl-5 [&_li]:mb-1 [&_li]:pl-0.5',
  '[&_h1]:mb-2 [&_h1]:mt-4 [&_h1]:text-[19px] [&_h1]:font-semibold [&_h1]:tracking-[-0.02em]',
  '[&_h2]:mb-2 [&_h2]:mt-4 [&_h2]:text-[16px] [&_h2]:font-semibold [&_h2]:tracking-[-0.01em]',
  '[&_h3]:mb-1.5 [&_h3]:mt-3 [&_h3]:text-[14px] [&_h3]:font-semibold',
  '[&_code]:rounded-[5px] [&_code]:bg-subtle [&_code]:px-1 [&_code]:py-0.5 [&_code]:font-mono [&_code]:text-[12.5px] [&_code]:break-all [&_pre_code]:break-normal',
  '[&_pre]:mb-3 [&_pre]:overflow-x-auto [&_pre]:rounded-md [&_pre]:border [&_pre]:border-hairline [&_pre]:bg-subtle [&_pre]:p-3 [&_pre_code]:bg-transparent [&_pre_code]:p-0',
  '[&_blockquote]:mb-3 [&_blockquote]:border-l-2 [&_blockquote]:border-accent/30 [&_blockquote]:pl-3 [&_blockquote]:text-ink-muted',
  '[&_hr]:my-4 [&_hr]:border-hairline',
  '[&_table]:mb-3 [&_table]:w-full [&_table]:border-collapse [&_table]:text-[13px]',
  '[&_th]:border [&_th]:border-hairline [&_th]:bg-subtle [&_th]:px-2 [&_th]:py-1 [&_th]:text-left [&_th]:font-semibold',
  '[&_td]:border [&_td]:border-hairline [&_td]:px-2 [&_td]:py-1',
);

/** Floating hover preview for a citation chip — rendered via portal at body level. */
function CitationPreview({ x, y, source, citation }: { x: number; y: number; source: SearchResult; citation: number }) {
  const below = y < 160;
  const clampedX = Math.min(Math.max(x, 170), (window.innerWidth || 320) - 170);
  const snippet = (source.text || '').replace(/\s+/g, ' ').trim();
  return createPortal(
    <div
      id={CITATION_PREVIEW_ID}
      role="tooltip"
      className="pointer-events-none fixed z-50 w-[320px] rounded-md border border-hairline bg-[var(--bg-elevated)] p-3 shadow-card"
      style={{
        left: clampedX,
        top: y,
        transform: below
          ? 'translate(-50%, calc(100% + 10px))'
          : 'translate(-50%, calc(-100% - 10px))',
      }}
    >
      <p className="flex items-center gap-1.5 text-[9.5px] font-semibold uppercase tracking-[0.12em] text-ink-faint">
        <span className="inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-accent-soft px-1 text-[9px] font-bold text-accent">{citation}</span>
        Source proof
      </p>
      <p className="mt-1.5 truncate text-[11px] font-semibold text-ink" title={source.title || source.filename || 'Source'}>
        {source.title || source.filename || 'Source'}
      </p>
      {source.filename ? (
        <p className="truncate font-mono text-[9.5px] text-ink-faint">{source.filename}</p>
      ) : null}
      <p className="mt-2 line-clamp-4 text-[11px] leading-relaxed text-ink-muted">{snippet}</p>
      <p className="mt-2 text-[9.5px] text-ink-faint">Click citation to open full source.</p>
    </div>,
    document.body,
  );
}

const MarkdownAnswer = memo(function MarkdownAnswer({
  content,
  sources,
  onCitation,
}: {
  content: string;
  sources: SearchResult[];
  onCitation: (citation: number) => void;
}) {
  const html = useMemo(() => renderAnswerMarkdown(content), [content]);
  const [preview, setPreview] = useState<{ citation: number; x: number; y: number } | null>(null);
  const containerRef = useRef<HTMLDivElement>(null);

  const dismiss = useCallback(() => setPreview(null), []);

  /* Pointer leave must not kill a preview a keyboard user is still reading. */
  const hidePreview = useCallback(() => {
    const active = document.activeElement as HTMLElement | null;
    if (active?.closest?.('[data-citation]')) return;
    setPreview(null);
  }, []);

  /* Dismiss on scroll anywhere in the document. */
  useEffect(() => {
    if (!preview) return undefined;
    window.addEventListener('scroll', dismiss, true);
    return () => window.removeEventListener('scroll', dismiss, true);
  }, [preview, dismiss]);

  /* Point the chip at the preview so screen readers announce the same text. */
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    container.querySelectorAll('[data-citation]').forEach((chip) => {
      const active = preview && chip.getAttribute('data-citation') === String(preview.citation);
      if (active) chip.setAttribute('aria-describedby', CITATION_PREVIEW_ID);
      else chip.removeAttribute('aria-describedby');
    });
  }, [preview, html]);

  /* Event delegation: one preview serves every chip in the answer, by pointer or focus. */
  const showPreviewForChip = (chip: HTMLElement | null) => {
    if (!chip) {
      setPreview(null);
      return;
    }
    const citation = Number(chip.dataset.citation);
    const source = Number.isFinite(citation) ? sources[citation - 1] : undefined;
    if (!source) {
      setPreview(null);
      return;
    }
    const rect = chip.getBoundingClientRect();
    setPreview({ citation, x: rect.left + rect.width / 2, y: rect.top });
  };

  const handlePointerOver = (event: ReactPointerEvent<HTMLDivElement>) => {
    showPreviewForChip(
      (event.target instanceof Element ? event.target : null)?.closest<HTMLElement>('[data-citation]') ?? null,
    );
  };

  const handleFocus = (event: ReactFocusEvent<HTMLDivElement>) => {
    showPreviewForChip(
      (event.target instanceof Element ? event.target : null)?.closest<HTMLElement>('[data-citation]') ?? null,
    );
  };

  const handleBlur = (event: ReactFocusEvent<HTMLDivElement>) => {
    const next = event.relatedTarget as HTMLElement | null;
    if (next?.closest?.('[data-citation]')) return;
    setPreview(null);
  };

  const handleClick = (event: ReactMouseEvent<HTMLDivElement>) => {
    setPreview(null);
    const target = event.target as HTMLElement | null;
    const chip = target?.closest<HTMLElement>('[data-citation]');
    if (!chip) return;
    event.preventDefault();
    const citation = Number(chip.dataset.citation);
    if (Number.isFinite(citation)) onCitation(citation);
  };

  return (
    <>
      <div
        ref={containerRef}
        className={PROSE_CLASSES}
        onClick={handleClick}
        onPointerOver={handlePointerOver}
        onPointerLeave={hidePreview}
        onFocus={handleFocus}
        onBlur={handleBlur}
        dangerouslySetInnerHTML={{ __html: html }}
      />
      {preview && sources[preview.citation - 1] ? (
        <CitationPreview x={preview.x} y={preview.y} citation={preview.citation} source={sources[preview.citation - 1]} />
      ) : null}
    </>
  );
});

/* -------------------------------------------------------------------------- */
/* Query controls popover                                                     */
/* -------------------------------------------------------------------------- */

const DEPTH_PRESETS = [
  { id: 'fast', label: 'Fast (5)', topK: 5, passes: 2, hint: 'Reads top 5 matching passages across up to 2 search passes.' },
  { id: 'balanced', label: 'Balanced (8)', topK: 8, passes: 3, hint: 'Reads top 8 matching passages across up to 3 search passes.' },
  { id: 'thorough', label: 'Thorough (12)', topK: 12, passes: 4, hint: 'Reads top 12 matching passages across up to 4 search passes.' },
] as const;

function depthPresetForTopK(topK: number): (typeof DEPTH_PRESETS)[number] {
  return DEPTH_PRESETS.find((preset) => preset.topK === topK) ?? DEPTH_PRESETS[1];
}

function QueryControls({
  value,
  onChange,
  disabled = false,
}: {
  value: AskControls;
  onChange: (next: AskControls) => void;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const activePreset = depthPresetForTopK(value.top_k);

  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: PointerEvent) => {
      if (!containerRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  return (
    <div ref={containerRef} className="relative">
      <button
        type="button"
        onClick={() => setOpen((current) => !current)}
        aria-expanded={open}
        aria-haspopup="true"
        disabled={disabled}
        title={activePreset.hint}
        className={cx(
          'inline-flex h-7 items-center gap-1.5 rounded-pill border px-2 text-[10.5px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40',
          open
            ? 'border-accent/30 bg-accent-soft text-accent'
            : 'border-hairline bg-subtle text-ink-muted hover:text-ink',
          disabled && 'cursor-not-allowed opacity-50',
        )}
      >
        <SlidersHorizontal className="h-3 w-3 shrink-0" strokeWidth={2.2} />
        <span>Depth · {activePreset.label}</span>
      </button>

      <AnimatePresence>
        {open ? (
          <motion.div
            initial={{ opacity: 0, y: 6, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 4, scale: 0.98 }}
            transition={SPRING_SNAPPY}
            role="dialog"
            aria-label="Search depth"
            className="absolute bottom-full left-0 z-40 mb-2 w-[292px] rounded-lg border border-hairline bg-[var(--bg-elevated)] p-3 shadow-card"
          >
            <p className="mb-1 text-[9.5px] font-semibold uppercase tracking-[0.16em] text-ink-faint">
              Search depth
            </p>
            <p className="mb-2.5 text-[10.5px] leading-snug text-ink-muted">
              Reads top N matching passages across up to M search passes.
            </p>

            <div className="flex flex-col gap-1.5">
              {DEPTH_PRESETS.map((preset) => {
                const active = preset.topK === activePreset.topK;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    aria-pressed={active}
                    onClick={() => onChange({ ...value, top_k: preset.topK, max_cycles: preset.passes, enforce_guardrails: true })}
                    className={cx(
                      'flex items-center justify-between rounded-md border px-2.5 py-2 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40',
                      active
                        ? 'border-accent/30 bg-accent-soft text-accent'
                        : 'border-hairline bg-canvas text-ink hover:border-accent/20 hover:bg-subtle',
                    )}
                  >
                    <span className="text-[11px] font-medium">{preset.label.replace(/ \(\d+\)/, '')}</span>
                    <span className={cx('text-[10px]', active ? 'text-accent/80' : 'text-ink-faint')}>
                      Top {preset.topK} · up to {preset.passes} passes
                    </span>
                  </button>
                );
              })}
            </div>
          </motion.div>
        ) : null}
      </AnimatePresence>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Composer                                                                   */
/* -------------------------------------------------------------------------- */

interface ComposerProps {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onAbort: () => void;
  streaming: boolean;
  controls: AskControls;
  onControlsChange: (next: AskControls) => void;
  compact?: boolean;
  llmSummary?: LlmSummary | null;
}

function Composer({
  value,
  onChange,
  onSubmit,
  onAbort,
  streaming,
  controls,
  onControlsChange,
  compact = false,
  llmSummary = null,
}: ComposerProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const canSubmit = value.trim().length > 0 && !streaming;

  useEffect(() => {
    const node = textareaRef.current;
    if (!node) return;
    node.style.height = 'auto';
    node.style.height = `${Math.min(node.scrollHeight, compact ? 116 : 188)}px`;
  }, [value, compact]);

  return (
    <motion.form
      layoutId="ask-composer"
      layout
      transition={SPRING_GENTLE}
      onSubmit={(event) => {
        event.preventDefault();
        if (canSubmit) onSubmit();
      }}
      className="relative flex w-full flex-col rounded-[24px] border border-hairline bg-elevated/85 p-2 shadow-card backdrop-blur-xl"
    >
      <div className="flex items-end gap-2">
        <textarea
          ref={textareaRef}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey) {
              event.preventDefault();
              if (canSubmit) onSubmit();
            }
          }}
          rows={1}
          aria-label="Ask Meridian a question"
          placeholder={compact ? 'Ask another question…' : 'Ask anything about your corpus…'}
          className={cx(
            'min-h-[40px] w-full resize-none bg-transparent px-2 py-2 text-[14px] leading-relaxed text-ink outline-none placeholder:text-ink-faint',
            compact ? 'max-h-[116px]' : 'max-h-[188px]',
          )}
        />
      </div>

      <div className="flex items-center justify-between gap-2 px-0.5 pt-0.5">
        <div className="flex min-w-0 items-center gap-1.5">
          <QueryControls value={controls} onChange={onControlsChange} disabled={streaming} />
          {llmSummary?.configured ? (
            <span
              title={
                llmSummary.model
                  ? `Serving model: ${llmSummary.provider ?? ''} · ${llmSummary.model}${llmSummary.pinnedByEnv ? ' (pinned by environment)' : ''}`
                  : 'A real LLM provider is connected'
              }
              className="hidden h-7 max-w-[220px] items-center rounded-pill border border-hairline px-2 text-[10.5px] font-medium text-ink-muted sm:inline-flex"
            >
              <span className="truncate">
                {llmSummary.model
                  ? `${llmSummary.provider ?? ''} · ${llmSummary.model}`
                  : 'LLM connected'}
              </span>
            </span>
          ) : null}
        </div>

        <div className="flex shrink-0 items-center gap-1.5">
          {!compact ? (
            <span className="hidden text-[10px] text-ink-faint sm:inline">
              <kbd className="rounded-[4px] border border-hairline bg-subtle px-1 py-[1px] font-sans text-[9.5px] font-semibold">
                ↵
              </kbd>{' '}
              ask ·{' '}
              <kbd className="rounded-[4px] border border-hairline bg-subtle px-1 py-[1px] font-sans text-[9.5px] font-semibold">
                ⇧↵
              </kbd>{' '}
              newline
            </span>
          ) : null}

          <AnimatePresence mode="popLayout" initial={false}>
            {streaming ? (
              <motion.button
                key="abort"
                type="button"
                onClick={onAbort}
                aria-label="Abort query"
                initial={{ scale: 0.8, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                exit={{ scale: 0.8, opacity: 0 }}
                transition={SPRING_SNAPPY}
                className="grid h-8 w-8 place-items-center rounded-full border border-fail/30 bg-fail-soft text-fail-ink transition-colors hover:border-fail/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-fail/40"
              >
                <Square className="h-3 w-3 fill-current" strokeWidth={0} />
              </motion.button>
            ) : (
              <motion.button
                key="submit"
                type="submit"
                disabled={!canSubmit}
                aria-label="Ask Meridian"
                whileTap={{ scale: 0.97 }}
                initial={{ scale: 0.8, opacity: 0 }}
                animate={{ scale: 1, opacity: 1 }}
                exit={{ scale: 0.8, opacity: 0 }}
                transition={SPRING_SNAPPY}
                className="grid h-8 w-8 place-items-center rounded-full bg-accent text-accent-contrast transition-colors hover:bg-accent-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <ArrowUp className="h-4 w-4" strokeWidth={2.6} />
              </motion.button>
            )}
          </AnimatePresence>
        </div>
      </div>
    </motion.form>
  );
}

/* -------------------------------------------------------------------------- */
/* Hero                                                                       */
/* -------------------------------------------------------------------------- */

function Hero({
  composer,
  onPick,
  disabled,
  prompts,
}: {
  composer: ReactNode;
  onPick: (prompt: string) => void;
  disabled: boolean;
  prompts: readonly SamplePrompt[];
}) {
  return (
    <div className="relative isolate mx-auto flex w-full max-w-3xl flex-col items-center gap-7 pt-2 sm:gap-8 sm:pt-10">
      {/* Ambient light pools — purely decorative, drift slowly behind the hero.
          The wrapper is masked so the blurred pools dissolve before the box
          edge instead of showing a straight rectangular cut. */}
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 -z-10 overflow-hidden"
        style={{
          maskImage: 'radial-gradient(ellipse 72% 68% at 50% 42%, #000 28%, transparent 76%)',
          WebkitMaskImage: 'radial-gradient(ellipse 72% 68% at 50% 42%, #000 28%, transparent 76%)',
        }}
      >
        <div
          className="animate-drift-a absolute -left-24 -top-40 h-[34rem] w-[34rem] rounded-full"
          style={{
            filter: 'blur(72px)',
            background: 'radial-gradient(circle at 50% 50%, var(--ambient-1), transparent 66%)',
          }}
        />
        <div
          className="animate-drift-b absolute -right-20 top-24 h-[28rem] w-[28rem] rounded-full"
          style={{
            filter: 'blur(72px)',
            background: 'radial-gradient(circle at 50% 50%, var(--ambient-2), transparent 64%)',
          }}
        />
      </div>

      <div className="flex flex-col items-center gap-3 text-center">
        <h1 className="max-w-2xl text-balance text-[clamp(1.9rem,4.2vw,3rem)] font-semibold leading-[1.06] tracking-[-0.045em] text-ink">
          Answers that{' '}
          <span className="text-accent">
            show their work
          </span>
          .
        </h1>

        <p className="max-w-xl text-balance text-[13.5px] leading-relaxed text-ink-muted">
          Meridian retrieves relevant passages, generates an answer, then verifies its citations.
          Open any citation to inspect the exact passage it came from.
        </p>
      </div>

      <div className="w-full">{composer}</div>

      <div className="grid w-full gap-2 sm:grid-cols-3">
        {prompts.map((prompt) => (
          <SpotlightCard
            key={prompt.id}
            as="button"
            type="button"
            disabled={disabled}
            onClick={() => onPick(prompt.prompt)}
            whileHover={{ y: -2 }}
            whileTap={{ scale: 0.97 }}
            transition={SPRING_SNAPPY}
            className="group flex flex-col gap-1.5 rounded-lg border border-hairline bg-elevated/80 p-3.5 text-left shadow-hairline backdrop-blur-xl transition-colors hover:border-accent/30 hover:bg-elevated disabled:cursor-not-allowed disabled:opacity-50"
          >
            <span className="flex items-center gap-1.5 text-[9.5px] font-semibold uppercase tracking-[0.16em] text-ink-faint">
              <span className="h-1 w-1 rounded-full bg-accent/60 transition-colors group-hover:bg-accent" />
              <span className="min-w-0 flex-1 truncate">{prompt.title}</span>
              <span
                aria-hidden="true"
                className="shrink-0 text-[10px] text-ink-faint/70 transition-all group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-accent"
              >
                ↗
              </span>
            </span>
            <span className="text-[12.5px] leading-snug text-ink-muted transition-colors group-hover:text-ink">
              {prompt.prompt}
            </span>
          </SpotlightCard>
        ))}
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Turns                                                                      */
/* -------------------------------------------------------------------------- */

function UserTurn({ message }: { message: AskMessage }) {
  return (
    <motion.div
      variants={STAGGER_ITEM}
      initial="initial"
      animate="animate"
      className="flex flex-col gap-1.5 border-l-2 border-accent/40 pl-3"
    >
      <span className="text-[9.5px] font-semibold uppercase tracking-[0.16em] text-ink-faint">
        Question
      </span>
      <p className="text-[15px] font-medium leading-relaxed text-ink">{message.content}</p>
    </motion.div>
  );
}

function SkeletonAnswer() {
  return (
    <div className="flex flex-col gap-2" aria-hidden="true">
      {[92, 78, 64].map((width, index) => (
        <div
          key={index}
          className="h-2.5 rounded-full"
          style={{
            width: `${width}%`,
            backgroundColor: 'var(--bg-subtle)',
            backgroundImage:
              'linear-gradient(90deg, transparent, rgb(var(--text-primary-rgb) / 0.07) 50%, transparent)',
            backgroundSize: '200% 100%',
            backgroundRepeat: 'no-repeat',
            animation: `meridian-shimmer 1.8s linear ${index * 140}ms infinite`,
          }}
        />
      ))}
    </div>
  );
}

interface AssistantTurnProps {
  message: AskMessage;
  onCitation: (messageId: string, citation: number) => void;
  onOpenLens: (messageId: string, tab: EvidenceTab) => void;
  onOpenSettings: () => void;
}

/** Ask's pill names what was actually checked; the lens keeps the full scope. */
export function verificationPillLabel(verification: VerificationSummary | null): string {
  const label = verificationLabel(verification);
  if (!verification || verification.scope === 'unchecked') return label;
  if (verification.scope === 'llm_judgment') return `${label} · source support, not fact-check`;
  return `${label} · format/numeric`;
}

const AssistantTurn = memo(function AssistantTurn({
  message,
  onCitation,
  onOpenLens,
  onOpenSettings,
}: AssistantTurnProps) {
  const response: QueryResponse | null = message.response;
  const sources: SearchResult[] =
    message.sources.length > 0 ? message.sources : (response?.source_chunks ?? []);
  const verification: VerificationSummary | null = message.verification ?? response?.verification ?? null;
  const streaming = message.status === 'streaming';
  const model = response?.serving.model ?? response?.serving_model ?? null;
  const latency = message.elapsedMs ?? null;
  const citedCount = [...citationIndices(message.content)].filter(
    (index) => index >= 1 && index <= sources.length,
  ).length;
  const refusalKind =
    answerStatusRefusal(response?.answer_status) ??
    (message.refusal ? 'refused' : null);
  const degradedReason = message.degradedReason ?? response?.degraded_reason ?? null;
  const retryWarnings =
    message.retryWarnings.length > 0
      ? message.retryWarnings
      : (response?.retry_warnings ?? []);
  const verifySkipped =
    !streaming &&
    message.status === 'complete' &&
    (refusalKind !== null || (verification?.scope ?? 'unchecked') === 'unchecked');
  const displayPipeline: PipelineStage[] = verifySkipped
    ? message.pipeline.map((stage) =>
        stage.id === 'verification' ? { ...stage, status: 'skipped', detail: stage.detail ?? 'skipped' } : stage,
      )
    : message.pipeline;
  const [traceOpen, setTraceOpen] = useState(false);

  return (
    <motion.div
      variants={STAGGER_ITEM}
      initial="initial"
      animate="animate"
      className="flex flex-col gap-2.5"
    >
      {streaming ? (
        <PipelinePulse
          stages={displayPipeline}
          streaming={streaming}
          startedAt={message.startedAt}
          elapsedMs={latency}
          degradedReason={degradedReason}
          className="self-start"
        />
      ) : displayPipeline.length > 0 ? (
        <div className="self-start">
          <button
            type="button"
            onClick={() => setTraceOpen((v) => !v)}
            className="inline-flex items-center gap-1.5 rounded-pill border border-hairline bg-subtle/50 px-2.5 py-1 text-[10.5px] font-medium text-ink-muted transition-colors hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
            aria-expanded={traceOpen}
          >
            <span
              className={cx(
                'inline-block h-1.5 w-1.5 rounded-full',
                refusalKind === 'refused' ? 'bg-fail' : refusalKind ? 'bg-warn' : 'bg-ok',
              )}
              aria-hidden="true"
            />
            <span>{message.status === 'error' ? 'Failed' : refusalKind ? 'Search complete' : 'Answer ready'}</span>
            <span className="tabular text-ink-faint">{formatMs(latency ?? response?.execution_time_ms ?? 0)}</span>
            <span className="text-ink-faint">{traceOpen ? '▾' : '▸'}</span>
          </button>
          {traceOpen ? (
            <div className="mt-2">
              <PipelinePulse
                stages={displayPipeline}
                streaming={false}
                startedAt={message.startedAt}
                elapsedMs={latency}
                degradedReason={degradedReason}
                className="self-start"
              />
            </div>
          ) : null}
        </div>
      ) : null}

      <div className="rounded-lg border border-hairline bg-elevated p-4 shadow-hairline sm:p-5">
        <div className="mb-3 flex flex-wrap items-center gap-1.5">
          {refusalKind === 'refused' ? (
            <StatusBadge tone="fail" size="sm" label="Refused" />
          ) : refusalKind === 'insufficient' ? (
            <StatusBadge tone="warn" size="sm" label="Insufficient context" />
          ) : null}
          {!refusalKind || (verification && verification.status !== 'unchecked') ? (
            <StatusBadge
              tone={verificationTone(verification)}
              size="sm"
              label={verificationPillLabel(verification)}
            />
          ) : null}
          {message.status === 'aborted' ? (
            <StatusBadge tone="warn" size="sm" label="aborted" />
          ) : null}
          {message.usedFallback ? (
            <StatusBadge tone="neutral" size="sm" label="non-stream fallback" />
          ) : null}

          <div className="ml-auto flex items-center gap-2 text-[10px] text-ink-faint">
            {response ? (
              <>
                <span className="tabular">{pluralize(response.cycle_count, 'search pass', 'search passes')}</span>
                <span className="opacity-40">·</span>
                <span className="tabular">{formatMs(latency ?? response.execution_time_ms)}</span>
                {model ? (
                  <>
                    <span className="opacity-40">·</span>
                    <span className="max-w-[10rem] truncate font-mono" title={model}>
                      {model}
                    </span>
                  </>
                ) : null}
              </>
            ) : streaming ? (
              <span className="inline-flex items-center gap-1">
                <Loader2 className="h-2.5 w-2.5 animate-spin" strokeWidth={2.6} />
                streaming
              </span>
            ) : null}
          </div>
        </div>

        {degradedReason || retryWarnings.length > 0 ? (
          <div className="mb-3 rounded-[7px] border border-warn/30 bg-warn-soft px-2.5 py-1.5 text-[11px] text-warn-ink">
            {degradedReason ? <p>{degradedReason}</p> : null}
            {retryWarnings.length > 0 ? (
              <ul className={degradedReason ? 'mt-1 flex flex-col gap-0.5' : 'flex flex-col gap-0.5'}>
                {retryWarnings.map((warning, index) => (
                  <li key={`${warning}-${index}`}>Retry warning: {warning}</li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}

        <div className="mx-auto max-w-[72ch]">
          {message.content.length > 0 ? (
            streaming ? (
              <p className="whitespace-pre-wrap text-[15px] leading-[1.8] text-ink">{message.content}</p>
            ) : (
              <MarkdownAnswer
                content={message.content}
                sources={sources}
                onCitation={(citation) => onCitation(message.id, citation)}
              />
            )
          ) : streaming ? (
            <SkeletonAnswer />
          ) : (
            <p className="text-[13px] text-ink-muted">
              {message.error ? 'No answer was produced.' : 'The model returned an empty answer.'}
            </p>
          )}
          <span className="sr-only" role="status" aria-live="polite">
            {!streaming && message.status === 'complete' && !refusalKind ? 'Answer ready.' : message.status === 'error' ? 'Answer failed.' : ''}
          </span>
        </div>

        {message.notConfigured ? (
          <div className="mt-3 rounded-lg border border-warn/30 bg-warn-soft p-3">
            <p className="text-[12px] font-semibold text-ink">No LLM provider connected</p>
            <p className="mt-1 text-[11.5px] leading-relaxed text-ink-muted">{message.error}</p>
            <button
              type="button"
              onClick={onOpenSettings}
              className="mt-2 inline-flex h-7 items-center gap-1.5 rounded-pill bg-accent px-2.5 text-[10.5px] font-semibold text-accent-contrast transition-colors hover:bg-accent-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
            >
              Open Settings
            </button>
          </div>
        ) : message.error ? (
          <p className="mt-3 rounded-[7px] border border-fail/30 bg-fail-soft px-2.5 py-1.5 text-[11.5px] text-fail-ink">
            {message.error}
          </p>
        ) : null}

        <div className="mt-4 flex flex-wrap items-center gap-1.5 border-t border-hairline pt-3">
          <LensButton
            icon={Files}
            label={`Sources · ${citedCount} cited · ${sources.length} retrieved`}
            onClick={() => onOpenLens(message.id, 'cited')}
            accent
          />
          <LensButton
            icon={FlaskConical}
            label="Search Inspector"
            onClick={() => onOpenLens(message.id, 'lab')}
          />
          <LensButton
            icon={ShieldCheck}
            label="Safety Check"
            onClick={() => onOpenLens(message.id, 'guardrails')}
          />
          {response?.trace_id ? (
            <span className="ml-auto truncate font-mono text-[9.5px] text-ink-faint">
              trace {response.trace_id}
            </span>
          ) : null}
        </div>
      </div>
    </motion.div>
  );
});

function LensButton({
  icon: Icon,
  label,
  onClick,
  accent = false,
}: {
  icon: typeof Files;
  label: string;
  onClick: () => void;
  accent?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cx(
        'inline-flex items-center gap-1 rounded-pill border text-[10.5px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40',
        accent
          ? 'h-7 border-accent/25 bg-accent-soft px-2.5 text-accent hover:border-accent/50'
          : 'h-6 border-transparent bg-transparent px-1.5 text-ink-muted hover:bg-subtle hover:text-ink',
      )}
    >
      <Icon className="h-2.5 w-2.5" strokeWidth={2.4} />
      {label}
    </button>
  );
}

/* -------------------------------------------------------------------------- */
/* Unconfigured empty state                                                     */
/* -------------------------------------------------------------------------- */

function UnconfiguredBanner({ onOpenSettings }: { onOpenSettings: () => void }) {
  return (
    <div
      role="status"
      className="flex flex-col gap-3 rounded-lg border border-warn/30 bg-warn-soft/60 px-3.5 py-3 sm:flex-row sm:items-center sm:justify-between"
    >
      <div className="min-w-0">
        <p className="text-[13px] font-semibold text-ink">No LLM provider connected</p>
        <p className="mt-0.5 text-[11.5px] leading-relaxed text-ink-muted">
          Connect a real model (Ollama, LiteLLM, OpenAI, Groq, OpenRouter, or custom
          OpenAI-compatible URL) in Settings to generate cited answers. Document upload and
          raw search still work without a model.
        </p>
      </div>
      <button
        type="button"
        onClick={onOpenSettings}
        className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-pill bg-accent px-3 text-[11px] font-semibold text-accent-contrast shadow-hairline transition-colors hover:bg-accent-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
      >
        Open Settings
      </button>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Ask view                                                                   */
/* -------------------------------------------------------------------------- */

export function AskView({ onOpenSettings }: { onOpenSettings?: () => void }) {
  const { tenantId } = useAuth();
  const { messages, isStreaming, submit, abort, reset } = useAskStream();

  const [controls, setControls] = useState<AskControls>(DEFAULT_ASK_CONTROLS);
  const [draft, setDraft] = useState('');
  const [samplePrompts, setSamplePrompts] = useState<readonly SamplePrompt[]>(
    GENERIC_SAMPLE_PROMPTS,
  );
  const [llmReadiness, setLlmReadiness] = useState<'loading' | 'configured' | 'unconfigured'>(
    'loading',
  );
  const [llmSummary, setLlmSummary] = useState<LlmSummary | null>(null);

  /* Probe the gateway via the user-safe summary endpoint (the full
     settings view is admin-only and 403s for regular users): without a real
     provider, Ask must say so instead of failing silently on first submit.
     A failed probe stays "loading" (unknown) so a transient outage never
     claims the gateway is unconfigured. */
  useEffect(() => {
    let disposed = false;
    let controller = new AbortController();
    const load = () => {
      controller.abort();
      controller = new AbortController();
      const { signal } = controller;
      apiFetch<unknown>('/v1/settings/llm/summary', { signal })
        .then((raw) => {
          if (disposed || signal.aborted) return;
          const summary = parseLlmSummary(raw);
          setLlmSummary(summary);
          setLlmReadiness(summary?.configured ? 'configured' : 'unconfigured');
        })
        .catch(() => {
          /* unknown — keep the loading state */
        });
    };
    load();
    const onSettingsSaved = () => load();
    const onNavigate = (event: Event) => {
      const detail = (event as CustomEvent<{ view?: string }>).detail;
      if (detail?.view === 'ask') load();
    };
    window.addEventListener('meridian:settings-saved', onSettingsSaved);
    window.addEventListener('meridian:navigate', onNavigate);
    return () => {
      disposed = true;
      controller.abort();
      window.removeEventListener('meridian:settings-saved', onSettingsSaved);
      window.removeEventListener('meridian:navigate', onNavigate);
    };
  }, [tenantId]);

  const openSettings = useCallback(() => {
    (onOpenSettings ?? (() => {}))();
  }, [onOpenSettings]);

  /* Welcome cards follow the loaded corpus when Vault titles are available;
     any failure leaves the generic prompts in place. */
  useEffect(() => {
    let disposed = false;
    let controller = new AbortController();
    const load = () => {
      controller.abort();
      controller = new AbortController();
      const { signal } = controller;
      apiFetch<unknown>('/v1/documents', { signal })
        .then((raw) => {
          if (disposed || signal.aborted) return;
          const titles = documentTitlesFromPayload(raw);
          if (titles.length > 0) setSamplePrompts(samplePromptsForTitles(titles));
        })
        .catch(() => {
          /* generic prompts stay */
        });
    };
    load();
    const onDocumentsChanged = () => load();
    const onNavigate = (event: Event) => {
      const detail = (event as CustomEvent<{ view?: string }>).detail;
      if (detail?.view === 'ask') load();
    };
    window.addEventListener('meridian:documents-changed', onDocumentsChanged);
    window.addEventListener('meridian:navigate', onNavigate);
    return () => {
      disposed = true;
      controller.abort();
      window.removeEventListener('meridian:documents-changed', onDocumentsChanged);
      window.removeEventListener('meridian:navigate', onNavigate);
    };
  }, [tenantId]);
  const [lens, setLens] = useState<EvidenceLensState>({
    open: false,
    tab: 'cited',
    messageId: null,
    citation: null,
  });

  const endRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLDivElement>(null);
  const hasThread = messages.length > 0;
  const [measuredClearance, setMeasuredClearance] = useState(0);

  const assistantMessages = useMemo(
    () => messages.filter((message) => message.role === 'assistant'),
    [messages],
  );
  const lastAssistant = assistantMessages[assistantMessages.length - 1] ?? null;

  /* Streamed length drives the scroll-follow: the answer grows without a new message. */
  const streamedLength = lastAssistant?.content.length ?? 0;

  /* Measure the floating composer so the thread clears exactly that much. */
  useEffect(() => {
    const node = composerRef.current;
    if (!node) return undefined;
    const measure = () => {
      const rect = node.getBoundingClientRect();
      // Reserve from the composer's top edge to the viewport bottom (plus a
      // gap), so a bottom-offset or height change can never overlap the thread.
      setMeasuredClearance(rect.height > 0 ? Math.max(0, window.innerHeight - rect.top) + 16 : 0);
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    return () => observer.disconnect();
  }, [hasThread]);

  /* Floor covers the floating offset before the first measurement frame. */
  const composerClearance = Math.max(measuredClearance, 208);

  const lensMessage = useMemo(() => {
    if (!lens.messageId) return lastAssistant;
    return messages.find((message) => message.id === lens.messageId) ?? lastAssistant;
  }, [lens.messageId, lastAssistant, messages]);

  const lensQuestion = useMemo(() => {
    if (!lensMessage) return '';
    const index = messages.findIndex((message) => message.id === lensMessage.id);
    for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
      const candidate = messages[cursor];
      if (candidate && candidate.role === 'user') return candidate.content;
    }
    return '';
  }, [lensMessage, messages]);

  const lensSources = lensMessage?.sources ?? [];
  const highlightedChunkId =
    lens.citation !== null ? (lensSources[lens.citation - 1]?.chunk_id ?? null) : null;
  const flaggedChunkIds = lensMessage?.response?.review_status.flagged_chunk_ids ?? [];

  const openLens = useCallback((messageId: string, tab: EvidenceTab, citation: number | null = null) => {
    setLens({ open: true, tab, messageId, citation });
  }, []);

  const handleCitation = useCallback((messageId: string, citation: number) => {
    setLens({ open: true, tab: 'cited', messageId, citation });
  }, []);

  const closeLens = useCallback(() => {
    setLens((current) => ({ ...current, open: false }));
  }, []);

  const changeTab = useCallback((tab: EvidenceTab) => {
    setLens((current) => ({ ...current, tab }));
  }, []);

  const ask = useCallback(
    (question: string) => {
      const trimmed = question.trim();
      if (!trimmed || isStreaming) return;
      setDraft('');
      submit(trimmed, controls);
    },
    [controls, isStreaming, submit],
  );

  const handleSubmit = useCallback(() => {
    ask(draft);
  }, [ask, draft]);

  /* Keep the newest turn in view. */
  useEffect(() => {
    if (!hasThread) return;
    const frame = window.requestAnimationFrame(() => {
      const node = endRef.current;
      // `scrollIntoView` is absent in jsdom and some embedded webviews.
      if (node && typeof node.scrollIntoView === 'function') {
        // Smooth scrolling is skipped while text streams (it queues one
        // animation per flush) and whenever reduced motion is requested.
        const behavior: ScrollBehavior = prefersReducedMotion() || isStreaming ? 'auto' : 'smooth';
        node.scrollIntoView({ behavior, block: 'end' });
      }
    });
    return () => window.cancelAnimationFrame(frame);
  }, [hasThread, messages.length, streamedLength, isStreaming]);

  const composer = (
    <Composer
      value={draft}
      onChange={setDraft}
      onSubmit={handleSubmit}
      onAbort={abort}
      streaming={isStreaming}
      controls={controls}
      onControlsChange={setControls}
      compact={hasThread}
      llmSummary={llmSummary}
    />
  );

  return (
    <div className="relative">
      {llmReadiness === 'unconfigured' ? (
        <div className="mx-auto w-full max-w-3xl px-4 pt-4">
          <UnconfiguredBanner onOpenSettings={openSettings} />
        </div>
      ) : null}
      {!hasThread ? (
        <Hero
          composer={composer}
          onPick={(prompt) => ask(prompt)}
          disabled={isStreaming}
          prompts={samplePrompts}
        />
      ) : (
        <>
          <motion.div
            variants={STAGGER_CONTAINER}
            initial="initial"
            animate="animate"
            className="mx-auto flex w-full max-w-3xl flex-col gap-7"
            style={{ paddingBottom: `${composerClearance}px` }}
          >
            <motion.div
              variants={STAGGER_ITEM}
              className="flex items-center justify-between gap-2"
            >
              <p className="flex items-center gap-1.5 text-[9.5px] font-semibold uppercase tracking-[0.16em] text-ink-faint">
                <Wrench className="h-3 w-3" strokeWidth={2.2} />
                Ask · tenant {tenantId}
              </p>
              <button
                type="button"
                onClick={reset}
                className="inline-flex h-6 items-center gap-1 rounded-pill border border-hairline bg-elevated/70 px-2 text-[10.5px] font-medium text-ink-muted transition-colors hover:border-accent/30 hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
              >
                <Plus className="h-2.5 w-2.5" strokeWidth={2.6} />
                New question
              </button>
            </motion.div>

            {messages.map((message) =>
              message.role === 'user' ? (
                <UserTurn key={message.id} message={message} />
              ) : (
                <AssistantTurn
                  key={message.id}
                  message={message}
                  onCitation={handleCitation}
                  onOpenLens={openLens}
                  onOpenSettings={openSettings}
                />
              ),
            )}

            <div
              ref={endRef}
              aria-hidden="true"
              className="h-px w-full"
              style={{ scrollMarginBottom: `${composerClearance}px` }}
            />
          </motion.div>

          {typeof document !== 'undefined'
            ? createPortal(
                <div className="pointer-events-none fixed inset-x-0 bottom-[6.25rem] z-40 flex justify-center px-4 sm:bottom-[6.75rem]">
                  <div
                    ref={composerRef}
                    className="pointer-events-auto w-full max-w-3xl"
                  >
                    {composer}
                  </div>
                </div>,
                document.body,
              )
            : null}
        </>
      )}

      <EvidenceLens
        open={lens.open}
        onClose={closeLens}
        tab={lens.tab}
        onTabChange={changeTab}
        sources={lensSources}
        verification={lensMessage?.verification ?? lensMessage?.response?.verification ?? null}
        query={lensQuestion}
        highlightedChunkId={highlightedChunkId}
        flaggedChunkIds={flaggedChunkIds}
        answerText={lensMessage?.content ?? ''}
        sampleText={lensMessage?.content ?? ''}
      />
    </div>
  );
}

export default AskView;
