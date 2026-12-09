// Installed in an isolated crawl page before its application scripts run.
(() => {
  const links = new Map();
  let probing = false;
  let activeLabel = "";
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
  const navSelector = 'nav, header, [role="navigation"], [role="menu"], [class*="category"], [class*="breadcrumb"]';
  const cards = [
    '[role="link"]', '.category-card', '.category-item', '.category-title', '.nav-card',
    '[class*="category-card__title"]', '.category-list > *', '.swiper-slide .view-list-title',
    'nav [onclick]', '[onclick*="location"]', '[onclick*="window.open"]',
  ].join(',');
  const linkAttributes = ['href', 'data-href', 'data-url', 'data-link', 'data-link-url'];

  function record(value, label, inNav, source) {
    if (value instanceof URL) value = value.href;
    if (typeof value !== 'string' || !value.trim() || value.trim().startsWith('#')) return;
    let url;
    try { url = new URL(value, document.baseURI); } catch { return; }
    if (!['https:', 'http:'].includes(url.protocol)) return;
    if (url.username || url.password) return;
    url.hash = '';
    if (!links.has(url.href)) {
      links.set(url.href, {href: url.href, anchor_text: label, in_nav: inNav, source});
    }
  }

  function labelFor(el) {
    return (el.getAttribute('aria-label') || el.title || el.textContent || '')
      .replace(/\s+/g, ' ').trim().slice(0, 160);
  }

  function scan() {
    const selector = 'a[href], area[href], [data-href], [data-url], [data-link], [data-link-url]';
    for (const el of document.querySelectorAll(selector)) {
      for (const attr of linkAttributes) {
        const value = el.getAttribute(attr);
        if (!value || (attr !== 'href' && /^(?:true$|false$|null$|undefined$|\{|\[)/i.test(value.trim()))) continue;
        record(value, labelFor(el), !!el.closest(navSelector), 'rendered_link');
      }
    }
  }

  // Capture the destination while keeping the original page available for the next card.
  const originalOpen = window.open;
  window.open = function (value, ...args) {
    if (!probing) return originalOpen.call(this, value, ...args);
    // A handler may open a blank tab, then assign its location after computing the URL.
    // Chromium's direct network route is closed; the context observes that popup request.
    if (!value || value === 'about:blank') return originalOpen.call(this, 'about:blank', ...args);
    record(value, activeLabel, true, 'card_navigation');
    return null;
  };
  for (const method of ['pushState', 'replaceState']) {
    const original = history[method];
    history[method] = function (state, title, url) {
      if (!probing) return original.apply(this, arguments);
      record(url, activeLabel, true, 'card_navigation');
    };
  }
  window.navigation?.addEventListener('navigate', event => {
    if (!probing) return;
    if (!event.formData) record(event.destination.url, activeLabel, true, 'card_navigation');
    if (event.cancelable) event.preventDefault();
  });

  window.__siteSpiderDiscovery = {
    async collect(ms) {
      const start = performance.now();
      const initialY = window.scrollY;
      let stableSince = start;
      let lastState = '';
      do {
        scan();
        const root = document.scrollingElement;
        if (root) {
          // Move a viewport at a time so IntersectionObserver-based modules can mount.
          window.scrollBy({top: Math.max(innerHeight * 0.85, 320), behavior: 'instant'});
          const state = [root.scrollHeight, root.scrollTop, links.size].join('/');
          if (state !== lastState) stableSince = performance.now();
          lastState = state;
          if (performance.now() - start >= 4000 && performance.now() - stableSince >= 1400) break;
        }
        await pause(300);
      } while (performance.now() - start < ms);
      scan();
      window.scrollTo({top: initialY, behavior: 'instant'});
      return [...links.values()];
    },

    async probe(ms) {
      probing = true;
      const start = performance.now();
      const targets = new Set();
      for (const el of document.querySelectorAll(cards)) {
        if (el.closest('form, [contenteditable="true"], [download]')) continue;
        const anchor = el.closest('a[href]') || el.querySelector('a[href]');
        if (anchor && !/^(?:#|javascript:|$)/i.test(anchor.getAttribute('href').trim())) continue;
        const target = el.querySelector('.view-list-title, .card-title, .category-title') || el;
        if (target.getClientRects().length && !target.closest('[disabled], [aria-disabled="true"]')) {
          targets.add(target);
        }
      }
      let count = 0;
      for (const target of targets) {
        if (count >= 40 || performance.now() - start >= ms) break;
        if (!target.isConnected || typeof target.click !== 'function') continue;
        count++;
        activeLabel = labelFor(target);
        target.click();
        await pause(90);
      }
      await pause(200);
      scan();
      return [...links.values()];
    },
  };
})();
