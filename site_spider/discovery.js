// Installed in an isolated crawl page before its application scripts run.
(() => {
  const links = new Map();
  const limits = new Set();
  let navigations = 0;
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
    'form', '[form]', 'input', 'select', 'textarea', '[type="submit"]', '[type="reset"]',
    '[contenteditable="true"]', '[download]', '[disabled]', '[aria-disabled="true"]',
    '[class*="cookie"]', '[class*="consent"]', '[id*="cookie"]', '[id*="consent"]',
    '[class*="popup__close"]', '[class*="close-btn"]', '[class*="search"]',
    '[class*="button-prev"]', '[class*="button-next"]',
    '[class*="back-to-top"]', '[class*="disclaimer-popup"]',
  ].join(',');
  // Only explicit forward pagination, never arbitrary buttons or text matches.
  const forwardSelector = [
    'button[rel~="next"]', '.pagination .next', '.pagination [rel~="next"]',
    'button.load-more', 'button.loadMore', 'button[data-action="load-more"]',
    '[role="button"][data-action="load-more"]', '[role="button"].load-more',
  ].join(',');
  const linkAttributes = [
    'href', 'data-href', 'data-url', 'data-link', 'data-link-url',
    'data-pc-href', 'data-mobile-href', 'data-jump-url', 'data-jump-link', 'data-target-url',
    'data-next-url', 'data-prev-url',
  ];
  const linkSelector = 'a[href], area[href], link[rel~="next" i][href], link[rel~="prev" i][href], ' +
    linkAttributes.slice(1).map(a => `[${a}]`).join(', ');

  function isDataUrl(value) {
    // Mirror parser._is_component_url. Genuine anchors remain separate evidence.
    if (value.length > 8192 || !/[/.?]/.test(value) || value.startsWith('#') || value.startsWith('[')) return false;
    if (/[\s{}<>]|%7[bd]|(?:^|[=/])(?:undefined|null)(?=[/?&#]|$)/i.test(value)) return false;
    if (/^(?:[a-z0-9_-]+\.)+[a-z]{2,63}(?::\d+)?(?:[/?#]|$)/i.test(value) &&
        !/^[^/?#]+\.(?:s?html?|php|aspx?|jsp)(?:[?#]|$)/i.test(value)) return false;
    return !/^(?!https?:\/\/)[a-z][a-z0-9+.-]*:/i.test(value);
  }

  function record(value, label, inNav, source) {
    if (value instanceof URL) value = value.href;
    if (typeof value !== 'string' || value.length > 8192 || !value.trim() || value.trim().startsWith('#')) return;
    let url;
    try { url = new URL(value, document.baseURI); } catch { return; }
    if (!['https:', 'http:'].includes(url.protocol)) return;
    if (url.username || url.password) return;
    if (source === 'card_navigation') navigations++;
    url.hash = '';
    const previous = links.get(url.href);
    if (!previous) {
      if (links.size >= 10000) {
        limits.add('links');
        return;
      }
      links.set(url.href, {href: url.href, anchor_text: label, in_nav: inNav, source});
    } else if (source === 'pagination') {
      // A plain anchor may precede a dynamically mounted pager for the same URL.
      previous.source = 'pagination';
      previous.anchor_text ||= label;
      previous.in_nav ||= inNav;
    }
  }

  function labelFor(el) {
    return (el.getAttribute('aria-label') || el.title || el.textContent || '')
      .replace(/\s+/g, ' ').trim().slice(0, 160);
  }

  function scanRoot(root) {
    for (const el of root.querySelectorAll(linkSelector)) {
      const pagingRel = (el.localName === 'a' || el.localName === 'link') &&
        /(?:^|\s)(?:next|prev)(?=\s|$)/i.test(el.getAttribute('rel') || '');
      for (const attr of linkAttributes) {
        const value = el.getAttribute(attr)?.trim();
        if (!value || (attr !== 'href' && !isDataUrl(value))) continue;
        const paging = attr === 'data-next-url' || attr === 'data-prev-url' || (attr === 'href' && pagingRel);
        record(value, labelFor(el), !!el.closest(navSelector), paging ? 'pagination' : 'rendered_link');
      }
    }
    for (const host of root.querySelectorAll('*')) {
      if (host.shadowRoot) scanRoot(host.shadowRoot);
    }
  }

  function scan() {
    scanRoot(document);
  }

  function snapshot() {
    return {links: [...links.values()], limits: [...limits]};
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
      let settled = false;
      let nextScan = start;
      do {
        // At the bottom, avoid traversing a large unchanged DOM every tick.
        if (performance.now() >= nextScan) {
          scan();
          nextScan = performance.now() + 500;
        }
        const root = document.scrollingElement;
        if (root) {
          // Move a viewport at a time so IntersectionObserver-based modules can mount.
          window.scrollBy({top: Math.max(innerHeight * 0.85, 320), behavior: 'instant'});
          const more = root.scrollHeight - root.scrollTop - root.clientHeight > 2;
          if (more) nextScan = 0;
          const busy = !!document.querySelector('main[aria-busy="true"], [role="feed"][aria-busy="true"], [role="main"][aria-busy="true"]');
          const state = [root.scrollHeight, root.scrollTop, links.size, busy].join('/');
          if (state !== lastState) stableSince = performance.now();
          lastState = state;
          // Give a not-yet-hydrated app a longer quiet period than a full page.
          const minimum = links.size < 3 ? 4200 : 1800;
          if (!more && !busy && performance.now() - start >= minimum && performance.now() - stableSince >= 1100) {
            settled = true;
            break;
          }
        }
        await pause(180);
      } while (performance.now() - start < ms);
      if (!settled) limits.add('scroll');
      scan();
      window.scrollTo({top: initialY, behavior: 'instant'});
      return snapshot();
    },

    scan() {
      scan();
      return snapshot();
    },

    async probe(ms) {
      probing = true;
      const start = performance.now();
      // CDP blocks ALL outgoing traffic during probing. This only reveals local
      // pages, appended DOM and navigation targets, never submits a paging API.
      const forward = () => [...document.querySelectorAll(forwardSelector)].find(el =>
        el.matches('a, button, [role="button"]') && !isRealAnchor(el.closest('a[href]')) &&
        !el.closest(ignoreProbeSelector) && el.getClientRects().length && typeof el.click === 'function');
      const navBefore = navigations;
      for (let round = 0; round < 3; round++) {
        const el = forward();
        if (!el || performance.now() - start >= ms) break;
        const before = links.size;
        activeLabel = labelFor(el);
        el.click();
        await pause(180);
        scan();
        if (navigations > navBefore || before === links.size) break;
      }
      if (navigations === navBefore && forward()) limits.add('pagination');
      const targets = new Set();
      const addCandidate = el => {
        if (el.closest(ignoreProbeSelector) || el.closest('[class*="pagination"]') || el.matches(forwardSelector)) return;
        if (isRealAnchor(el.closest('a[href]'))) return;
        // A secondary link inside an independently clickable card must not
        // suppress the outer destination. Never click that child anchor.
        if (isRealAnchor(el.querySelector('a[href]')) && !el.matches('[role="link"], [onclick], .category-card, .nav-card') &&
            typeof el.onclick !== 'function') return;
        let target = el.querySelector('.view-list-title, .card-title, .category-title, .offer-link') || el;
        if (isRealAnchor(target.closest('a[href]'))) target = el;
        if (target.closest(ignoreProbeSelector) || target.matches(forwardSelector)) return;
        if (!target.getClientRects().length) return;
        for (const existing of targets) {
          if (existing === target || existing.contains(target) || target.contains(existing)) return;
        }
        targets.add(target);
      };
      for (const el of document.querySelectorAll(cards)) {
        if (targets.size > 60 || performance.now() - start >= ms) { limits.add('cards'); break; }
        addCandidate(el);
      }
      if (targets.size < 60) {
        for (const el of document.querySelectorAll(pointerCardSelector)) {
          if (targets.size > 60 || performance.now() - start >= ms) { limits.add('cards'); break; }
          if (el.closest(ignoreProbeSelector)) continue;
          if (getComputedStyle(el).cursor === 'pointer') addCandidate(el);
        }
      }
      let count = 0;
      for (const target of targets) {
        if (count >= 60 || performance.now() - start >= ms) { limits.add('cards'); break; }
        if (!target.isConnected || typeof target.click !== 'function') continue;
        count++;
        activeLabel = labelFor(target);
        target.click();
        await pause(35);
      }
      await pause(150);
      scan();
      return snapshot();
    },
  };
})();
