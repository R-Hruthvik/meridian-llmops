/**
 * Lane 4 — Evidence Lens polish contract tests.
 */
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it } from 'vitest';

import EvidenceLens, { sanitizeHeading } from '../src/features/ask/EvidenceLens';
import type { SearchResult, VerificationSummary } from '../src/core/types';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const BASE_CHUNK: SearchResult = {
  chunk_id: 'doc-0c943b0e0d8d-c0003',
  document_id: 'doc-0c943b0e0d8d',
  text: 'Meridian stores evidence for grounded answers. '.repeat(20),
  score: 0.031,
  retrieval_method: 'rrf',
  metadata: {},
  rank: 1,
  filename: 'notes.md',
  title: 'Notes',
  page_start: 2,
  heading_path: '5\\. Setup [¶](https://example.com/docs#setup)',
  scores: { rrf: 0.031, dense_rank: 8, bm25_rank: 1 },
  chunk_index: 3,
};

const UNCHECKED: VerificationSummary = {
  status: 'unchecked',
  scope: 'unchecked',
  invalid_citations: [],
  uncited_claims: [],
  numeric_mismatches: [],
  unsupported_claims: [],
  contradictions: [],
  details: null,
};

describe('EvidenceLens polish', () => {
  let container: HTMLDivElement;
  let root: Root;

  afterEach(async () => {
    await act(async () => {
      root?.unmount();
    });
    container?.remove();
    document.body.innerHTML = '';
  });

  async function mount(overrides: Partial<Parameters<typeof EvidenceLens>[0]> = {}) {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () => {
      root.render(
        <EvidenceLens
          open
          onClose={() => {}}
          tab="cited"
          onTabChange={() => {}}
          sources={[BASE_CHUNK]}
          verification={UNCHECKED}
          query="setup"
          answerText="No answer."
          sampleText=""
          {...overrides}
        />,
      );
    });
    // allow effects (portal mount) to settle
    await act(async () => {});
  }

  it('sanitizes leaked markdown/anchors in headings', () => {
    expect(sanitizeHeading('5\\. Setup [¶](https://example.com/docs#setup)')).toBe('5. Setup');
    expect(sanitizeHeading('See [Docs](https://example.com/a) now')).toBe('See Docs now');
  });

  it('renders a single normalized RRF score bar with max label', async () => {
    await mount();
    const text = document.body.textContent ?? '';
    const rrfBars = text.match(/rrf 0\.031 \/ 0\.033 max/g) ?? [];
    expect(rrfBars).toHaveLength(1);
    expect(text).not.toContain('0.031 / 1.0');
  });

  it('formats rank telemetry as human labels and omits duplicate doc_id', async () => {
    await mount();
    const text = document.body.textContent ?? '';
    expect(text).toContain('Dense rank');
    expect(text).toContain('#8');
    expect(text).toContain('BM25 rank');
    expect(text).toContain('#1');
    expect(text).not.toContain('dense_rank');
    expect(text).not.toContain('bm25_rank');
    expect(text).not.toContain('8.000');
    // chunk_id shown, doc_id not repeated as a separate footer token
    expect(text).toContain('doc-0c943b0e0d8d-c0003');
    // the footer used to show "· doc-0c943b0e0d8d" after chunk id; ensure that exact pair is gone
    expect(text).not.toMatch(/doc-0c943b0e0d8d-c0003\s*·\s*doc-0c943b0e0d8d\b/);
    // heading sanitized
    expect(text).toContain('5. Setup');
    expect(text).not.toContain('[¶]');
  });

  it('shows a non-repetitive unchecked banner and no "yet" copy', async () => {
    await mount({ sources: [BASE_CHUNK], answerText: 'No citation markers here.' });
    const text = document.body.textContent ?? '';
    const notChecked = text.match(/not checked/gi) ?? [];
    expect(notChecked).toHaveLength(0);
    expect(text).toContain('Not verified');
    expect(text).toMatch(/skipped on refusal|verification skipped/);
    expect(text).toContain('No citation markers in this response.');
    expect(text).not.toContain('yet');
  });

  it('mutes uncited chunks on refusal/unchecked turns', async () => {
    await mount({
      sources: [BASE_CHUNK],
      answerText: 'Refusal with no citations.',
      verification: UNCHECKED,
    });
    // muted bar uses neutral fill class, not accent gradient
    const bars = Array.from(document.body.querySelectorAll('[class*="bg-ink/35"]'));
    expect(bars.length).toBeGreaterThan(0);
    const accentBars = Array.from(document.body.querySelectorAll('[class*="from-accent/70"]'));
    expect(accentBars.length).toBe(0);
  });

  it('renders Close (esc) as a real button that calls onClose', async () => {
    let closed = 0;
    await mount({
      sources: [],
      verification: null,
      onClose: () => {
        closed += 1;
      },
    });
    const buttons = Array.from(document.body.querySelectorAll('button'));
    const closeBtn = buttons.find(
      (b) => /close/i.test(b.textContent ?? '') && /esc/i.test(b.textContent ?? ''),
    );
    expect(closeBtn).toBeTruthy();
    expect(closeBtn?.getAttribute('type')).toBe('button');

    await act(async () => {
      closeBtn?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    expect(closed).toBeGreaterThan(0);
  });
});
