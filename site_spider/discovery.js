// Installed in an isolated crawl page before its application scripts run.
(() => {
  const links = new Map();
  let probing = false;
  let activeLabel = "";
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
  const navSelector = 'nav, header, [role="navigation"], [role="menu"], [class*="category"], [class*="breadcrumb"]';
  const cards = [
    '[role="link"]', '.category-card', '.category-item', '.category-title', '.nav-card',
    '[class*="category-card"]', '[class*="category-title"]', '[class*="category-item"]',
    '.category-list > *', '.swiper-slide .view-list-title',
    '[class*="offer-link"]', '[class*="card-link"]', '[class*="jump-link"]',
    '.card-container', '[class*="temp-activity"]',
    'nav [onclick]', '[onclick*="location"]', '[onclick*="window.open"]',
  ].join(',');
  const pointerCardSelector = [
    '[class*="card"]', '[class*="banner"]', '[class*="activity"]', '[class*="tile"]',
    '[class*="promo"]', '[class*="benefit"]', '.swiper-slide',
  ].join(',');
  const ignoreProbeSelector = [
    'form', '[contenteditable="true"]', '[download]', '[disabled]', '[aria-disabled="true"]',
    '[class*="cookie"]', '[class*="consent"]', '[id*="cookie"]', '[id*="consent"]',
    '[class*="popup__close"]', '[class*="close-btn"]', '[class*="search"]',
    '[class*="button-prev"]', '[class*="button-next"]', '[class*="pagination"]',
    '[class*="back-to-top"]', '[class*="disclaimer-popup"]',
  ].join(',');
  const linkAttributes = [
    'href', 'data-href', 'data-url', 'data-link', 'data-link-url',
    'data-pc-href', 'data-mobile-href', 'data-jump-url', 'data-jump-link', 'data-target-url',
  ];
  const linkSelector = 'a[href], area[href], ' + linkAttributes.slice(1).map(a => `[${a}]`).join(', ');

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

  function scanRoot(root) {
    for (const el of root.querySelectorAll(linkSelector)) {
      for (const attr of linkAttributes) {
        const value = el.getAttribute(attr);
        if (!value || (attr !== 'href' && /^(?:true$|false$|null$|undefined$|\{|\[)/i.test(value.trim()))) continue;
        record(value, labelFor(el), !!el.closest(navSelector), 'rendered_link');
      }
    }
    for (const host of root.querySelectorAll('*')) {
      if (host.shadowRoot) scanRoot(host.shadowRoot);
    }
  }

  function scan() {
    scanRoot(document);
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
  const originalAnchorClick = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    if (probing && isRealAnchor(this)) {
      record(this.getAttribute('href'), activeLabel || labelFor(this), true, 'card_navigation');
      return;
    }
    return originalAnchorClick.apply(this, arguments);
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

  function isRealAnchor(anchor) {
    if (!anchor) return false;
    const raw = (anchor.getAttribute('href') || '').trim();
    return raw !== '' && !/^(?:#|javascript:)/i.test(raw);
  }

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
          if (performance.now() - start >= 1800 && performance.now() - stableSince >= 900) break;
        }
        await pause(180);
      } while (performance.now() - start < ms);
      scan();
      window.scrollTo({top: initialY, behavior: 'instant'});
      return [...links.values()];
    },

    scan() {
      scan();
      return [...links.values()];
    },

    async probe(ms) {
      probing = true;
      const start = performance.now();
      const targets = new Set();
      const addCandidate = el => {
        if (el.closest(ignoreProbeSelector)) return;
        const anchor = el.closest('a[href]') || el.querySelector('a[href]');
        if (isRealAnchor(anchor)) return;
        const target = el.querySelector('.view-list-title, .card-title, .category-title, .offer-link') || el;
        if (target.closest(ignoreProbeSelector)) return;
        if (!target.getClientRects().length) return;
        for (const existing of targets) {
          if (existing === target || existing.contains(target) || target.contains(existing)) return;
        }
        targets.add(target);
      };
      for (const el of document.querySelectorAll(cards)) {
        addCandidate(el);
      }
      if (targets.size < 60) {
        for (const el of document.querySelectorAll(pointerCardSelector)) {
          if (targets.size >= 80) break;
          if (el.closest(ignoreProbeSelector)) continue;
          if (getComputedStyle(el).cursor === 'pointer') addCandidate(el);
        }
      }
      let count = 0;
      for (const target of targets) {
        if (count >= 60 || performance.now() - start >= ms) break;
        if (!target.isConnected || typeof target.click !== 'function') continue;
        count++;
        activeLabel = labelFor(target);
        target.click();
        await pause(35);
      }
      await pause(150);
      scan();
      return [...links.values()];
    },
  };
})();
