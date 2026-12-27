import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { App } from '../src/App';
import { SideDrawer } from '../src/components/ui/SideDrawer';
import { AmbientBackdrop, StudioShell } from '../src/components/shell/StudioShell';

/* -------------------------------------------------------------------------- */
/* Mocks                                                                      */
/* -------------------------------------------------------------------------- */

vi.mock('../src/core/auth', () => ({
  useAuth: () => ({
    theme: 'light',
    toggleTheme: vi.fn(),
    tenantId: 'acme',
    setTenantId: vi.fn(),
    apiKey: null,
    setApiKey: vi.fn(),
  }),
}));

vi.mock('../src/core/api', () => ({
  apiFetch: vi.fn(async () => ({ status: 'ok' })),
  ApiError: class ApiError extends Error {
    status: number;
    detailMessage?: string;
    constructor(status: number, message: string, detailMessage?: string) {
      super(message);
      this.status = status;
      this.detailMessage = detailMessage;
    }
  },
}));

// Keep App test light: stub feature views so we only exercise shell wiring.
// Ask stub portals a drawer to <body> and listens for Escape / meridian:navigate, like real EvidenceLens.
vi.mock('../src/features/ask/AskView', async () => {
  const React = await import('react');
  const { createPortal } = await import('react-dom');
  return {
    default: function AskStub() {
      const [open, setOpen] = React.useState(false);
      React.useEffect(() => {
        if (!open) return;
        const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
        const onNavigate = () => setOpen(false);
        window.addEventListener('keydown', onKey);
        window.addEventListener('meridian:navigate', onNavigate);
        return () => {
          window.removeEventListener('keydown', onKey);
          window.removeEventListener('meridian:navigate', onNavigate);
        };
      }, [open]);
      return React.createElement('div', null,
        React.createElement('p', null, 'Ask stub'),
        React.createElement('button', { type: 'button', onClick: () => setOpen(true) }, 'Open ask drawer'),
        open ? createPortal(
          React.createElement('div', { className: 'fixed inset-0 z-50' },
            React.createElement('div', { 'aria-hidden': 'true', 'data-testid': 'ask-drawer-backdrop', onClick: () => setOpen(false), className: 'absolute inset-0' }),
            React.createElement('aside', { role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Evidence lens', className: 'drawer-panel absolute inset-y-0 right-0 flex w-full max-w-[560px] flex-col' },
              React.createElement('button', { type: 'button', onClick: () => setOpen(false) }, 'Close ask drawer'),
              React.createElement('p', null, 'Ask drawer body'),
            ),
          ),
          document.body,
        ) : null,
      );
    },
  };
});
vi.mock('../src/features/vault/VaultView', () => ({ default: () => <div>Vault stub</div> }));
vi.mock('../src/features/ops/OpsView', () => ({ default: () => <div>Ops stub</div> }));
vi.mock('../src/features/settings/SettingsView', () => ({ default: () => <div>Settings stub</div> }));

afterEach(() => {
  document.body.style.overflow = '';
  document.body.removeAttribute('data-meridian-view');
  window.history.replaceState(null, '', '#/ask');
});

describe('AmbientBackdrop', () => {
  it('renders a clean backdrop with no aurora/grid slop', () => {
    const { container } = render(<AmbientBackdrop />);
    expect(container.querySelector('.studio-backdrop')).toBeTruthy();
    expect(container.querySelector('.studio-backdrop__grid')).toBeNull();
    expect(container.querySelector('.animate-drift-a')).toBeNull();
    expect(container.querySelector('.animate-drift-b')).toBeNull();
  });
});

describe('StudioShell', () => {
  it('exposes scroll-clearance main container and labeled icon controls', async () => {
    render(
      <StudioShell activeView="ask" onNavigate={() => {}}>
        <div>content</div>
      </StudioShell>,
    );

    const main = document.getElementById('meridian-main');
    expect(main).toBeTruthy();
    expect(main?.className).toContain('pb-[var(--dock-clearance)]');

    // Theme toggle has descriptive aria-label.
    expect(screen.getByRole('button', { name: /switch to dark theme/i })).toBeTruthy();
    // Palette trigger has aria-label even when text is visually hidden on mobile.
    expect(screen.getByRole('button', { name: /open command palette/i })).toBeTruthy();
  });
});

describe('SideDrawer (reusable modal contract)', () => {
  function Harness() {
    const [open, setOpen] = useState(false);
    return (
      <div>
        <button type="button" onClick={() => setOpen(true)}>Open drawer</button>
        <SideDrawer open={open} onClose={() => setOpen(false)} title="Test drawer" kicker="Evidence">
          <button type="button">inside action</button>
          <a href="#x">inside link</a>
        </SideDrawer>
      </div>
    );
  }

  it('locks body scroll, sets dialog semantics, closes on backdrop/Escape, traps focus, restores focus', async () => {
    render(<Harness />);
    const trigger = screen.getByRole('button', { name: 'Open drawer' });
    trigger.focus();
    fireEvent.click(trigger);

    const dialog = await screen.findByRole('dialog', { name: 'Test drawer' });
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    expect(dialog.getAttribute('aria-labelledby')).toBeTruthy();
    expect(dialog.className).toContain('drawer-panel');

    // Body scroll locked while open.
    expect(document.body.style.overflow).toBe('hidden');

    // Focus moves inside drawer.
    await waitFor(() => {
      expect(dialog.contains(document.activeElement)).toBe(true);
    });

    // Tab trap cycles.
    const closeBtn = screen.getByRole('button', { name: 'Close drawer' });
    const link = screen.getByRole('link', { name: 'inside link' });
    link.focus();
    fireEvent.keyDown(window, { key: 'Tab' });
    expect(document.activeElement).toBe(closeBtn);
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(link);

    // Escape closes.
    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Test drawer' })).toBeNull();
    });
    expect(document.body.style.overflow).toBe('');
    // Focus returns to trigger.
    expect(document.activeElement).toBe(trigger);
  });

  it('closes on backdrop click', async () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: 'Open drawer' }));
    await screen.findByRole('dialog', { name: 'Test drawer' });
    fireEvent.click(screen.getByTestId('side-drawer-backdrop'));
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Test drawer' })).toBeNull();
    });
  });

  it('closes on meridian:navigate event', async () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: 'Open drawer' }));
    await screen.findByRole('dialog', { name: 'Test drawer' });
    act(() => {
      window.dispatchEvent(new CustomEvent('meridian:navigate', { detail: { view: 'ops' } }));
    });
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Test drawer' })).toBeNull();
    });
  });
});

describe('App navigation drawer isolation', () => {
  it('closes an open Ask drawer when navigating to Ops/Vault/Settings', async () => {
    render(<App />);

    // Open the stubbed Ask drawer (simulates Evidence Lens being open).
    fireEvent.click(screen.getByRole('button', { name: 'Open ask drawer' }));
    expect(await screen.findByRole('dialog', { name: 'Evidence lens' })).toBeTruthy();

    // Navigate to Ops via dock.
    fireEvent.click(screen.getByRole('button', { name: 'System' }));

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Evidence lens' })).toBeNull();
    });
    expect(await screen.findByText('Ops stub')).toBeTruthy();
  });
});

describe('App hash routing (#47)', () => {
  afterEach(() => {
    window.history.replaceState(null, '', '#/ask');
  });

  it('deep-links to the view in the hash and pushes history on navigate', async () => {
    window.history.replaceState(null, '', '#/ops');
    render(<App />);

    expect(await screen.findByText('Ops stub')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Settings' }));
    await waitFor(() => expect(window.location.hash).toBe('#/settings'));

    // Back button: hashchange restores the previous view.
    window.history.replaceState(null, '', '#/ops');
    window.dispatchEvent(new HashChangeEvent('hashchange'));
    await waitFor(() => expect(screen.getByText('Ops stub')).toBeTruthy());
  });
});
