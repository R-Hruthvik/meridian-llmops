/**
 * Session 2 contract tests — the Ask workspace.
 *
 * Covers the streaming controller end to end (SSE → stages → tokens → envelope,
 * plus fallback and abort), the sanitizing Markdown/citation pipeline, and that
 * every new component renders server-side without touching the DOM.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import App from '../src/App';
import { providerNotConfiguredMessage } from '../src/core/api';
import { AuthProvider } from '../src/core/auth';
import { AskView, renderAnswerMarkdown, verificationPillLabel } from '../src/features/ask/AskView';
import EvidenceLens, {
  citationIndices,
  rrfCeiling,
  verificationLabel,
} from '../src/features/ask/EvidenceLens';
import PipelinePulse from '../src/features/ask/PipelinePulse';
import {
  answerStatusRefusal,
  buildRetrievePayload,
  cleanDocumentTitle,
  DEFAULT_ASK_CONTROLS,
  documentTitlesFromPayload,
  GENERIC_SAMPLE_PROMPTS,
  samplePromptsForTitles,
  formatMs,
  pluralize,
  DEFAULT_RETRIEVAL_OVERRIDES,
  normalizeGuardrailResult,
  normalizeQueryResponse,
  normalizeRetrievalParams,
  normalizeSearchResults,
  normalizeVerification,
} from '../src/features/ask/types';
import {
  completeStage,
  createPipeline,
  resolveStageId,
  useAskStream,
  type UseAskStreamResult,
} from '../src/features/ask/useAskStream';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

/* -------------------------------------------------------------------------- */
/* Fixtures                                                                   */
/* -------------------------------------------------------------------------- */

const CHUNK = {
  chunk_id: 'ch_1',
  document_id: 'doc_1',
  text: 'Provider shall remediate within thirty (30) days of written notice.',
  score: 0.91,
  retrieval_method: 'hybrid',
  metadata: { page: 12 },
  rank: 1,
  filename: 'msa.pdf',
  title: 'MSA',
  page_start: 12,
  heading_path: '4.2',
  scores: { vector: 0.9 },
  chunk_index: 4,
};

const ENVELOPE = {
  query: 'window?',
  answer: 'Thirty days [1].',
  source_chunks: [CHUNK],
  entities: [],
  cycle_count: 2,
  verified: true,
  refusal: false,
  execution_time_ms: 2140,
  serving: { provider: 'openai', model: 'gpt-4.1-mini', fresh: true },
  answer_status: 'answered',
  verification: {
    status: 'citations_ok',
    scope: 'format_and_numeric_consistency',
    invalid_citations: [],
    uncited_claims: [],
    numeric_mismatches: [],
    unsupported_claims: [],
    contradictions: [],
  },
  review_status: { flagged_chunk_ids: ['ch_1'] },
  timings_ms: { retrieve: 288 },
};

const FULL_ENVELOPE = {
  ...ENVELOPE,
  sources: [CHUNK],
  entities: [
    {
      name: 'Provider',
      normalized_name: 'provider',
      entity_type: 'party',
      properties: {},
      document_ids: ['doc_1'],
      chunk_ids: ['ch_1'],
    },
  ],
  degraded_reason: 'provider degraded',
  serving_provider: 'openai',
  serving_model: 'gpt-4.1-mini',
  debug: { route: 'hybrid' },
  request_id: 'req_1',
  trace_id: 'trace_1',
  provider: 'openai',
  model: 'gpt-4.1-mini',
  timings_ms: { retrieve: 288, total: 2140 },
  usage: { input_tokens: 12, output_tokens: 4 },
};

function sseFrame(event: string, data: unknown): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

interface ControlledStream {
  response: Response;
  send: (event: string, data: unknown) => void;
  close: () => void;
  fail: (reason?: unknown) => void;
}

function controlledStream(): ControlledStream {
  const encoder = new TextEncoder();
  let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });

  return {
    response: new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } }),
    send: (event, data) => controller?.enqueue(encoder.encode(sseFrame(event, data))),
    close: () => controller?.close(),
    fail: (reason) => controller?.error(reason),
  };
}

const tick = async (ms = 60) => {
  await vi.advanceTimersByTimeAsync(ms);
};

/* -------------------------------------------------------------------------- */
/* Hook harness                                                               */
/* -------------------------------------------------------------------------- */

let container: HTMLDivElement;
let root: Root;
let latest: UseAskStreamResult | null = null;

function Probe() {
  latest = useAskStream();
  return null;
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  latest = null;
  act(() => {
    root.render(
      <AuthProvider>
        <Probe />
      </AuthProvider>,
    );
  });
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('fresh Ask mount', () => {
  it('paints hero and composer on the first render, with no async gating', () => {
    act(() => {
      root.render(
        <AuthProvider>
          <App />
        </AuthProvider>,
      );
    });

    // No await/tick: the welcome must be in the document from the first commit.
    const host = document.querySelector('[data-view="ask"]');
    expect(host).not.toBeNull();
    expect(host?.hasAttribute('hidden')).toBe(false);
    expect(document.body.textContent).toContain('show their work');
    const composer = document.querySelector<HTMLTextAreaElement>(
      'textarea[aria-label="Ask Meridian a question"]',
    );
    expect(composer).not.toBeNull();
    expect(composer?.placeholder).toBe('Ask anything about your corpus…');
    expect(host?.contains(composer)).toBe(true);

    // The primary dock is present on the initial Ask mount, before any
    // query, with every view reachable.
    const dock = document.querySelector('nav[aria-label="Primary"]');
    expect(dock).not.toBeNull();
    for (const label of ['Ask', 'Library', 'System', 'Settings']) {
      expect(dock?.querySelector(`button[aria-label="${label}"]`)).not.toBeNull();
    }

    // Tenant badge is a read-only span, never a button/dropdown trigger.
    const tenantBadge = document.querySelector('[aria-label^="Active tenant"]');
    expect(tenantBadge?.tagName).toBe('SPAN');
    expect(document.querySelector('button[title^="Tenant scope"]')).toBeNull();
  });
});

/* -------------------------------------------------------------------------- */
/* Pure helpers                                                               */
/* -------------------------------------------------------------------------- */

describe('formatting helpers', () => {
  it('rounds millisecond timings to integers and pluralizes counts', () => {
    expect(formatMs(2140.123456789)).toBe('2140ms');
    expect(formatMs(87.6)).toBe('88ms');
    expect(pluralize(1, 'cycle')).toBe('1 cycle');
    expect(pluralize(2, 'cycle')).toBe('2 cycles');
    expect(pluralize(1, 'collection')).toBe('1 collection');
  });

  it('derives welcome prompts from document titles, else generic corpus prompts', () => {
    expect(documentTitlesFromPayload([{ title: 'Alpha' }, { name: 'Beta' }, { title: ' alpha ' }])).toEqual([
      'Alpha',
      'Beta',
    ]);
    expect(documentTitlesFromPayload({ documents: [{ filename: 'Gamma.pdf' }] })).toEqual(['Gamma.pdf']);
    expect(documentTitlesFromPayload(null)).toEqual([]);

    const fromDocs = samplePromptsForTitles(['Alpha Report', 'Beta Guide']);
    expect(fromDocs).toHaveLength(3);
    expect(fromDocs[0]?.prompt).toContain('Alpha Report');
    expect(fromDocs[1]?.prompt).toContain('Beta Guide');
    expect(fromDocs[2]).toEqual(GENERIC_SAMPLE_PROMPTS[0]);

    expect(samplePromptsForTitles([])).toEqual([...GENERIC_SAMPLE_PROMPTS]);
    expect(samplePromptsForTitles(['  ', ''])).toEqual([...GENERIC_SAMPLE_PROMPTS]);
  });

  it('cleans document titles and builds varied, natural prompt cards', () => {
    expect(cleanDocumentTitle('01 fastapi guide')).toBe('FastAPI guide');
    expect(cleanDocumentTitle('03_litellm setup')).toBe('LiteLLM setup');
    expect(cleanDocumentTitle('2 - qdrant notes.pdf')).toBe('Qdrant notes');

    const prompts = samplePromptsForTitles(['01 fastapi guide', '03_litellm setup', '02 qdrant notes']);
    expect(prompts).toHaveLength(3);
    expect(prompts[0]?.title).toBe('FastAPI guide');
    expect(prompts[1]?.title).toBe('LiteLLM setup');
    expect(prompts[2]?.title).toBe('Qdrant notes');
    // varied templates
    expect(prompts[0]?.prompt).toContain('overview');
    expect(prompts[0]?.prompt).toContain('FastAPI guide');
    expect(prompts[1]?.prompt.toLowerCase()).toContain('compare');
    expect(prompts[2]?.prompt.toLowerCase()).toContain('setup');
    // US spelling / no British "Summarise"
    expect(prompts.map((p) => p.prompt).join(' ')).not.toContain('Summarise');
    // no robotic repeated pattern
    expect(new Set(prompts.map((p) => p.prompt)).size).toBe(3);
  });

  it('derives refusal from answer_status and parses retry warnings defensively', () => {
    const refused = normalizeQueryResponse({
      ...ENVELOPE,
      refusal: false,
      answer_status: 'refused',
      retry_warnings: ['rate limited', 'timeout'],
    });
    expect(refused?.refusal).toBe(true);
    expect(refused?.retry_warnings).toEqual(['rate limited', 'timeout']);

    const insufficient = normalizeQueryResponse({ ...ENVELOPE, answer_status: 'insufficient_context' });
    expect(insufficient?.refusal).toBe(true);
    expect(answerStatusRefusal('insufficient_context')).toBe('insufficient');
    expect(answerStatusRefusal('answered')).toBeNull();

    expect(normalizeQueryResponse({ ...ENVELOPE, retry_warnings: 'single warning' })?.retry_warnings).toEqual([
      'single warning',
    ]);
    expect(normalizeQueryResponse(ENVELOPE)?.retry_warnings).toEqual([]);
  });

  it('normalizes RRF against the 2/(k+1) ceiling, defaulting k to 60', () => {
    expect(rrfCeiling(60)).toBeCloseTo(2 / 61, 10);
    expect(rrfCeiling(null)).toBeCloseTo(2 / 61, 10);
    expect(rrfCeiling(undefined)).toBeCloseTo(2 / 61, 10);
    expect(rrfCeiling(10)).toBeCloseTo(2 / 11, 10);
  });

  it('labels an unchecked verdict as not checked, never as ok', () => {
    expect(verificationLabel(normalizeVerification(undefined))).toBe('not checked');
    expect(verificationLabel(null)).toBe('unverified');
  });
});

describe('pipeline helpers', () => {
  it('starts with the guardrail stage live', () => {
    const pipeline = createPipeline();
    expect(pipeline.map((stage) => stage.id)).toEqual([
      'guardrail',
      'retrieval',
      'generation',
      'verification',
    ]);
    expect(pipeline[0]?.status).toBe('active');
    expect(pipeline.slice(1).every((stage) => stage.status === 'pending')).toBe(true);
  });

  it('completes a stage and hands the baton to the next one', () => {
    const pipeline = completeStage(createPipeline(), 'retrieval', 'hybrid · 24', 288);
    const retrieval = pipeline.find((stage) => stage.id === 'retrieval');
    const generation = pipeline.find((stage) => stage.id === 'generation');
    expect(retrieval?.status).toBe('complete');
    expect(retrieval?.detail).toBe('hybrid · 24');
    expect(retrieval?.ms).toBe(288);
    expect(generation?.status).toBe('active');
  });

  it('maps arbitrary SSE stage names onto canonical stages', () => {
    expect(resolveStageId('retrieval_complete', '')).toBe('retrieval');
    expect(resolveStageId('verification_complete', '')).toBe('verification');
    expect(resolveStageId('stage', 'dense search')).toBe('retrieval');
    expect(resolveStageId('stage', 'guardrail_input')).toBe('guardrail');
    expect(resolveStageId('stage', 'synthesize')).toBe('generation');
    expect(resolveStageId('stage', 'rerank')).toBeNull();
    expect(resolveStageId('unknown', '')).toBeNull();
  });
});

/* -------------------------------------------------------------------------- */
/* Normalizers                                                                */
/* -------------------------------------------------------------------------- */

describe('wire normalizers', () => {
  it('accepts envelopes, bare arrays and single chunks', () => {
    expect(normalizeSearchResults({ results: [CHUNK] })).toHaveLength(1);
    expect(normalizeSearchResults([CHUNK])).toHaveLength(1);
    expect(normalizeSearchResults({ dense: [CHUNK] })[0]?.chunk_id).toBe('ch_1');
    expect(normalizeSearchResults(CHUNK)[0]?.rank).toBe(1);
    expect(normalizeSearchResults(null)).toEqual([]);
  });

  it('preserves score and retrieval method from retrieve-like chunks', () => {
    const [chunk] = normalizeSearchResults({
      chunks: [{ ...CHUNK, scores: { final: 0.91 } }],
    });
    expect(chunk?.score).toBe(0.91);
    expect(chunk?.retrieval_method).toBe('hybrid');
    expect(chunk?.scores.final).toBe(0.91);
  });

  it('degrades unknown verification payloads to unchecked', () => {
    expect(normalizeVerification(undefined).status).toBe('unchecked');
    expect(normalizeVerification({ status: 'nonsense' }).status).toBe('unchecked');
    expect(normalizeVerification({ status: 'citations_failed', invalid_citations: [2] })).toMatchObject({
      status: 'citations_failed',
      invalid_citations: [2],
    });
  });

  it('produces a complete QueryResponse from a partial payload', () => {
    const response = normalizeQueryResponse({ answer: 'hi', cycle_count: '3' });
    expect(response).not.toBeNull();
    expect(response?.answer).toBe('hi');
    expect(response?.cycle_count).toBe(3);
    expect(response?.verification.status).toBe('unchecked');
    expect(response?.source_chunks).toEqual([]);
    expect(response?.serving).toEqual({ provider: null, model: null, fresh: false });
    expect(normalizeQueryResponse({ unrelated: true })).toBeNull();
  });

  it('normalizes guardrail results', () => {
    const result = normalizeGuardrailResult({
      allowed: false,
      sanitized_text: 'x',
      policy_violations: ['pii'],
      action_taken: 'block',
    });
    expect(result).toEqual({
      allowed: false,
      sanitized_text: 'x',
      policy_violations: ['pii'],
      action_taken: 'block',
      rails_checked: null,
      mode: null,
    });
    expect(normalizeGuardrailResult('nope')).toBeNull();

    // Optional backend fields pass through defensively; absent stays null.
    expect(
      normalizeGuardrailResult({
        allowed: true,
        sanitized_text: 'ok',
        rails_checked: ['pii', 'prompt_injection'],
        mode: 'policy',
      }),
    ).toMatchObject({
      rails_checked: ['pii', 'prompt_injection'],
      mode: 'policy',
    });
    expect(
      normalizeGuardrailResult({ allowed: true, rails_checked: 'pii', mode: 42 })?.mode,
    ).toBeNull();
  });
});

describe('fail-closed 503 parsing', () => {
  it('parses provider_not_configured from FastAPI and bare code payloads', () => {
    expect(
      providerNotConfiguredMessage({
        detail: { code: 'provider_not_configured', message: 'No LLM provider is connected.' },
      }),
    ).toBe('No LLM provider is connected.');
    expect(providerNotConfiguredMessage({ code: 'provider_not_configured' })).toBe(
      'No LLM provider is connected. Connect a model in Settings to generate cited answers.',
    );
    expect(providerNotConfiguredMessage('provider_not_configured')).toBe(
      'No LLM provider is connected. Connect a model in Settings to generate cited answers.',
    );
    expect(providerNotConfiguredMessage({ detail: 'upstream crashed' })).toBeNull();
    expect(providerNotConfiguredMessage(null)).toBeNull();
  });
});

/* -------------------------------------------------------------------------- */
/* Streaming                                                                  */
/* -------------------------------------------------------------------------- */

describe('PipelinePulse skipped state', () => {
  it('renders skipped stage with muted styling and no green check', () => {
    const html = renderToStaticMarkup(
      <PipelinePulse
        stages={[
          { id: 'guardrail', label: 'Guardrails', status: 'complete', detail: null, ms: 10 },
          { id: 'retrieval', label: 'Retrieve', status: 'complete', detail: null, ms: 20 },
          { id: 'generation', label: 'Generate', status: 'complete', detail: null, ms: 30 },
          { id: 'verification', label: 'Verify', status: 'skipped', detail: 'skipped', ms: null },
        ]}
        streaming={false}
        startedAt={null}
        elapsedMs={100}
      />,
    );
    expect(html).toContain('Verify');
    expect(html).toContain('text-ink-faint');
    const okCount = (html.match(/bg-ok-soft/g) || []).length;
    expect(okCount).toBe(3);
  });
});

describe('AskView trust/home polish', () => {
  it('disables send when composer is empty or whitespace', () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).includes('/v1/settings/llm')
          ? Response.json({
              active_provider: 'openai',
              default_model: 'gpt-4.1-mini',
              providers_configured: { openai: true },
            })
          : Response.json([]),
      ),
    );
    act(() => {
      root.render(
        <AuthProvider>
          <AskView />
        </AuthProvider>,
      );
    });
    const send = () => document.querySelector<HTMLButtonElement>('button[aria-label="Ask Meridian"]');
    expect(send()).not.toBeNull();
    expect(send()?.disabled).toBe(true);

    const textarea = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="Ask Meridian a question"]');
    expect(textarea).not.toBeNull();
    act(() => {
      if (!textarea) return;
      const native = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
      native?.set?.call(textarea, '   ');
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(send()?.disabled).toBe(true);
  });

  it('renders real serving provenance and never a mock badge', async () => {
    const stream = controlledStream();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/v1/settings/llm')) {
          return Response.json({
            active_provider: 'openai',
            default_model: 'gpt-4.1-mini',
            providers_configured: { openai: true },
          });
        }
        if (url.includes('/v1/documents')) {
          return Response.json([]);
        }
        return stream.response;
      }),
    );

    act(() => {
      root.render(
        <AuthProvider>
          <AskView />
        </AuthProvider>,
      );
    });

    const textarea = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="Ask Meridian a question"]');
    expect(textarea).not.toBeNull();
    await act(async () => {
      if (!textarea) return;
      const native = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
      native?.set?.call(textarea, 'window?');
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    });

    const form = textarea?.closest('form');
    await act(async () => {
      form?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    });

    await act(async () => {
      stream.send('done', ENVELOPE);
      stream.close();
      await tick(120);
    });

    const text = document.body.textContent ?? '';
    expect(text).toContain('Answer ready');
    expect(text).toContain('gpt-4.1-mini');
    expect(text).not.toContain('Offline preview');
    expect(text).not.toContain('Mock');
    expect(text).not.toContain('deterministic-mock');
  });

  it('shows an explicit unconfigured error for 503 provider_not_configured (never Answer ready)', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/v1/settings/llm')) {
          return Response.json({
            active_provider: 'openai',
            default_model: 'gpt-4.1-mini',
            providers_configured: { openai: true },
          });
        }
        if (url.includes('/v1/query/stream')) {
          return Response.json(
            {
              detail: {
                code: 'provider_not_configured',
                message: 'No LLM provider is connected. Connect a model in Settings.',
              },
            },
            { status: 503, headers: { 'content-type': 'application/json' } },
          );
        }
        return new Response('{}', { status: 500 });
      }),
    );

    act(() => {
      root.render(
        <AuthProvider>
          <AskView />
        </AuthProvider>,
      );
    });

    const textarea = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="Ask Meridian a question"]');
    expect(textarea).not.toBeNull();
    await act(async () => {
      if (!textarea) return;
      const native = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
      native?.set?.call(textarea, 'window?');
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    });

    const form = textarea?.closest('form');
    await act(async () => {
      form?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await tick(120);
    });

    const text = document.body.textContent ?? '';
    expect(text).toContain('No LLM provider connected');
    expect(text).toContain('Open Settings');
    expect(text).not.toContain('Answer ready');
    expect(text).not.toContain('Search complete');
  });

  it('shows Search complete (not Answer ready) on a real-LLM refusal', async () => {
    const stream = controlledStream();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/v1/settings/llm')) {
          return Response.json({
            active_provider: 'openai',
            default_model: 'gpt-4.1-mini',
            providers_configured: { openai: true },
          });
        }
        if (url.includes('/v1/documents')) return Response.json([]);
        return stream.response;
      }),
    );

    act(() => {
      root.render(
        <AuthProvider>
          <AskView />
        </AuthProvider>,
      );
    });

    const textarea = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="Ask Meridian a question"]');
    expect(textarea).not.toBeNull();
    await act(async () => {
      if (!textarea) return;
      const native = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
      native?.set?.call(textarea, 'off topic?');
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    });

    const form = textarea?.closest('form');
    await act(async () => {
      form?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    });

    const refusalEnvelope = {
      ...ENVELOPE,
      answer: "I don't have enough context.",
      refusal: true,
      answer_status: 'refused',
      verified: false,
      verification: {
        status: 'unchecked',
        scope: 'unchecked',
        invalid_citations: [],
        uncited_claims: [],
        numeric_mismatches: [],
        unsupported_claims: [],
        contradictions: [],
      },
    };
    await act(async () => {
      stream.send('done', refusalEnvelope);
      stream.close();
      await tick(120);
    });

    const text = document.body.textContent ?? '';
    expect(text).toContain('Refused');
    expect(text).toContain('Search complete');
    expect(text).not.toContain('Answer ready');
    expect(text).not.toContain('Offline preview');
    const traceBtn = [...document.body.querySelectorAll('button')].find((b) =>
      (b.textContent ?? '').includes('Search complete'),
    );
    expect(traceBtn).not.toBeNull();
    await act(async () => {
      traceBtn?.click();
      await tick(20);
    });
    expect(document.body.textContent).toContain('Verify');
    expect(document.querySelectorAll('.bg-ok-soft').length).toBe(3);
  });

  it('renders the unconfigured empty state when no real provider is configured', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes('/v1/settings/llm')) {
          return Response.json({
            active_provider: 'openai',
            default_model: '',
            providers_configured: { openai: false, ollama: false },
          });
        }
        if (url.includes('/v1/documents')) return Response.json([]);
        return new Response('{}', { status: 500 });
      }),
    );

    act(() => {
      root.render(
        <AuthProvider>
          <AskView />
        </AuthProvider>,
      );
    });

    await act(async () => {
      await tick(80);
    });

    const text = document.body.textContent ?? '';
    expect(text).toContain('No LLM provider connected');
    expect(text).toContain('Connect a real model');
    expect(text).toContain('Open Settings');
    expect(text).not.toContain('Answer ready');
  });
});

describe('useAskStream', () => {
  it('folds SSE frames into a completed turn', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('What is the remediation window?', DEFAULT_ASK_CONTROLS);
    });

    expect(latest?.isStreaming).toBe(true);
    expect(latest?.messages).toHaveLength(2);
    expect(latest?.messages[0]?.role).toBe('user');
    expect(latest?.messages[1]?.status).toBe('streaming');

    await act(async () => {
      stream.send('guardrail_input', { status: 'passed', ms: 41 });
      stream.send('retrieval_complete', { detail: 'hybrid · 18', cycle_count: 2, results: [CHUNK] });
      stream.send('token', { text: 'Thirty ' });
      stream.send('token', { text: 'days [1].' });
      await tick(70);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.content).toBe('Thirty days [1].');
    expect(assistant?.sources).toHaveLength(1);
    expect(assistant?.pipeline.find((stage) => stage.id === 'retrieval')?.status).toBe('complete');
    expect(assistant?.pipeline.find((stage) => stage.id === 'generation')?.status).toBe('active');

    await act(async () => {
      stream.send('verification_complete', {
        verification: ENVELOPE.verification,
        detail: 'citations_ok',
      });
      stream.send('done', ENVELOPE);
      stream.close();
      await tick(90);
    });

    const finished = latest?.messages[1];
    expect(latest?.isStreaming).toBe(false);
    expect(finished?.status).toBe('complete');
    expect(finished?.content).toBe('Thirty days [1].');
    expect(finished?.verification?.status).toBe('citations_ok');
    expect(finished?.response?.serving.model).toBe('gpt-4.1-mini');
    expect(finished?.elapsedMs).toBe(2140);
    expect(finished?.pipeline.every((stage) => stage.status === 'complete')).toBe(true);
    expect(finished?.usedFallback).toBe(false);
  });

  it('marks started stages active and only completes stages on completion status', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('stage', { name: 'retrieving', status: 'in_progress' });
      await tick(20);
    });
    let assistant = latest?.messages[1];
    expect(assistant?.pipeline.find((stage) => stage.id === 'guardrail')?.status).toBe('complete');
    expect(assistant?.pipeline.find((stage) => stage.id === 'retrieval')?.status).toBe('active');

    await act(async () => {
      stream.send('stage', { name: 'retrieving', status: 'complete', timings_ms: { retrieve: 12 } });
      await tick(20);
    });
    assistant = latest?.messages[1];
    expect(assistant?.pipeline.find((stage) => stage.id === 'retrieval')?.status).toBe('complete');
    expect(assistant?.pipeline.find((stage) => stage.id === 'generation')?.status).toBe('active');

    await act(async () => {
      stream.send('stage', { name: 'verifying', status: 'in_progress' });
      await tick(20);
    });
    assistant = latest?.messages[1];
    expect(assistant?.pipeline.find((stage) => stage.id === 'generation')?.status).toBe('complete');
    expect(assistant?.pipeline.find((stage) => stage.id === 'verification')?.status).toBe('active');

    await act(async () => {
      stream.send('error', { message: 'stop' });
      stream.close();
      await tick(60);
    });
  });

  it('runs the real backend sequence without a phantom rerank stage', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('stage', { name: 'retrieving', status: 'started' });
      stream.send('retrieval_complete', { chunk_ids: ['ch_1'], timings_ms: { retrieve: 12 } });
      stream.send('stage', { name: 'retrieving', status: 'complete', timings_ms: { retrieve: 12 } });
      stream.send('stage', { name: 'generating', status: 'started' });
      stream.send('token', { delta: 'Thirty days [1].' });
      stream.send('stage', { name: 'generating', status: 'complete', timings_ms: { generate: 10 } });
      stream.send('stage', { name: 'verifying', status: 'started' });
      stream.send('verification_complete', {
        status: ENVELOPE.verification.status,
        citations: ['ch_1'],
      });
      stream.send('stage', { name: 'verifying', status: 'complete' });
      stream.send('done', FULL_ENVELOPE);
      stream.close();
      await tick(90);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('complete');
    expect(assistant?.pipeline.map((stage) => stage.id)).toEqual([
      'guardrail',
      'retrieval',
      'generation',
      'verification',
    ]);
    expect(assistant?.pipeline.some((stage) => stage.status === 'active' || stage.status === 'pending')).toBe(
      false,
    );
  });

  it('keeps an error state when an error frame follows partial tokens', async () => {
    const stream = controlledStream();
    const fetchMock = vi.fn(async () => stream.response);
    vi.stubGlobal('fetch', fetchMock);

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('token', { delta: 'Partial ' });
      await tick(20);
      stream.send('error', { message: 'provider timeout' });
      stream.send('done', ENVELOPE);
      stream.close();
      await tick(80);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('error');
    expect(assistant?.error).toBe('provider timeout');
    expect(assistant?.content).toBe('Partial ');
    expect(latest?.isStreaming).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('marks a token-then-close stream as truncated instead of complete', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('retrieval_complete', { detail: 'hybrid · 18', results: [CHUNK] });
      stream.send('token', { text: 'Partial answer ' });
      await tick(20);
      stream.close();
      await tick(120);
    });

    const assistant = latest?.messages[1];
    expect(latest?.isStreaming).toBe(false);
    expect(assistant?.status).toBe('error');
    expect(assistant?.content).toBe('Partial answer ');
    expect(assistant?.error).toBeTruthy();
    expect(assistant?.pipeline.find((stage) => stage.id === 'generation')?.status).toBe('failed');
  });

  it('surfaces the stream failure when the transport errors after a token', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('token', { text: 'Partial answer ' });
      await tick(20);
      stream.fail(new Error('socket hang up'));
      await tick(120);
    });

    const assistant = latest?.messages[1];
    expect(latest?.isStreaming).toBe(false);
    expect(assistant?.status).toBe('error');
    expect(assistant?.content).toBe('Partial answer ');
    expect(assistant?.error).toBe('Stream interrupted: socket hang up');
    expect(assistant?.pipeline.find((stage) => stage.id === 'generation')?.status).toBe('failed');
  });

  it('marks the turn failed when a terminal frame carries no envelope', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('token', { text: 'Partial answer ' });
      await tick(20);
      stream.send('done', { unrelated: true });
      stream.close();
      await tick(120);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('error');
    expect(assistant?.content).toBe('Partial answer ');
    expect(assistant?.error).toBe('Terminal frame carried no answer envelope.');
    expect(assistant?.pipeline.find((stage) => stage.id === 'generation')?.status).toBe('failed');
  });

  it('handles retrieval_complete chunk metadata without creating or wiping sources', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('stage', { name: 'retrieving', status: 'started' });
      stream.send('retrieval_complete', { chunk_ids: ['ch_1', 'ch_2'], timings_ms: { retrieve: 12 } });
      stream.send('stage', { name: 'retrieving', status: 'complete', timings_ms: { retrieve: 12 } });
      await tick(20);
    });
    let assistant = latest?.messages[1];
    expect(assistant?.sources).toEqual([]);
    expect(assistant?.pipeline.find((stage) => stage.id === 'retrieval')?.status).toBe('complete');
    expect(assistant?.pipeline.find((stage) => stage.id === 'retrieval')?.detail).toBe('2 chunks');

    await act(async () => {
      stream.send('retrieval_complete', {
        results: [CHUNK],
        chunk_ids: ['ch_1'],
        timings_ms: { retrieve: 14 },
      });
      await tick(20);
    });
    assistant = latest?.messages[1];
    expect(assistant?.sources).toHaveLength(1);
    expect(assistant?.sources[0]?.chunk_id).toBe('ch_1');

    await act(async () => {
      stream.send('retrieval_complete', { chunk_ids: ['ch_1', 'ch_2'], timings_ms: { total: 20 } });
      await tick(20);
    });
    assistant = latest?.messages[1];
    expect(assistant?.sources).toHaveLength(1);
    expect(assistant?.sources[0]?.chunk_id).toBe('ch_1');

    await act(async () => {
      stream.send('error', { message: 'stop' });
      stream.close();
      await tick(60);
    });
  });

  it('adopts the full QueryResponse payload from the done frame', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('token', { delta: 'Thirty days [1].' });
      stream.send('done', FULL_ENVELOPE);
      stream.close();
      await tick(90);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('complete');
    expect(assistant?.content).toBe('Thirty days [1].');
    expect(assistant?.sources).toHaveLength(1);
    expect(assistant?.sources[0]?.chunk_id).toBe('ch_1');
    expect(assistant?.verification?.status).toBe('citations_ok');

    const response = assistant?.response;
    expect(response?.source_chunks).toHaveLength(1);
    expect(response?.sources).toHaveLength(1);
    expect(response?.verification.status).toBe('citations_ok');
    expect(response?.serving).toEqual({ provider: 'openai', model: 'gpt-4.1-mini', fresh: true });
    expect(response?.serving_provider).toBe('openai');
    expect(response?.serving_model).toBe('gpt-4.1-mini');
    expect(response?.usage).toEqual({ input_tokens: 12, output_tokens: 4 });
    expect(response?.debug).toEqual({ route: 'hybrid' });
    expect(response?.provider).toBe('openai');
    expect(response?.model).toBe('gpt-4.1-mini');
    expect(response?.request_id).toBe('req_1');
    expect(response?.trace_id).toBe('trace_1');
    expect(response?.review_status.flagged_chunk_ids).toEqual(['ch_1']);
    expect(response?.timings_ms.retrieve).toBe(288);
    expect(response?.entities[0]?.name).toBe('Provider');
    expect(response?.degraded_reason).toBe('provider degraded');
  });

  it('replaces a streamed prefix with the refusal from the done frame', async () => {
    const stream = controlledStream();
    vi.stubGlobal('fetch', vi.fn(async () => stream.response));
    const refusal = {
      ...ENVELOPE,
      answer: '[CONTENT_REMOVED_DUE_TO_COMPLIANCE_POLICY]',
      refusal: true,
      answer_status: 'refused',
      verified: false,
    };

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });

    await act(async () => {
      stream.send('token', { delta: 'A clean streamed prefix that is much longer than the marker. ' });
      stream.send('token', { delta: '[CONTENT_REMOVED_DUE_TO_COMPLIANCE_POLICY]' });
      stream.send('done', refusal);
      stream.close();
      await tick(90);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.content).toBe('[CONTENT_REMOVED_DUE_TO_COMPLIANCE_POLICY]');
    expect(assistant?.refusal).toBe(true);
  });

  it('falls back to POST /v1/query when the stream transport fails', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/v1/query/stream')) {
        return new Response(JSON.stringify({ detail: 'stream backend unavailable' }), {
          status: 503,
          headers: { 'content-type': 'application/json' },
        });
      }
      return new Response(JSON.stringify(ENVELOPE), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    await act(async () => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
      await tick(120);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('complete');
    expect(assistant?.usedFallback).toBe(true);
    expect(assistant?.content).toBe('Thirty days [1].');
    expect(assistant?.sources).toHaveLength(1);
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes('/v1/query'))).toBe(true);
  });

  it('keeps the partial answer and marks the turn aborted', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        (_input: RequestInfo | URL, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () =>
              reject(new DOMException('Aborted', 'AbortError')),
            );
          }),
      ),
    );

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });
    expect(latest?.isStreaming).toBe(true);

    await act(async () => {
      latest?.abort();
      await tick(80);
    });

    expect(latest?.isStreaming).toBe(false);
    expect(latest?.messages[1]?.status).toBe('aborted');
    // The in-flight stage is marked aborted, never left active (or checked).
    expect(latest?.messages[1]?.pipeline[0]?.status).toBe('aborted');
    expect(latest?.messages[1]?.pipeline.some((stage) => stage.status === 'active')).toBe(false);
  });

  it('surfaces an error when both transport paths fail', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ detail: 'tenant suspended' }), {
          status: 403,
          headers: { 'content-type': 'application/json' },
        }),
      ),
    );

    await act(async () => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
      await tick(120);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('error');
    expect(assistant?.error).toBe('tenant suspended');
    expect(latest?.isStreaming).toBe(false);
  });

  it('marks the pipeline disconnected instead of failing Guardrails when the backend is down', async () => {
    // 502 on both the stream and the fallback query — backend up, engine down.
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ detail: 'upstream crashed' }), {
          status: 502,
          headers: { 'content-type': 'application/json' },
        }),
      ),
    );

    await act(async () => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
      await tick(120);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('error');
    // No SSE stage ever completed → this is a connectivity failure, not a
    // guardrail policy block. Guardrails must stay neutral, not red.
    const guardrail = assistant?.pipeline.find((stage) => stage.id === 'guardrail');
    expect(guardrail?.status).not.toBe('failed');
    expect(guardrail?.status).not.toBe('complete');
    // …and the error must tell the operator what to do.
    expect(assistant?.error).toContain(':8000');
  });

  it('marks the active stage failed when the stream dies mid-pipeline', async () => {
    const stream = controlledStream();
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/v1/query/stream')) return stream.response;
      return new Response(JSON.stringify({ detail: 'engine exploded' }), {
        status: 500,
        headers: { 'content-type': 'application/json' },
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    act(() => {
      latest?.submit('window?', DEFAULT_ASK_CONTROLS);
    });
    await act(async () => {
      stream.send('retrieval_complete', { detail: 'hybrid · 18', results: [CHUNK] });
      stream.close();
      await tick(120);
    });

    const assistant = latest?.messages[1];
    expect(assistant?.status).toBe('error');
    // A stage DID complete → the pipeline is real; the in-flight stage goes red.
    expect(assistant?.pipeline.find((stage) => stage.id === 'retrieval')?.status).toBe('complete');
    expect(assistant?.pipeline.find((stage) => stage.id === 'guardrail')?.status).toBe('complete');
    expect(assistant?.pipeline.find((stage) => stage.id === 'generation')?.status).toBe('failed');
  });

  it('reset clears the thread', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => controlledStream().response));
    act(() => {
      latest?.submit('q', DEFAULT_ASK_CONTROLS);
    });
    await act(async () => {
      latest?.reset();
      await tick(20);
    });
    expect(latest?.messages).toEqual([]);
    expect(latest?.isStreaming).toBe(false);
  });
});

/* -------------------------------------------------------------------------- */
/* Launchpad → thread (full AskView wiring)                                    */
/* -------------------------------------------------------------------------- */

describe('AskView integration', () => {
  it('morphs the composer into the dock, renders citations, opens the lens', async () => {
    const stream = controlledStream();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).includes('/v1/settings/llm')
          ? Response.json({
              active_provider: 'openai',
              default_model: 'gpt-4.1-mini',
              providers_configured: { openai: true },
            })
          : String(input).includes('/v1/documents')
            ? Response.json({ documents: [{ id: 'doc_9', title: 'Quarterly Handbook' }] })
            : stream.response,
      ),
    );

    const host = document.createElement('div');
    document.body.appendChild(host);
    const hostRoot = createRoot(host);

    act(() => {
      hostRoot.render(
        <AuthProvider>
          <AskView />
        </AuthProvider>,
      );
    });

    // Launchpad: composer is in the page, no thread yet.
    expect(host.querySelector('form')).not.toBeNull();
    expect(document.body.textContent).toContain('show their work');
    expect(document.body.textContent).not.toContain('re-reads');
    expect(document.body.textContent).not.toContain('Sev-1');

    // Once Vault titles load, a welcome card is derived from the corpus.
    await act(async () => {
      await tick(30);
    });
    expect(document.body.textContent).toContain('Quarterly Handbook');

    const textarea = host.querySelector('textarea');
    expect(textarea).not.toBeNull();

    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
      setter?.call(textarea, 'What is the remediation window?');
      textarea?.dispatchEvent(new Event('input', { bubbles: true }));
    });

    await act(async () => {
      host
        .querySelector('form')
        ?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await tick(40);
    });

    // The launchpad is gone and the composer now lives in the dock portal.
    expect(host.querySelector('form')).toBeNull();
    expect(document.body.querySelector('form')).not.toBeNull();

    await act(async () => {
      stream.send('retrieval_complete', { detail: 'hybrid · 18', results: [CHUNK] });
      stream.send('token', { text: 'Thirty days [1].' });
      stream.send('done', ENVELOPE);
      stream.close();
      await tick(120);
    });

    const chip = document.body.querySelector<HTMLElement>('[data-citation]');
    expect(chip).not.toBeNull();
    expect(chip?.textContent).toBe('1');
    expect(document.body.textContent).toContain('Thirty days');
    expect(document.body.textContent).toContain('Sources · 1 cited · 1 retrieved');
    expect(document.body.textContent).toContain('citations ok · format/numeric');
    // Grounded turn keeps the "Answer ready" collapsed-trace label.
    const traceBtn = [...document.body.querySelectorAll('button')].find((b) =>
      (b.textContent ?? '').includes('Answer ready'),
    );
    expect(traceBtn).not.toBeNull();

    // Clicking the inline citation opens the Evidence Lens on the Cited tab.
    await act(async () => {
      chip?.click();
      await tick(20);
    });
    const dialog = document.body.querySelector('[role="dialog"][aria-label="Sources and answer breakdown"]');
    expect(dialog).not.toBeNull();
    expect(dialog?.textContent).toContain('Sources / Answer Breakdown');
    expect(dialog?.textContent).toContain('Provider shall remediate');

    act(() => hostRoot.unmount());
    host.remove();
  });
});

/* -------------------------------------------------------------------------- */
/* Markdown + citation pipeline                                               */
/* -------------------------------------------------------------------------- */

describe('renderAnswerMarkdown', () => {
  it('turns [n] and [n, m] markers into citation buttons', () => {
    const html = renderAnswerMarkdown('Thirty days [1]. See also [2, 3].');
    const chips = [...html.matchAll(/data-citation="(\d+)"/g)].map((match) => match[1]);
    expect(chips).toEqual(['1', '2', '3']);
    expect(html).toContain('aria-label="Open evidence 1"');
  });

  it('renders markdown structure', () => {
    const html = renderAnswerMarkdown('## Heading\n\n- one\n- **two**');
    expect(html).toContain('<h2');
    expect(html).toContain('<li');
    expect(html).toContain('<strong>');
  });

  it('strips scripts, event handlers and javascript: URLs', () => {
    const html = renderAnswerMarkdown(
      '<script>alert(1)</script><img src=x onerror="alert(2)">[safe](javascript:alert(3))',
    );
    expect(html).not.toContain('<script');
    expect(html).not.toContain('onerror');
    expect(html).not.toContain('<img');
    // `javascript:` may survive as inert text, never as a live href.
    expect(html.toLowerCase()).not.toContain('href="javascript:');
    expect(html).not.toContain('<a ');
  });

  it('leaves citation markers inside code untouched', () => {
    const html = renderAnswerMarkdown('`chunk[1]` is a literal.');
    expect(html).toContain('chunk[1]');
    expect(html).not.toContain('data-citation');
  });

  it('caches parsed output', () => {
    const first = renderAnswerMarkdown('cache me [1]');
    const second = renderAnswerMarkdown('cache me [1]');
    expect(second).toBe(first);
  });
});

/* -------------------------------------------------------------------------- */
/* Components render                                                          */
/* -------------------------------------------------------------------------- */

describe('component rendering', () => {
  it('scopes the verification pill to what was actually checked', () => {
    expect(verificationPillLabel(normalizeVerification(ENVELOPE.verification))).toBe(
      'citations ok · format/numeric',
    );
    expect(
      verificationPillLabel(
        normalizeVerification({ ...ENVELOPE.verification, scope: 'llm_judgment' }),
      ),
    ).toBe('citations ok · source support, not fact-check');
  });

  it('renders the hero launchpad', () => {
    const markup = renderToStaticMarkup(
      <AuthProvider>
        <AskView />
      </AuthProvider>,
    );
    expect(markup).toContain('show their work');
    expect(markup).toContain('aria-label="Ask Meridian a question"');
    expect(markup).toContain('Fast');
    expect(markup).toContain('Corpus overview');
    expect(markup).toContain('Ask Meridian a question');
  });

  it('renders the pipeline ribbon with every stage and no duplicate stop control', () => {
    const markup = renderToStaticMarkup(
      <PipelinePulse stages={createPipeline()} streaming startedAt={Date.now() - 2400} />,
    );
    expect(markup).toContain('Guardrails');
    expect(markup).toContain('Retrieve');
    // The composer owns the single abort affordance.
    expect(markup).not.toContain('Abort');
    expect(markup).toContain('role="status"');
  });

  it('maps citation markers in an answer to source indices', () => {
    expect([...citationIndices('Thirty days [1]. Also [2,4] and [5-6].')].sort((a, b) => a - b)).toEqual(
      [1, 2, 4, 5, 6],
    );
    expect(citationIndices('no markers here').size).toBe(0);
    expect(citationIndices('[0] is not a citation').size).toBe(0);
  });

  it('highlights whole query tokens only, never substrings of other words', async () => {
    const host = document.createElement('div');
    document.body.appendChild(host);
    const hostRoot = createRoot(host);
    const source = {
      ...CHUNK,
      text: 'The stores restores stored goods daily.',
      scores: { rrf: 0.016, rerank: null },
    };

    act(() => {
      hostRoot.render(
        <EvidenceLens
          open
          onClose={() => undefined}
          tab="cited"
          onTabChange={() => undefined}
          sources={normalizeSearchResults([source])}
          verification={null}
          query="stores goods"
          answerText="Goods are stored [1]."
        />,
      );
    });

    const dialog = document.body.querySelector('[role="dialog"][aria-label="Sources and answer breakdown"]');
    const marks = [...(dialog?.querySelectorAll('mark') ?? [])].map((mark) => mark.textContent);
    expect(marks).toEqual(['stores', 'goods']);
    // Null rerank scores render no chip; the rrf bar is ceiling-normalized.
    expect(dialog?.textContent).not.toContain('rerank');
    expect(dialog?.textContent).toContain('rrf');

    act(() => hostRoot.unmount());
    host.remove();
  });

  it('portals the lens outside any transformed ancestor', async () => {
    const host = document.createElement('div');
    host.style.transform = 'translateZ(0)'; // would trap `position: fixed` if not portaled
    document.body.appendChild(host);
    const hostRoot = createRoot(host);

    act(() => {
      hostRoot.render(
        <EvidenceLens
          open
          onClose={() => undefined}
          tab="cited"
          onTabChange={() => undefined}
          sources={normalizeSearchResults([CHUNK])}
          verification={normalizeVerification(ENVELOPE.verification)}
          query="remediation window"
          highlightedChunkId="ch_1"
          flaggedChunkIds={['ch_1']}
          sampleText="answer"
        />,
      );
    });

    const dialog = document.body.querySelector('[role="dialog"][aria-label="Sources and answer breakdown"]');
    expect(dialog).not.toBeNull();
    // Portaled: the scrim/drawer lives on <body>, never inside the host.
    expect(host.contains(dialog as Node)).toBe(false);
    // scrim wrapper (fixed inset-0 z-50) is a direct child of body
    expect(dialog?.parentElement?.parentElement).toBe(document.body);
    expect(dialog?.textContent).toContain('Sources / Answer Breakdown');
    expect(dialog?.textContent).toContain('Search Inspector');
    expect(dialog?.textContent).toContain('Provider shall remediate');
    expect(dialog?.textContent).toContain('0.910');
    expect(dialog?.textContent).toContain('hybrid');
    expect(dialog?.textContent).toContain('citations ok');

    act(() => hostRoot.unmount());
    host.remove();
  });

  it('shows the subtitle only on Cited and gives the lab an idle empty state', async () => {
    const host = document.createElement('div');
    document.body.appendChild(host);
    const hostRoot = createRoot(host);

    const baseProps = {
      onClose: () => undefined,
      onTabChange: () => undefined,
      sources: normalizeSearchResults([CHUNK]),
      verification: normalizeVerification(ENVELOPE.verification),
      query: 'remediation window',
    };

    act(() => {
      hostRoot.render(
        <EvidenceLens open tab="cited" {...baseProps} />,
      );
    });
    const cited = document.body.querySelector('[role="dialog"][aria-label="Sources and answer breakdown"]');
    expect(cited?.textContent).toContain('citations ok'); // subtitle shows passage count + verdict"

    act(() => {
      hostRoot.render(
        <EvidenceLens open tab="lab" {...baseProps} />,
      );
    });
    await tick(40);
    const lab = document.body.querySelector('[role="dialog"][aria-label="Sources and answer breakdown"]');
    expect(lab?.textContent).not.toContain('citations ok');
    expect(lab?.querySelector('textarea#lab-query')).not.toBeNull();
    expect(lab?.textContent).toContain('without calling an LLM'); // idle empty state

    act(() => hostRoot.unmount());
    host.remove();
  });

  it('renders nothing when the lens is closed', async () => {
    const host = document.createElement('div');
    document.body.appendChild(host);
    const hostRoot = createRoot(host);

    act(() => {
      hostRoot.render(
        <EvidenceLens
          open={false}
          onClose={() => undefined}
          tab="cited"
          onTabChange={() => undefined}
          sources={[]}
          verification={null}
          query=""
        />,
      );
    });

    expect(document.body.querySelector('[aria-label="Evidence lens"]')).toBeNull();
    expect(host.textContent).toBe('');

    act(() => hostRoot.unmount());
    host.remove();
  });
});

/* -------------------------------------------------------------------------- */
/* Retrieval Lab params + overrides                                           */
/* -------------------------------------------------------------------------- */

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

const RETRIEVE_RESPONSE = {
  query: 'remediation window',
  top_k: 3,
  chunks: [
    {
      ...CHUNK,
      rank: 1,
      retrieval_method: 'hybrid',
      scores: { dense: 0.42, bm25: 1.17, rrf: 0.031, final: 0.91, rerank: 0.88 },
    },
  ],
  timings_ms: { total: 12 },
  params: {
    top_k: 3,
    pool: 20,
    rrf_k: 60,
    rerank: false,
    review_penalty: 0.5,
    expand_adjacent: false,
    adjacent_window: 0,
    min_dense_score: 0.2,
  },
};

describe('retrieval lab contract', () => {
  it('builds the override payload the API accepts', () => {
    expect(buildRetrievePayload('  q  ', DEFAULT_RETRIEVAL_OVERRIDES)).toEqual({
      query: 'q',
      top_k: 5,
      debug: true,
    });

    expect(
      buildRetrievePayload('q', {
        top_k: 5,
        expand: true,
        adjacent_window: 3,
        rerank: false,
      }),
    ).toEqual({
      query: 'q',
      top_k: 5,
      debug: true,
      expand: true,
      adjacent_window: 3,
      rerank: false,
    });

    // adjacent_window is invalid without expand, so it is never sent alone.
    expect(
      buildRetrievePayload('q', { top_k: 2, expand: false, adjacent_window: 4, rerank: true }),
    ).toEqual({ query: 'q', top_k: 2, debug: true, rerank: true });
  });

  it('normalizes the effective params echo and rejects wrong types', () => {
    expect(normalizeRetrievalParams(RETRIEVE_RESPONSE.params)).toEqual(
      RETRIEVE_RESPONSE.params,
    );
    expect(
      normalizeRetrievalParams({ top_k: '3', rerank: 'yes', adjacent_window: null }),
    ).toMatchObject({ top_k: 3, rerank: null, adjacent_window: null, pool: null });
    expect(normalizeRetrievalParams(undefined)).toMatchObject({ top_k: null, rerank: null });
  });

  it('runs Retrieve and renders effective params plus chunk stage scores', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(RETRIEVE_RESPONSE));
    vi.stubGlobal('fetch', fetchMock);

    const host = document.createElement('div');
    document.body.appendChild(host);
    const hostRoot = createRoot(host);

    act(() => {
      hostRoot.render(
        <EvidenceLens
          open
          onClose={() => undefined}
          tab="lab"
          onTabChange={() => undefined}
          sources={[]}
          verification={null}
          query="remediation window"
        />,
      );
    });

    const retrieveButton = () =>
      document.body.querySelector<HTMLButtonElement>('button[aria-label="Run search"]') ?? undefined;

    await act(async () => {
      retrieveButton()?.click();
      await tick(40);
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/v1/retrieve');
    expect(JSON.parse(String(init.body))).toEqual({
      query: 'remediation window',
      top_k: 5,
      debug: true,
    });

    const params = document.body.querySelector('[data-testid="retrieval-params"]');
    expect(params).not.toBeNull();
    const paramsText = params?.textContent ?? '';
    for (const label of ['top_k', 'pool', 'rrf_k', 'rerank', 'review_penalty', 'expand_adjacent', 'adjacent_window', 'min_dense_score']) {
      expect(paramsText).toContain(label);
    }
    expect(paramsText).toContain('not applied here');

    const labText = document.body.textContent ?? '';
    expect(labText).toContain('msa.pdf');
    expect(labText).toContain('hybrid');
    for (const score of ['dense', 'bm25', 'rrf', 'final']) {
      expect(labText).toContain(score);
    }

    act(() => hostRoot.unmount());
    host.remove();
  });

  it('shows the loading state then the backend error detail', async () => {
    let rejectRequest: ((reason: unknown) => void) | null = null;
    const pending = new Promise<Response>((_resolve, reject) => {
      rejectRequest = reject;
    });
    vi.stubGlobal('fetch', vi.fn(() => pending));

    const host = document.createElement('div');
    document.body.appendChild(host);
    const hostRoot = createRoot(host);

    act(() => {
      hostRoot.render(
        <EvidenceLens
          open
          onClose={() => undefined}
          tab="lab"
          onTabChange={() => undefined}
          sources={[]}
          verification={null}
          query="remediation window"
        />,
      );
    });

    const retrieveButton = () =>
      document.body.querySelector<HTMLButtonElement>('button[aria-label="Run search"]') ?? undefined;

    await act(async () => {
      retrieveButton()?.click();
      await tick(10);
    });
    expect(retrieveButton()?.disabled).toBe(true);

    await act(async () => {
      rejectRequest?.(new Error('socket hang up'));
      await tick(40);
    });

    expect(document.body.textContent).toContain('Network request failed: socket hang up');
    expect(retrieveButton()?.disabled).toBe(false);

    act(() => hostRoot.unmount());
    host.remove();
  });
});

describe('AskView refusal/warnings polish', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('shows refusal badge, cited-vs-retrieved counts, warnings, and one cycle label', async () => {
    const stream = controlledStream();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) =>
        String(input).includes('/v1/settings/llm')
          ? Response.json({
              active_provider: 'openai',
              default_model: 'gpt-4.1-mini',
              providers_configured: { openai: true },
            })
          : String(input).includes('/v1/documents')
            ? Response.json({ documents: [] })
            : stream.response,
      ),
    );

    const host = document.createElement('div');
    document.body.appendChild(host);
    const hostRoot = createRoot(host);

    act(() => {
      hostRoot.render(
        <AuthProvider>
          <AskView />
        </AuthProvider>,
      );
    });

    const textarea = host.querySelector('textarea');
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
      setter?.call(textarea, 'What is missing?');
      textarea?.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      host
        .querySelector('form')
        ?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await tick(40);
    });

    const refusalEnvelope = {
      ...ENVELOPE,
      answer: 'I cannot answer from the available context.',
      answer_status: 'refused',
      refusal: false,
      verified: false,
      cycle_count: 3,
      source_chunks: [CHUNK, { ...CHUNK, chunk_id: 'chunk_2', id: 'chunk_2', source_id: 'src_2' }],
      degraded_reason: 'retrieval degraded',
      retry_warnings: ['rate limited', 'timeout'],
      verification: { status: 'unchecked', passed: false, scope: 'unchecked', checks: [] },
    };

    await act(async () => {
      stream.send('retrieval_complete', { detail: 'hybrid · 2', results: refusalEnvelope.source_chunks });
      stream.send('token', { text: 'I cannot answer from the available context.' });
      stream.send('done', refusalEnvelope);
      stream.close();
      await tick(120);
    });

    const text = document.body.textContent ?? '';
    expect(text).toContain('Refused');
    expect(text).not.toContain('Not checked');
    expect(text).toContain('Sources · 0 cited · 2 retrieved');
    expect(text).toContain('retrieval degraded');
    expect(text).toContain('Retry warning: rate limited');
    expect(text).toContain('Retry warning: timeout');
    // Single cycle label (answer card meta) — no duplicate badge.
    expect(text.match(/3 search passes/g)?.length ?? 0).toBe(1);

    act(() => hostRoot.unmount());
    host.remove();
  });
});
