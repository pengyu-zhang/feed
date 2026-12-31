/* Feed page behaviour: colour scheme, Blogs / YouTube tabs and back-to-top. */
(function () {
  var root = document.documentElement;
  function save(key, value) { try { localStorage.setItem(key, value); } catch (e) {} }
  function load(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
  function drop(key) { try { localStorage.removeItem(key); } catch (e) {} }

  /* Colour scheme, shared with the homepage (same origin, key "theme"). */
  var schemeMeta = document.querySelector('meta[name="color-scheme"]');
  var osDark = window.matchMedia('(prefers-color-scheme: dark)');
  function osScheme() { return osDark.matches ? 'dark' : 'light'; }
  function asScheme(v) { return v === 'light' || v === 'dark' ? v : null; }
  function pinned() { return schemeMeta ? asScheme(schemeMeta.content) : null; }
  var fadeTimer;
  function pin(scheme) {
    if (!schemeMeta || scheme === pinned()) return;
    clearTimeout(fadeTimer);
    root.classList.add('theme-switching');
    fadeTimer = setTimeout(function () { root.classList.remove('theme-switching'); }, 260);
    schemeMeta.content = scheme || 'light dark';
    if (window.syncThemeColor) window.syncThemeColor(scheme);
  }
  document.querySelectorAll('.theme-toggle').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var next = (pinned() || osScheme()) === 'dark' ? 'light' : 'dark';
      var choice = next === osScheme() ? null : next;
      pin(choice);
      if (choice) save('theme', choice); else drop('theme');
    });
  });
  window.addEventListener('storage', function (e) {
    if (e.key === 'theme' || e.key === null) pin(asScheme(e.newValue));
  });

  /* Blogs / YouTube WAI-ARIA tabs, remembered per kind of page. */
  var tablist = document.querySelector('.seg[role="tablist"]');
  var storeKey = tablist ? tablist.getAttribute('data-remember') : null;
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.seg [role="tab"]'));
  function panelOf(tab) { return document.getElementById(tab.getAttribute('data-panel')); }
  function select(tab, focus) {
    tabs.forEach(function (t) {
      var on = t === tab;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      t.tabIndex = on ? 0 : -1;
      var panel = panelOf(t);
      if (!panel) return;
      if (on) panel.hidden = false; else panel.setAttribute('hidden', 'until-found');
      if (on && !panel.querySelector('a[href], button')) panel.tabIndex = 0;
      else panel.removeAttribute('tabindex');
    });
    if (focus) tab.focus();
  }
  tabs.forEach(function (t, i) {
    t.addEventListener('click', function () { select(t, false); if (storeKey) save(storeKey, t.dataset.tab); });
    t.addEventListener('keydown', function (e) {
      var j = null;
      if (e.key === 'ArrowRight') j = (i + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') j = (i - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') j = 0;
      else if (e.key === 'End') j = tabs.length - 1;
      if (j === null) return;
      e.preventDefault();
      select(tabs[j], true);
      if (storeKey) save(storeKey, tabs[j].dataset.tab);
    });
    var panel = panelOf(t);
    if (panel) panel.addEventListener('beforematch', function () { select(t, false); });
  });
  if (tabs.length) {
    var saved = storeKey ? load(storeKey) : null;
    var start = tabs.filter(function (t) { return t.dataset.tab === saved; })[0] || tabs[0];
    select(start, false);
    document.querySelectorAll('[data-js-hidden]').forEach(function (p) { p.removeAttribute('data-js-hidden'); });
  }

  /* Track fixed tab bar height for one-column top margin at large OS text sizes. */
  var tabbar = document.querySelector('.tabbar');
  if (tabbar && window.ResizeObserver) {
    new ResizeObserver(function () {
      root.style.setProperty('--tabbar-block-size', tabbar.offsetHeight + 'px');
    }).observe(tabbar);
  }

  /* Back to top, as on the homepage. */
  var topBtn = document.getElementById('back-to-top');
  if (topBtn) {
    var reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    var toggleTop = function () {
      var show = window.scrollY > 400;
      if (!show && topBtn.matches(':focus-visible')) {
        var skip = document.querySelector('.skip-link');
        if (skip) skip.focus({ preventScroll: true });
      }
      topBtn.classList.toggle('is-visible', show);
    };
    window.addEventListener('scroll', toggleTop, { passive: true });
    toggleTop();
    topBtn.addEventListener('click', function () {
      window.scrollTo({ top: 0, behavior: reduced.matches ? 'auto' : 'smooth' });
    });
  }
})();
