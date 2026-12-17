/* Integración aditiva: no altera copy, layout ni secciones de la landing. */
(function () {
  'use strict';

  var THEME_KEY = 'nubecita-theme';
  var scriptSrc = document.currentScript && document.currentScript.src;
  var base = new URL('.', scriptSrc || location.href);
  var graph = null;
  var controller = null;

  function load(name) {
    return new Promise(function (resolve, reject) {
      var script = document.createElement('script');
      script.src = new URL(name, base).href;
      script.onload = resolve;
      script.onerror = function () { reject(new Error('No se pudo cargar ' + name)); };
      document.head.appendChild(script);
    });
  }

  function ensure(name, globalName) {
    return window[globalName] ? Promise.resolve() : load(name);
  }

  function storedTheme() {
    try {
      var saved = localStorage.getItem(THEME_KEY);
      if (saved === 'light' || saved === 'dark') return saved;
    } catch (_) {}
    return 'light';
  }

  function applyTheme(theme) {
    var next = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.dataset.ndgTheme = next;
    if (graph) graph.setTheme(next);
    try { localStorage.setItem(THEME_KEY, next); } catch (_) {}
  }

  function installStyles() {
    var style = document.createElement('style');
    style.id = 'ndg-background-integration';
    style.textContent = [
      /* El contenido conserva su stacking context sobre la animación. */
      'x-dc,#dc-root{position:relative;z-index:1}',
      '.ndg-stage{z-index:0!important;opacity:.17;transition:opacity .25s ease}',
      '.ndg-stage>svg{width:100%;height:100%}',
      /* Variante oscura conservadora: sólo tema, sin tocar estructura/copy. */
      'html[data-ndg-theme="dark"] body{background-color:#171221;background-image:radial-gradient(rgba(246,239,228,.10) 1px,transparent 1px)}',
      'html[data-ndg-theme="dark"] x-dc,html[data-ndg-theme="dark"] #dc-root{filter:invert(1) hue-rotate(180deg)}',
      'html[data-ndg-theme="dark"] x-dc img,html[data-ndg-theme="dark"] x-dc svg,html[data-ndg-theme="dark"] x-dc canvas,html[data-ndg-theme="dark"] #dc-root img,html[data-ndg-theme="dark"] #dc-root svg,html[data-ndg-theme="dark"] #dc-root canvas{filter:invert(1) hue-rotate(180deg)}',
      'html[data-ndg-theme="dark"] .ndg-stage{opacity:.21}',
      '@media (max-width:640px){.ndg-stage{opacity:.125}html[data-ndg-theme="dark"] .ndg-stage{opacity:.16}}',
      '@media (prefers-reduced-motion:reduce){.ndg-stage{transition:none}}'
    ].join('\n');
    document.head.appendChild(style);
  }

  function init() {
    installStyles();
    var requested = new URL(location.href).searchParams.get('theme');
    var theme = requested === 'dark' || requested === 'light' ? requested : storedTheme();
    document.documentElement.dataset.ndgTheme = theme;

    var mount = document.createElement('div');
    mount.setAttribute('aria-hidden', 'true');
    document.body.appendChild(mount);

    graph = new window.NubecitaDeviceGraph(mount, {
      theme: theme,
      animated: true,
      accessible: false
    });
    var plan = window.NubecitaDeviceStory.createPlan();
    controller = window.NubecitaDeviceGraph.bindScroll(graph, plan, { start: 0 });
    applyTheme(theme);

    /* La landing hidrata después del bootstrap: recalcular cuando cambia el alto. */
    function refreshProgress() {
      if (controller) controller.update();
    }
    if (window.ResizeObserver) {
      var sizeObserver = new ResizeObserver(refreshProgress);
      sizeObserver.observe(document.body);
    } else {
      window.addEventListener('resize', refreshProgress);
    }
    if (window.requestAnimationFrame) {
      requestAnimationFrame(function () {
        refreshProgress();
        requestAnimationFrame(refreshProgress);
      });
    }
    setTimeout(refreshProgress, 500);
    setTimeout(refreshProgress, 1500);

    window.nubecitaBackground = { graph: graph, controller: controller, applyTheme: applyTheme };
  }

  ensure('device-graph.js', 'NubecitaDeviceGraph')
    .then(function () { return ensure('nubecita-story.js', 'NubecitaDeviceStory'); })
    .then(init)
    .catch(function (error) { console.error('[nubecita-background]', error); });
}());