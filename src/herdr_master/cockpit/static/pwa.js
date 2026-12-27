if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {
    // The cockpit remains usable when registration is unavailable.
  });
}

(() => {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  const root = document.documentElement;
  if (!root || !root.style) return;

  let lastHeight = 0;
  let settleTimers = [];

  function readViewportHeight() {
    const vv = window.visualViewport;
    const innerHeight = Number(window.innerHeight) || 0;
    const vvHeight = vv && Number.isFinite(vv.height) && vv.height > 0 ? vv.height : 0;
    const scale = vv && Number.isFinite(vv.scale) && vv.scale > 0 ? vv.scale : 1;
    if (vvHeight > 0 && scale <= 1.05) {
      return innerHeight > 0 ? Math.min(vvHeight, innerHeight) : vvHeight;
    }
    if (innerHeight > 0) return innerHeight;
    if (vvHeight > 0) return vvHeight * scale;
    return Number(root.clientHeight) || 0;
  }

  function applyViewportHeight() {
    const height = Math.floor(readViewportHeight());
    if (!Number.isFinite(height) || height <= 0 || height === lastHeight) return;
    lastHeight = height;
    root.style.setProperty('--app-height', `${height}px`);
  }

  function scheduleViewportSync() {
    applyViewportHeight();
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(applyViewportHeight);
    }
    for (const id of settleTimers) clearTimeout(id);
    settleTimers = [100, 350].map((delay) => setTimeout(applyViewportHeight, delay));
  }

  scheduleViewportSync();
  document.addEventListener('DOMContentLoaded', scheduleViewportSync);
  window.addEventListener('load', scheduleViewportSync);
  window.addEventListener('pageshow', scheduleViewportSync);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'hidden') scheduleViewportSync();
  });
  window.addEventListener('orientationchange', scheduleViewportSync);
  window.addEventListener('resize', applyViewportHeight);

  if (window.visualViewport && typeof window.visualViewport.addEventListener === 'function') {
    window.visualViewport.addEventListener('resize', applyViewportHeight);
    window.visualViewport.addEventListener('scroll', applyViewportHeight);
  }

  if (typeof ResizeObserver === 'function') {
    try {
      new ResizeObserver(applyViewportHeight).observe(root);
    } catch {
      // Ignore environments where ResizeObserver cannot observe documentElement.
    }
  }
})();
