import React, { useEffect, useId, useRef, useState } from 'react';
import { Icon } from './icons';
import './applications-screen.css';

export const APPLICATION_EXTERNAL_DISCLOSURE_ID = 'application-external-form';
export const APPLICATION_PREPARATION_DISCLOSURE_ID = 'application-advanced-preparation';

export function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/**
 * Focuses the external application form on demand. The caller opens the
 * disclosure first so the input is visible; scrolling honors reduced motion.
 */
export function focusApplicationExternalForm(
  target: HTMLElement | null | undefined,
): boolean {
  if (!target) return false;
  const behavior: ScrollBehavior = prefersReducedMotion() ? 'auto' : 'smooth';
  if (typeof target.scrollIntoView === 'function') {
    target.scrollIntoView({ behavior, block: 'center' });
  }
  if (typeof target.focus === 'function') {
    target.focus({ preventScroll: true });
  }
  return true;
}

export type ApplicationDisclosureProps = {
  id: string;
  title: string;
  hint?: string;
  defaultOpen?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  focusOnOpenRef?: React.RefObject<HTMLElement | null>;
  headingLevel?: 2 | 3;
  className?: string;
  children: React.ReactNode;
};

/**
 * Applications-owned progressive-disclosure container. Uses a native button
 * trigger (aria-expanded/aria-controls) and keeps children mounted while
 * closed so existing fetch, readback and confirmation contracts are unchanged.
 */
export function ApplicationDisclosure({
  id,
  title,
  hint,
  defaultOpen = false,
  open: controlledOpen,
  onOpenChange,
  focusOnOpenRef,
  headingLevel = 2,
  className = '',
  children,
}: ApplicationDisclosureProps) {
  const generatedId = useId();
  const resolvedId = id || `application-disclosure-${generatedId}`;
  const triggerId = `${resolvedId}-trigger`;
  const panelId = `${resolvedId}-panel`;
  const hintId = hint ? `${resolvedId}-hint` : undefined;
  const [uncontrolledOpen, setUncontrolledOpen] = useState(defaultOpen);
  const isControlled = controlledOpen !== undefined;
  const expanded = isControlled ? controlledOpen : uncontrolledOpen;
  const previousOpen = useRef(expanded);

  useEffect(() => {
    if (expanded && !previousOpen.current && focusOnOpenRef?.current) {
      focusApplicationExternalForm(focusOnOpenRef.current);
    }
    previousOpen.current = expanded;
  }, [expanded, focusOnOpenRef]);

  function toggle() {
    const next = !expanded;
    if (!isControlled) setUncontrolledOpen(next);
    onOpenChange?.(next);
  }

  const Heading = headingLevel === 3 ? 'h3' : 'h2';
  return (
    <section
      className={`app-disclosure${expanded ? ' is-open' : ''}${className ? ` ${className}` : ''}`}
      data-application-disclosure={resolvedId}
    >
      <Heading className="app-disclosure-heading">
        <button
          type="button"
          id={triggerId}
          className="app-disclosure-trigger"
          aria-expanded={expanded}
          aria-controls={panelId}
          aria-describedby={hintId}
          onClick={toggle}
        >
          <span className="app-disclosure-title">{title}</span>
          <Icon name="chevron" size={16} className="app-disclosure-chevron" />
        </button>
      </Heading>
      {hint && <p id={hintId} className="app-disclosure-hint">{hint}</p>}
      <div
        id={panelId}
        className="app-disclosure-panel"
        role="region"
        aria-labelledby={triggerId}
        hidden={!expanded}
      >
        {children}
      </div>
    </section>
  );
}
