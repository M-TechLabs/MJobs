/*
 * Short-height mobile shell focus guard.
 *
 * The compact sticky header and fixed bottom navigation leave a usable band
 * for keyboard focus. Browser focus scrolling can leave an already-visible
 * target behind the sticky header (for example a file input reached in
 * reverse Tab order), so nudge the window only when the focused target's
 * real focus ring overlaps the compact chrome. Limited to short-height mobile
 * layouts; never changes layout, focus order, or the target element.
 */
const SHORT_HEIGHT_MOBILE = '(max-width: 780px) and (max-height: 480px)';

function clearShortHeightFocus(target: EventTarget | null) {
  if (!(target instanceof HTMLElement)) return;
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
  if (!window.matchMedia(SHORT_HEIGHT_MOBILE).matches) return;
  if (!target.closest('main#main-content')) return;
  if (target.closest('.app-topbar, .mobile-bottom-nav, .skip-link, dialog')) return;
  if (!target.matches(':focus-visible')) return;

  const header = document.querySelector('.app-topbar');
  const headerStyle = header ? getComputedStyle(header) : null;
  const headerBottom = header && headerStyle && (headerStyle.position === 'sticky' || headerStyle.position === 'fixed')
    ? Math.max(0, header.getBoundingClientRect().bottom)
    : 0;
  const nav = document.querySelector('.mobile-bottom-nav');
  const navStyle = nav ? getComputedStyle(nav) : null;
  const navVisible = !!nav && !!navStyle && navStyle.display !== 'none' && nav.getBoundingClientRect().height > 0;
  const navTop = navVisible && nav ? nav.getBoundingClientRect().top : window.innerHeight;

  const style = getComputedStyle(target);
  const outlineWidth = Number.parseFloat(style.outlineWidth) || 0;
  const outlineOffset = Number.parseFloat(style.outlineOffset) || 0;
  const overhang = style.outlineStyle === 'none' ? 0 : outlineWidth + Math.max(0, outlineOffset);
  const rect = target.getBoundingClientRect();
  const ringTop = rect.top - overhang;
  const ringBottom = rect.bottom + overhang;
  const margin = 8;
  const minTop = headerBottom > 0 ? headerBottom + margin : margin;
  const maxBottom = Math.min(window.innerHeight, navTop) - margin;
  const ringHeight = ringBottom - ringTop;
  let delta = 0;
  if (ringHeight <= maxBottom - minTop) {
    if (ringTop < minTop) delta = ringTop - minTop;
    else if (ringBottom > maxBottom) delta = ringBottom - maxBottom;
  } else if (ringTop < minTop) {
    delta = ringTop - minTop;
  }
  if (Math.abs(delta) > 0.5 && typeof window.scrollBy === 'function') {
    window.scrollBy(0, delta);
  }
}

if (typeof window !== 'undefined' && typeof document !== 'undefined') {
  document.addEventListener('focusin', event => {
    clearShortHeightFocus(event.target);
  });
}
