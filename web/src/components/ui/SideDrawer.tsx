/**
 * Meridian — reusable side drawer (modal).
 *
 * Guarantees (Lane 2 shell contract):
 *   - Body scroll lock while open; restored on close/unmount.
 *   - Backdrop click closes.
 *   - Escape closes.
 *   - role="dialog", aria-modal="true", aria-labelledby.
 *   - Focus trapped (Tab/Shift+Tab cycle inside).
 *   - Focus returns to the trigger on close.
 *   - Width clamped: min(560px, 92vw), 100vw <= 640px (.drawer-panel).
 *   - Closes on `meridian:navigate` (route/view switch).
 *
 * Consumers (Ask/Vault/Ops/Settings lanes) can render content inside.
 */
import {
  useCallback,
  useEffect,
  useId,
  useRef,
  type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';

export interface SideDrawerProps {
  open: boolean;
  onClose: () => void;
  /** Visible title; wired to aria-labelledby. */
  title: string;
  /** Accessible label for the dialog (defaults to title). */
  ariaLabel?: string;
  children: ReactNode;
  /** Optional header kicker (small label above title). */
  kicker?: ReactNode;
  /** Optional footer content. */
  footer?: ReactNode;
  /** Test id for the drawer root. */
  'data-testid'?: string;
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function getFocusable(root: HTMLElement | null): HTMLElement[] {
  if (!root) return [];
  return Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
    (el) => !el.hasAttribute('disabled') && el.getAttribute('aria-hidden') !== 'true',
  );
}

/** Hook: lock body scroll while `locked` is true. Safe for nested/stacked use. */
export function useBodyScrollLock(locked: boolean): void {
  useEffect(() => {
    if (!locked || typeof document === 'undefined') return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = prev;
    };
  }, [locked]);
}

/**
 * Hook: close on Escape + trap Tab focus inside `containerRef` while active.
 * Returns a keydown handler you may also attach to the container.
 */
export function useModalA11y({
  open,
  onClose,
  containerRef,
  initialFocusRef,
}: {
  open: boolean;
  onClose: () => void;
  containerRef: React.RefObject<HTMLElement | null>;
  initialFocusRef?: React.RefObject<HTMLElement | null>;
}) {
  const triggerRef = useRef<HTMLElement | null>(null);

  // Capture trigger and restore focus on close.
  useEffect(() => {
    if (open) {
      triggerRef.current =
        document.activeElement instanceof HTMLElement ? document.activeElement : null;
      const t = window.setTimeout(() => {
        const target = initialFocusRef?.current ?? getFocusable(containerRef.current)[0] ?? containerRef.current;
        target?.focus?.();
      }, 30);
      return () => window.clearTimeout(t);
    }
    const trigger = triggerRef.current;
    triggerRef.current = null;
    if (trigger && document.contains(trigger)) {
      trigger.focus();
    }
    return undefined;
  }, [open, containerRef, initialFocusRef]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        onClose();
        return;
      }
      if (event.key !== 'Tab') return;
      const focusable = getFocusable(containerRef.current);
      if (focusable.length === 0) {
        event.preventDefault();
        (containerRef.current as HTMLElement | null)?.focus?.();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement as HTMLElement | null;
      if (event.shiftKey) {
        if (active === first || !containerRef.current?.contains(active)) {
          event.preventDefault();
          last.focus();
        }
      } else if (active === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onClose, containerRef]);
}

/** Hook: close drawer on top-level view navigation. */
export function useCloseOnNavigate(open: boolean, onClose: () => void): void {
  useEffect(() => {
    if (!open) return;
    const handler = () => onClose();
    window.addEventListener('meridian:navigate', handler as EventListener);
    return () => window.removeEventListener('meridian:navigate', handler as EventListener);
  }, [open, onClose]);
}

export function SideDrawer({
  open,
  onClose,
  title,
  ariaLabel,
  children,
  kicker,
  footer,
  'data-testid': testId = 'side-drawer',
}: SideDrawerProps) {
  const titleId = useId();
  const panelRef = useRef<HTMLElement | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);

  useBodyScrollLock(open);
  useModalA11y({ open, onClose, containerRef: panelRef, initialFocusRef: closeRef });
  useCloseOnNavigate(open, onClose);

  const handleBackdrop = useCallback(() => onClose(), [onClose]);

  if (typeof document === 'undefined' || !open) return null;

  return createPortal(
    <div className="fixed inset-0 z-50" data-testid={testId}>
      <div
        aria-hidden="true"
        data-testid="side-drawer-backdrop"
        onClick={handleBackdrop}
        className="absolute inset-0 bg-ink/25 backdrop-blur-[2px] dark:bg-black/60"
      />
      <aside
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label={ariaLabel ?? title}
        aria-labelledby={titleId}
        tabIndex={-1}
        className="drawer-panel absolute inset-y-0 right-0 flex w-full max-w-[560px] flex-col border-l border-hairline bg-elevated/95 shadow-palette backdrop-blur-2xl"
      >
        <header className="flex items-start justify-between gap-3 border-b border-hairline px-4 py-3">
          <div className="min-w-0">
            {kicker ? (
              <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-ink-faint">
                {kicker}
              </p>
            ) : null}
            <h2 id={titleId} className="truncate text-[15px] font-semibold tracking-[-0.02em] text-ink">
              {title}
            </h2>
          </div>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            aria-label="Close drawer"
            data-testid="side-drawer-close"
            className="grid h-7 w-7 shrink-0 place-items-center rounded-pill border border-hairline bg-elevated text-ink-muted transition-colors hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40"
          >
            <span aria-hidden="true" className="text-sm leading-none">×</span>
          </button>
        </header>
        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4">{children}</div>
        {footer ? <footer className="border-t border-hairline px-4 py-3">{footer}</footer> : null}
      </aside>
    </div>,
    document.body,
  );
}

export default SideDrawer;
