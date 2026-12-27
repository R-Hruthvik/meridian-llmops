/**
 * Meridian — root application.
 *
 * Assembly rules:
 *   • `AskView` is eager — it is the first paint and must never wait on a chunk.
 *   • `Vault`, `Ops` and `Settings` are `React.lazy` route modules behind one
 *     `Suspense` boundary with a shape-matched skeleton.
 *   • View switches are not animated: navigation is high-frequency and a
 *     faded/blurred mount left whole views unreadable for a beat.
 *   • `Ask` stays mounted across navigation. The conversation and any in-flight
 *     stream live in `AskView`'s component state, so unmounting it would wipe
 *     the thread and abort the answer. Ask renders directly in the document
 *     from the first paint (no detached portal host to race with); a `hidden`
 *     wrapper parks it while another view is active.
 *   • `MotionConfig reducedMotion="user"` makes framer-motion honour the OS
 *     `prefers-reduced-motion` setting for every JS-driven animation.
 *
 * The provider (auth + theme + tenancy) lives one level up in `main.tsx`, so this
 * component is always mounted under `<AuthProvider>`.
 */
import { MotionConfig } from 'framer-motion';
import { Suspense, lazy, useCallback, useEffect, useRef, useState, type ComponentType } from 'react';

import { StudioShell, type NavView } from './components/shell/StudioShell';
import AskView from './features/ask/AskView';

/* -------------------------------------------------------------------------- */
/* Route modules                                                              */
/* -------------------------------------------------------------------------- */

const VaultView = lazy(() => import('./features/vault/VaultView'));
const OpsView = lazy(() => import('./features/ops/OpsView'));
const SettingsView = lazy(() => import('./features/settings/SettingsView'));

const VIEWS: Record<NavView, ComponentType> = {
  ask: AskView,
  vault: VaultView,
  ops: OpsView,
  settings: SettingsView,
};

const VIEW_LABELS: Record<NavView, string> = {
  ask: 'Ask workspace',
  vault: 'Knowledge vault',
  ops: 'Operations',
  settings: 'Gateway settings',
};

const NAV_VIEWS: readonly NavView[] = ['ask', 'vault', 'ops', 'settings'];

/** Parse `#/<view>` (optional trailing segments ignored); default `ask`. */
export function viewFromHash(hash: string = window.location.hash): NavView {
  const segment = hash.replace(/^#\/?/, '').split('/')[0];
  return (NAV_VIEWS as readonly string[]).includes(segment) ? (segment as NavView) : 'ask';
}

/* -------------------------------------------------------------------------- */
/* Suspense fallback                                                          */
/* -------------------------------------------------------------------------- */

/** Keeps the page frame stable while a lazy route module resolves. */
function ViewFallback({ label }: { label: string }) {
  return (
    <div className="flex flex-col gap-3.5" aria-busy="true">
      <div className="flex flex-col gap-1.5">
        <div className="h-2.5 w-40 animate-pulse rounded-pill bg-subtle/80" />
        <div className="h-7 w-56 animate-pulse rounded-md bg-subtle " />
        <div className="h-3 w-full max-w-xl animate-pulse rounded-pill bg-subtle/70" />
      </div>

      <div className="grid gap-2.5 sm:grid-cols-2 xl:grid-cols-4">
        {[0, 1, 2, 3].map((key) => (
          <div
            key={key}
            className="h-[104px] animate-pulse rounded-lg border border-hairline bg-subtle/50"
          />
        ))}
      </div>

      <div className="h-[180px] animate-pulse rounded-lg border border-hairline bg-subtle/40" />
      <span className="sr-only">Loading {label}…</span>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* App                                                                        */
/* -------------------------------------------------------------------------- */

export function App() {
  const [activeView, setActiveView] = useState<NavView>(() => viewFromHash());
  const ActiveView = VIEWS[activeView];
  const firstViewRef = useRef(true);

  /* URL is the source of truth for section: back/forward and deep links. */
  useEffect(() => {
    const onHashChange = () => setActiveView(viewFromHash());
    window.addEventListener('hashchange', onHashChange);
    if (!window.location.hash) {
      window.history.replaceState(null, '', `#/${viewFromHash()}`);
    }
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const navigate = useCallback((view: NavView) => {
    setActiveView(view);
    if (viewFromHash() !== view) {
      window.history.pushState(null, '', `#/${view}`);
    }
  }, []);

  const openSettings = useCallback(() => navigate('settings'), [navigate]);

  /* Ask stays mounted (state + stream survive navigation) but renders
     directly in the document, so the welcome hero is part of the first paint —
     there is no detached portal surface whose imperative attach could race
     the initial render and leave a blank viewport. The wrapper is `hidden`
     while another view is active, which also drops it from the tab order. */

  /* The thread composer is portalled to <body>, outside this wrapper, so the
     shell hides it with `body[data-meridian-view]` when Ask is not active. */
  useEffect(() => {
    document.body.dataset.meridianView = activeView;
    document.title = `${VIEW_LABELS[activeView]} · Meridian`;
    // P0: Ask stays mounted and its Evidence Lens is portaled to <body>, so it
    // would otherwise float over Ops/Vault/Settings after a tab switch. Close
    // any open drawer/modal on navigation via the registered event, not a
    // synthetic Escape key that also hits unrelated global listeners.
    window.dispatchEvent(new CustomEvent('meridian:navigate', { detail: { view: activeView } }));
    if (firstViewRef.current) {
      firstViewRef.current = false;
    } else {
      document.getElementById('meridian-main')?.focus();
    }
    // Defensive: if a drawer was force-hidden, never leave body scroll locked.
    // Real open modals will re-assert overflow on their own next render.
    requestAnimationFrame(() => {
      const hasOpenDialog = document.querySelector('[role="dialog"][aria-modal="true"]');
      if (!hasOpenDialog) document.body.style.overflow = '';
    });
  }, [activeView]);

  return (
    <MotionConfig reducedMotion="user">
      <StudioShell activeView={activeView} onNavigate={navigate}>
        <div data-view="ask" hidden={activeView !== 'ask'} className={activeView === 'ask' ? undefined : 'hidden'}>
          <AskView onOpenSettings={openSettings} />
        </div>
        {activeView !== 'ask' ? (
          <div data-view={activeView}>
            <Suspense fallback={<ViewFallback label={VIEW_LABELS[activeView]} />}>
              <ActiveView />
            </Suspense>
          </div>
        ) : null}
      </StudioShell>
    </MotionConfig>
  );
}

export default App;
