/*
 * Nubecita Device Graph
 * Grafo isométrico programático, sin dependencias. Clara/oscura, SVG exportable
 * y construcción progresiva gobernada por scroll.
 *
 * API mínima:
 *   const graph = new NubecitaDeviceGraph(el, { theme: 'light' });
 *   graph.spawn({ id: 'r1', type: 'rack', x: 5, y: 1.7, h: 5.3 });
 *   graph.spawn({ id: 'l1', type: 'laptop', x: 1.3, y: 6.2 });
 *   graph.connect('r1', 'l1', { accent: 'teal' });
 *   graph.applyPlan(plan, scrollProgress);
   *   graph.seek(plan, scrollProgress); // avance + rebobinado
  *   graph.setZoom(scrollProgress);    // cámara: acerca/aleja
  *   graph.setTheme('dark');
 *   const svg = graph.toSVG();
 */
(function (global) {
  'use strict';

  var NS = 'http://www.w3.org/2000/svg';
  var WORLD = { width: 40, depth: 22, height: 0.34 };
  var DEVICE_SCALE = 0.46;
  var PROJECTION = { ox: 560, oy: 115, sx: 48, sy: 24.5, sz: 50 };
  /* Encuadre final de la red completa. La cámara abre alrededor de su centro
     fijo; no hay piso: los equipos flotan sobre la grilla de la landing. */
  var FINAL_VIEW = { x: -500, y: -170, width: 3000, height: 1870 };
  var START_ZOOM = 1.35;
  var instanceCount = 0;

    var PALETTES = {
      light: {
      shadow: '#241a3a',
      'rack-top': '#87678f',
      'rack-left': '#63456d',
      'rack-right': '#483050',
      'rack-stroke': '#241a3a',
      'rack-face': '#32223b',
      'rack-module-a': '#493252',
      'rack-module-b': '#53395b',
      'rack-module-stroke': '#96769d',
      'rack-detail': '#c0a4c4',
      'device-top': '#f6efe4',
      'device-left': '#d8c9b7',
      'device-right': '#a89884',
      'device-stroke': '#241a3a',
      screen: '#10282e',
      'screen-detail': '#79b9b2',
      keyboard: '#65545c',
      'key-line': '#9a8b78',
      trackpad: '#b6a793',
      'trackpad-stroke': '#8f8072',
      'tower-top': '#6a4b73',
      'tower-left': '#47324f',
      'tower-right': '#302237',
      'tower-panel': '#1b1724',
      'tower-vent': '#795981',
      'socket-top': '#d8c9b7',
      'socket-left': '#a89884',
      'socket-right': '#7a6a5a',
      magenta: '#b32d6b',
      teal: '#167c75',
      amber: '#b67519'
    },
    dark: {
      shadow: '#08060d',
      'rack-top': '#6e4e76',
      'rack-left': '#4b3559',
      'rack-right': '#32233e',
      'rack-stroke': '#171221',
      'rack-face': '#251b32',
      'rack-module-a': '#35253f',
      'rack-module-b': '#3e2b49',
      'rack-module-stroke': '#86638e',
      'rack-detail': '#b18db7',
      'device-top': '#e6ddd0',
      'device-left': '#c8b8a4',
      'device-right': '#a89884',
      'device-stroke': '#171221',
      screen: '#10282e',
      'screen-detail': '#7fe3cd',
      keyboard: '#5a4c52',
      'key-line': '#9a8b78',
      trackpad: '#b6a793',
      'trackpad-stroke': '#8f8072',
      'tower-top': '#5b4065',
      'tower-left': '#3b2947',
      'tower-right': '#281d33',
      'tower-panel': '#171422',
      'tower-vent': '#6b4c73',
      'socket-top': '#d8c9b7',
      'socket-left': '#a89884',
      'socket-right': '#7a6a5a',
      magenta: '#ed5b9c',
      teal: '#43cfc0',
      amber: '#f0bc56'
    }
  };

  function varsFor(theme) {
    var palette = PALETTES[theme] || PALETTES.light;
    return Object.keys(palette).map(function (key) {
      return '--ndg-' + key + ':' + palette[key];
    }).join(';');
  }

  function interactiveCSS() {
    return [
      '.ndg-stage{position:fixed;inset:0;z-index:1;pointer-events:none;overflow:hidden}',
      '.ndg-stage>svg{display:block;width:100%;height:100%}',
      '.ndg-root{' + varsFor('light') + '}',
      '.ndg-root[data-theme="dark"]{' + varsFor('dark') + '}',
      '.ndg-device{opacity:0;transform:translateY(16px) scale(.97);transform-box:fill-box;transform-origin:center bottom;transition:opacity .38s cubic-bezier(.23,1,.32,1),transform .52s cubic-bezier(.23,1,.32,1)}',
      '.ndg-device.is-visible{opacity:1;transform:translateY(0) scale(1)}',
      '.ndg-link{opacity:0;transition:opacity .22s ease-out}',
      '.ndg-link.is-visible{opacity:1}',
      '.ndg-root{--ndg-link-glow:.07;--ndg-link-halo:.18;--ndg-link-core:.96}',
      '.ndg-root[data-theme="dark"]{--ndg-link-glow:.16;--ndg-link-halo:.34;--ndg-link-core:1}',
      '.ndg-link path{stroke-dasharray:1;stroke-dashoffset:1;transition:stroke-dashoffset .68s cubic-bezier(.23,1,.32,1)}',
      '.ndg-link.is-visible path{stroke-dashoffset:0}',
      '.ndg-link .ndg-link-glow{opacity:var(--ndg-link-glow)}',
      '.ndg-link .ndg-link-halo{opacity:var(--ndg-link-halo)}',
      '.ndg-link .ndg-link-core{opacity:var(--ndg-link-core)}',
      /* Pulsos cortos y espaciados: una sola dirección de flujo por cable. */
      '.ndg-link .ndg-link-flow{stroke-dasharray:3 47;stroke-dashoffset:0;opacity:0;animation:ndg-flow 2.8s linear infinite;animation-play-state:paused;transition:none}',
      '.ndg-link.is-visible .ndg-link-flow{opacity:.72;animation-play-state:running}',
      '.ndg-static .ndg-link.is-visible .ndg-link-flow{animation:none;opacity:0}',
      '@keyframes ndg-flow{to{stroke-dashoffset:-100}}',
      '.ndg-link--magenta{stroke:var(--ndg-magenta)}',
      '.ndg-link--teal{stroke:var(--ndg-teal)}',
      '.ndg-link--amber{stroke:var(--ndg-amber)}',
      '@media (prefers-reduced-motion:reduce){.ndg-device,.ndg-link,.ndg-link path{transition:none}.ndg-link.is-visible .ndg-link-flow{animation:none;opacity:0}}'
    ].join('\n');
  }

  function exportCSS(theme) {
    var dark = theme === 'dark';
    return [
      ':root{' + varsFor(theme) + '}',
      '.ndg-root{background:transparent;--ndg-link-glow:' + (dark ? '.16' : '.07') +
        ';--ndg-link-halo:' + (dark ? '.34' : '.18') +
        ';--ndg-link-core:' + (dark ? '1' : '.96') + '}',
      '.ndg-device{opacity:1;transform:none}',
      '.ndg-link{opacity:1}',
      '.ndg-link path{stroke-dasharray:none;stroke-dashoffset:0}',
      '.ndg-link .ndg-link-glow{opacity:var(--ndg-link-glow)}',
      '.ndg-link .ndg-link-halo{opacity:var(--ndg-link-halo)}',
      '.ndg-link .ndg-link-core{opacity:var(--ndg-link-core)}',
      '.ndg-link .ndg-link-flow{display:none}',
      '.ndg-link--magenta{stroke:var(--ndg-magenta)}',
      '.ndg-link--teal{stroke:var(--ndg-teal)}',
      '.ndg-link--amber{stroke:var(--ndg-amber)}'
    ].join('\n');
  }

  function installStyles() {
    if (document.getElementById('ndg-runtime-styles')) return;
    var style = document.createElement('style');
    style.id = 'ndg-runtime-styles';
    style.textContent = interactiveCSS();
    document.head.appendChild(style);
  }

  function svgNode(tag, attrs, parent) {
    var element = document.createElementNS(NS, tag);
    Object.keys(attrs || {}).forEach(function (key) {
      var value = attrs[key];
      if (value === undefined || value === null) return;
      if (key === 'text') element.textContent = String(value);
      else element.setAttribute(key, String(value));
    });
    if (parent) parent.appendChild(element);
    return element;
  }

  function project(x, y, z) {
    return [
      PROJECTION.ox + (x - y) * PROJECTION.sx,
      PROJECTION.oy + (x + y) * PROJECTION.sy - (z || 0) * PROJECTION.sz
    ];
  }

  function pointString(points) {
    return points.map(function (point) {
      return point[0].toFixed(1) + ',' + point[1].toFixed(1);
    }).join(' ');
  }

  function accentVar(accent) {
    return 'var(--ndg-' + (accent || 'teal') + ')';
  }

  function DeviceGraph(mount, options) {
    if (!(this instanceof DeviceGraph)) return new DeviceGraph(mount, options);
    options = options || {};
    this.mount = typeof mount === 'string' ? document.querySelector(mount) : mount;
    if (!this.mount) throw new Error('NubecitaDeviceGraph: mount no encontrado');

    this.uid = 'ndg-' + (++instanceCount);
    this.theme = options.theme === 'dark' ? 'dark' : 'light';
    this.motionQuery = global.matchMedia ? global.matchMedia('(prefers-reduced-motion: reduce)') : null;
    this.animated = options.animated !== false && !(this.motionQuery && this.motionQuery.matches);
    this.accessible = options.accessible === true;
    this.devices = new Map();
    this.links = new Map();
    this.planDone = new Set();
    this.planEffects = new Map();
    this.progress = 0;
    installStyles();
    this._build();
  }

  DeviceGraph.prototype._url = function (name) {
    return 'url(#' + this.uid + '-' + name + ')';
  };

  DeviceGraph.prototype._build = function () {
    this.mount.classList.add('ndg-stage');
    this.mount.replaceChildren();

    this.svg = svgNode('svg', {
      class: 'ndg-root',
      viewBox: [FINAL_VIEW.x, FINAL_VIEW.y, FINAL_VIEW.width, FINAL_VIEW.height].join(' '),
      preserveAspectRatio: 'xMidYMid meet',
      'data-theme': this.theme,
      focusable: 'false'
    });
    if (this.accessible) {
      this.svg.setAttribute('role', 'img');
      this.svg.setAttribute('aria-labelledby', this.uid + '-title ' + this.uid + '-desc');
    } else {
      this.svg.setAttribute('aria-hidden', 'true');
    }
    this.mount.appendChild(this.svg);

    if (this.accessible) {
      svgNode('title', {
        id: this.uid + '-title',
        text: 'Infraestructura Nubecita conectada'
      }, this.svg);
      svgNode('desc', {
        id: this.uid + '-desc',
        text: 'Racks, laptops y computadoras de escritorio que aparecen y se conectan a medida que avanza el scroll.'
      }, this.svg);
    }

    var defs = svgNode('defs', {}, this.svg);
    var blur = svgNode('filter', {
      id: this.uid + '-blur', x: '-40%', y: '-100%', width: '180%', height: '300%'
    }, defs);
    svgNode('feGaussianBlur', { stdDeviation: '10' }, blur);

    var soft = svgNode('filter', {
      id: this.uid + '-soft', x: '-30%', y: '-30%', width: '160%', height: '160%'
    }, defs);
    svgNode('feGaussianBlur', { stdDeviation: '3.5' }, soft);

    var glow = svgNode('filter', {
      id: this.uid + '-lineGlow', x: '-30%', y: '-30%', width: '160%', height: '160%'
    }, defs);
    svgNode('feGaussianBlur', { stdDeviation: '5' }, glow);

    var led = svgNode('filter', {
      id: this.uid + '-ledGlow', x: '-200%', y: '-200%', width: '500%', height: '500%'
    }, defs);
    svgNode('feGaussianBlur', { stdDeviation: '2.2', result: 'b' }, led);
    var merge = svgNode('feMerge', {}, led);
    svgNode('feMergeNode', { in: 'b' }, merge);
    svgNode('feMergeNode', { in: 'SourceGraphic' }, merge);

    this.linkLayer = svgNode('g', { class: 'ndg-links' }, this.svg);
    this.deviceLayer = svgNode('g', { class: 'ndg-devices' }, this.svg);
    this.setZoom(0);
  };

  /* Cámara de scroll: arranca cerca y se aleja alrededor del MISMO centro,
     descubriendo una red cada vez más grande sin desplazar el encuadre. */
  DeviceGraph.prototype.setZoom = function (progress) {
    var p = Math.max(0, Math.min(1, Number(progress) || 0));
    var eased = 1 - (1 - p) * (1 - p);
    var startW = FINAL_VIEW.width / START_ZOOM;
    var startH = FINAL_VIEW.height / START_ZOOM;
    var width = startW + (FINAL_VIEW.width - startW) * eased;
    var height = startH + (FINAL_VIEW.height - startH) * eased;
    var x = FINAL_VIEW.x + (FINAL_VIEW.width - width) / 2;
    var y = FINAL_VIEW.y + (FINAL_VIEW.height - height) / 2;
    this.zoom = FINAL_VIEW.width / width;
    this.svg.setAttribute('viewBox', [x, y, width, height].map(function (value) {
      return value.toFixed(2);
    }).join(' '));
    return this;
  };

  DeviceGraph.prototype._poly = function (parent, points, fill, options) {
    options = options || {};
    return svgNode('polygon', {
      points: pointString(points),
      fill: fill,
      stroke: options.stroke === undefined ? 'var(--ndg-device-stroke)' : options.stroke,
      'stroke-width': options.sw === undefined ? 1.2 : options.sw,
      'stroke-linejoin': 'round',
      opacity: options.opacity,
      filter: options.filter,
      class: options.class
    }, parent);
  };

  DeviceGraph.prototype._line3 = function (parent, a, b, color, width, opacity, extra) {
    var p1 = project(a[0], a[1], a[2]);
    var p2 = project(b[0], b[1], b[2]);
    return svgNode('line', Object.assign({
      x1: p1[0].toFixed(1), y1: p1[1].toFixed(1),
      x2: p2[0].toFixed(1), y2: p2[1].toFixed(1),
      stroke: color, 'stroke-width': width, 'stroke-linecap': 'round', opacity: opacity
    }, extra || {}), parent);
  };

  DeviceGraph.prototype._circle3 = function (parent, point, radius, fill, options) {
    options = options || {};
    var p = project(point[0], point[1], point[2]);
    return svgNode('circle', {
      cx: p[0].toFixed(1), cy: p[1].toFixed(1), r: radius,
      fill: fill, stroke: options.stroke || 'none',
      'stroke-width': options.sw || 0,
      opacity: options.opacity,
      filter: options.filter
    }, parent);
  };

  DeviceGraph.prototype._contactShadow = function (parent, x, y, w, d) {
    return this._poly(parent, [
      project(x - 0.10, y - 0.08, 0.018),
      project(x + w + 0.14, y - 0.08, 0.018),
      project(x + w + 0.14, y + d + 0.16, 0.018),
      project(x - 0.10, y + d + 0.16, 0.018)
    ], 'var(--ndg-shadow)', {
      stroke: 'none', opacity: 0.40, filter: this._url('soft')
    });
  };

  DeviceGraph.prototype._softShadow = function (parent, cx, cy, rx, ry, opacity) {
    var p = project(cx, cy, 0);
    return svgNode('ellipse', {
      cx: p[0], cy: p[1] + 10, rx: rx, ry: ry,
      fill: 'var(--ndg-shadow)', opacity: opacity,
      filter: this._url('blur')
    }, parent);
  };

  DeviceGraph.prototype._cuboid = function (parent, x, y, w, d, h, z0, colors, stroke, sw) {
    colors = colors || {};
    var p000 = project(x, y, z0);
    var p100 = project(x + w, y, z0);
    var p110 = project(x + w, y + d, z0);
    var p010 = project(x, y + d, z0);
    var t000 = project(x, y, z0 + h);
    var t100 = project(x + w, y, z0 + h);
    var t110 = project(x + w, y + d, z0 + h);
    var t010 = project(x, y + d, z0 + h);
    var edge = stroke || 'var(--ndg-device-stroke)';
    var width = sw || 1.3;

    this._poly(parent, [p010, p110, t110, t010], colors.left, { stroke: edge, sw: width });
    this._poly(parent, [p100, p110, t110, t100], colors.right, { stroke: edge, sw: width });
    this._poly(parent, [t000, t100, t110, t010], colors.top, { stroke: edge, sw: width });
  };

  DeviceGraph.prototype._screenContent = function (parent, x, y, w, z0, h, accent, variant) {
    var yy = y + 0.235;
    var x0 = x + 0.19;
    var x1 = x + w - 0.19;
    var za = z0 + 0.18;
    var zb = z0 + h - 0.18;
    var detail = 'var(--ndg-screen-detail)';

    this._poly(parent, [project(x0, yy, za), project(x1, yy, za),
      project(x1, yy, zb), project(x0, yy, zb)], 'var(--ndg-screen)',
    { stroke: 'var(--ndg-device-stroke)', sw: 0.8 });
    this._line3(parent, [x0 + 0.10, yy - 0.005, zb - 0.20],
      [x1 - 0.10, yy - 0.005, zb - 0.20], '#31545a', 1.2);
    this._circle3(parent, [x0 + 0.18, yy - 0.012, zb - 0.20], 2.5, accentVar(accent));
    this._circle3(parent, [x0 + 0.38, yy - 0.012, zb - 0.20], 2.5, 'var(--ndg-amber)');

    if (!variant) {
      this._line3(parent, [x0 + 0.18, yy - 0.012, zb - 0.52],
        [x0 + 1.15, yy - 0.012, zb - 0.52], detail, 3.2);
      this._line3(parent, [x0 + 0.18, yy - 0.012, zb - 0.80],
        [x1 - 0.36, yy - 0.012, zb - 0.80], '#5e8f91', 2.1);
      this._line3(parent, [x0 + 0.18, yy - 0.012, zb - 1.03],
        [x0 + 1.55, yy - 0.012, zb - 1.03], 'var(--ndg-magenta)', 2.5);
      [0.23, 0.40, 0.31, 0.58, 0.47].forEach(function (height, index) {
        var xx = x0 + 0.24 + index * 0.27;
        this._line3(parent, [xx, yy - 0.012, za + 0.18],
          [xx, yy - 0.012, za + 0.18 + height],
          index === 3 ? 'var(--ndg-amber)' : 'var(--ndg-teal)', 4.6);
      }, this);
      this._line3(parent, [x1 - 0.86, yy - 0.012, za + 0.22],
        [x1 - 0.20, yy - 0.012, za + 0.22], detail, 2.0);
    } else {
      this._line3(parent, [x0 + 0.18, yy - 0.012, zb - 0.50],
        [x0 + 0.92, yy - 0.012, zb - 0.50], 'var(--ndg-amber)', 2.8);
      for (var j = 0; j < 3; j += 1) {
        var zz = zb - 0.82 - j * 0.29;
        this._circle3(parent, [x0 + 0.24, yy - 0.014, zz], 2.8,
          j === 1 ? 'var(--ndg-magenta)' : 'var(--ndg-teal)');
        this._line3(parent, [x0 + 0.40, yy - 0.012, zz],
          [x1 - (0.35 + j * 0.14), yy - 0.012, zz], '#6c9698', 1.9);
      }
      this._poly(parent, [project(x1 - 0.88, yy - 0.012, za + 0.16),
        project(x1 - 0.20, yy - 0.012, za + 0.16),
        project(x1 - 0.20, yy - 0.012, za + 0.48),
        project(x1 - 0.88, yy - 0.012, za + 0.48)], accentVar(accent),
      { stroke: 'none', opacity: 0.85 });
    }
  };

  DeviceGraph.prototype._socket = function (parent, port, accent, scale) {
    var x = port[0];
    var y = port[1];
    var s = scale || 1;
    this._contactShadow(parent, x - 0.18 * s, y - 0.18 * s, 0.36 * s, 0.36 * s);
    this._cuboid(parent, x - 0.18 * s, y - 0.18 * s, 0.36 * s, 0.36 * s, 0.12 * s, 0, {
      top: 'var(--ndg-socket-top)',
      left: 'var(--ndg-socket-left)',
      right: 'var(--ndg-socket-right)'
    }, 'var(--ndg-device-stroke)', 0.8);
    this._circle3(parent, [x, y, 0.14 * s], 3.4 * s, accentVar(accent), {
      stroke: 'var(--ndg-device-top)', sw: 0.7, filter: this._url('ledGlow')
    });
  };

  DeviceGraph.prototype._rack = function (group, spec) {
    var x = spec.x;
    var y = spec.y;
    var w = 2.3;
    var d = 2.3;
    var h = spec.h || 5.1;
    var accent = spec.accent || 'magenta';

    this._softShadow(group, x + w / 2, y + d / 2, 94, 29, 0.36);
    this._contactShadow(group, x, y, w, d);
    this._cuboid(group, x, y, w, d, h, 0, {
      top: 'var(--ndg-rack-top)', left: 'var(--ndg-rack-left)', right: 'var(--ndg-rack-right)'
    }, 'var(--ndg-rack-stroke)', 1.4);

    var faceX = [project(x + w + 0.012, y + 0.16, 0.22),
      project(x + w + 0.012, y + d - 0.16, 0.22),
      project(x + w + 0.012, y + d - 0.16, h - 0.20),
      project(x + w + 0.012, y + 0.16, h - 0.20)];
    var faceY = [project(x + 0.16, y + d + 0.012, 0.22),
      project(x + w - 0.16, y + d + 0.012, 0.22),
      project(x + w - 0.16, y + d + 0.012, h - 0.20),
      project(x + 0.16, y + d + 0.012, h - 0.20)];
    this._poly(group, faceX, 'var(--ndg-rack-face)', { stroke: 'var(--ndg-rack-module-stroke)', sw: 1 });
    this._poly(group, faceY, 'var(--ndg-rack-face)', { stroke: 'var(--ndg-rack-module-stroke)', sw: 1 });

    var usable = h - 0.65;
    for (var k = 0; k < 6; k += 1) {
      var z0 = 0.38 + k * usable / 6;
      var z1 = z0 + usable / 6 * 0.72;
      var zm = (z0 + z1) / 2;
      var ledColor = k === 1 || k === 4 ? accentVar(accent) :
        (k % 2 === 0 ? 'var(--ndg-teal)' : 'var(--ndg-amber)');

      var ya = y + 0.30;
      var yb = y + d - 0.30;
      this._poly(group, [project(x + w + 0.026, ya, z0), project(x + w + 0.026, yb, z0),
        project(x + w + 0.026, yb, z1), project(x + w + 0.026, ya, z1)],
      k % 2 === 0 ? 'var(--ndg-rack-module-a)' : 'var(--ndg-rack-module-b)',
      { stroke: 'var(--ndg-rack-module-stroke)', sw: 0.7 });
      this._line3(group, [x + w + 0.04, ya + 0.16, zm],
        [x + w + 0.04, yb - 0.52, zm], 'var(--ndg-rack-detail)', 1.0);
      this._circle3(group, [x + w + 0.05, yb - 0.34, zm], 3.1, ledColor,
        { stroke: 'var(--ndg-device-top)', sw: 0.5, filter: this._url('ledGlow') });
      this._circle3(group, [x + w + 0.05, yb - 0.58, zm], 2.0, 'var(--ndg-key-line)');

      var xa = x + 0.30;
      var xb = x + w - 0.30;
      this._poly(group, [project(xa, y + d + 0.026, z0), project(xb, y + d + 0.026, z0),
        project(xb, y + d + 0.026, z1), project(xa, y + d + 0.026, z1)],
      k % 2 === 0 ? 'var(--ndg-rack-module-b)' : 'var(--ndg-rack-module-a)',
      { stroke: 'var(--ndg-rack-module-stroke)', sw: 0.7 });
      this._line3(group, [xa + 0.15, y + d + 0.04, zm],
        [xb - 0.52, y + d + 0.04, zm], 'var(--ndg-rack-detail)', 1.0);
      this._circle3(group, [xb - 0.34, y + d + 0.05, zm], 2.9, ledColor,
        { stroke: 'var(--ndg-device-top)', sw: 0.5, filter: this._url('ledGlow') });
    }

    for (var i = 0; i < 4; i += 1) {
      var xx = x + 0.45 + i * 0.38;
      this._line3(group, [xx, y + 0.48, h + 0.012],
        [xx, y + d - 0.55, h + 0.012], 'var(--ndg-rack-face)', 2.8);
    }
    this._poly(group, [project(x + 0.26, y + d - 0.72, h + 0.018),
      project(x + 0.86, y + d - 0.72, h + 0.018),
      project(x + 0.86, y + d - 0.28, h + 0.018),
      project(x + 0.26, y + d - 0.28, h + 0.018)], accentVar(accent), { stroke: 'none' });

    return {
      port: [x + w * 0.60, y + d + 0.54, 0.12],
      depth: x + y + w + d
    };
  };

  DeviceGraph.prototype._laptop = function (group, spec) {
    var x = spec.x;
    var y = spec.y;
    var w = spec.w || 2.55;
    var d = 1.8;
    var accent = spec.accent || 'magenta';
    var variant = spec.variant || 0;

    this._softShadow(group, x + w / 2, y + d / 2, 96, 25, 0.25);
    this._contactShadow(group, x, y, w, d);
    this._cuboid(group, x, y, w, d, 0.22, 0, {
      top: 'var(--ndg-device-top)', left: 'var(--ndg-device-left)', right: 'var(--ndg-device-right)'
    }, 'var(--ndg-device-stroke)', 1.4);

    var inset = [project(x + 0.22, y + 0.52, 0.235),
      project(x + w - 0.22, y + 0.52, 0.235),
      project(x + w - 0.22, y + d - 0.34, 0.235),
      project(x + 0.22, y + d - 0.34, 0.235)];
    this._poly(group, inset, 'var(--ndg-keyboard)', { stroke: 'none' });
    for (var r = 0; r < 3; r += 1) {
      var yy = y + 0.67 + r * 0.28;
      this._line3(group, [x + 0.34, yy, 0.245], [x + w - 0.34, yy, 0.245],
        'var(--ndg-key-line)', 0.8, 0.75);
    }
    this._poly(group, [project(x + w * 0.34, y + d - 0.30, 0.238),
      project(x + w * 0.66, y + d - 0.30, 0.238),
      project(x + w * 0.66, y + d - 0.10, 0.238),
      project(x + w * 0.34, y + d - 0.10, 0.238)], 'var(--ndg-trackpad)',
    { stroke: 'var(--ndg-trackpad-stroke)', sw: 0.6 });

    this._cuboid(group, x, y, w, 0.20, 1.56, 0.22, {
      top: 'var(--ndg-device-top)', left: 'var(--ndg-device-left)', right: 'var(--ndg-device-right)'
    }, 'var(--ndg-device-stroke)', 1.4);
    this._screenContent(group, x, y + 0.03, w, 0.22, 1.56, accent, variant);
    this._circle3(group, [x + w / 2, y + 0.218, 1.70], 1.9, 'var(--ndg-teal)');

    // Puerto sobre el piso y separado del borde frontal: nunca encima de la base.
    return {
      port: [x + w * 0.58, y + d + 0.60, 0.12],
      depth: x + y + w + d
    };
  };

  DeviceGraph.prototype._tower = function (group, x, y, accent, height) {
    var w = 1.28;
    var d = 1.55;
    this._softShadow(group, x + w / 2, y + d / 2, 56, 22, 0.30);
    this._contactShadow(group, x, y, w, d);
    this._cuboid(group, x, y, w, d, height, 0, {
      top: 'var(--ndg-tower-top)', left: 'var(--ndg-tower-left)', right: 'var(--ndg-tower-right)'
    }, 'var(--ndg-device-stroke)', 1.4);

    this._poly(group, [project(x + 0.16, y + d + 0.012, 0.20),
      project(x + w - 0.16, y + d + 0.012, 0.20),
      project(x + w - 0.16, y + d + 0.012, height - 0.22),
      project(x + 0.16, y + d + 0.012, height - 0.22)], 'var(--ndg-tower-panel)',
    { stroke: 'var(--ndg-tower-vent)', sw: 0.9 });
    for (var j = 0; j < 5; j += 1) {
      var zz = 0.46 + j * 0.34;
      this._line3(group, [x + 0.29, y + d + 0.022, zz],
        [x + w - 0.29, y + d + 0.022, zz], 'var(--ndg-tower-vent)', 1.2);
    }
    this._line3(group, [x + 0.29, y + d + 0.024, height - 0.48],
      [x + w - 0.29, y + d + 0.024, height - 0.48], accentVar(accent), 2.6);
    this._circle3(group, [x + w - 0.30, y + d + 0.035, height - 0.30], 3.0,
      accentVar(accent), { filter: this._url('ledGlow') });
    this._circle3(group, [x + w * 0.58, y + d * 0.52, height + 0.02], 5.5,
      'var(--ndg-device-stroke)', { stroke: 'var(--ndg-rack-detail)', sw: 1 });

    return { w: w, d: d };
  };

  DeviceGraph.prototype._desktop = function (group, spec) {
    var x = spec.x;
    var y = spec.y;
    var w = 2.75;
    var accent = spec.accent || 'teal';
    var variant = spec.variant || 0;
    /* Monitor y gabinete quedan lado a lado, con la misma línea de horizonte.
       En proyección: dx-dy separa horizontalmente; dx+dy=0 los alinea
       verticalmente. Así la torre nunca tapa la pantalla. */
    var towerDx = spec.towerDx === undefined ? 2.60 : spec.towerDx;
    var towerDy = spec.towerDy === undefined ? -2.60 : spec.towerDy;

    this._softShadow(group, x + w / 2, y + 0.55, 100, 24, 0.22);
    this._cuboid(group, x + w / 2 - 0.12, y + 0.12, 0.24, 0.26, 0.92, 0, {
      top: '#6b5d68', left: '#4a404b', right: '#332c37'
    }, 'var(--ndg-device-stroke)', 1.0);
    this._cuboid(group, x + w / 2 - 0.64, y - 0.08, 1.28, 0.78, 0.12, 0, {
      top: 'var(--ndg-trackpad)', left: 'var(--ndg-socket-left)', right: 'var(--ndg-socket-right)'
    }, 'var(--ndg-device-stroke)', 1.0);
    this._cuboid(group, x, y, w, 0.20, 1.78, 0.90, {
      top: 'var(--ndg-device-top)', left: 'var(--ndg-device-left)', right: 'var(--ndg-device-right)'
    }, 'var(--ndg-device-stroke)', 1.4);
    this._screenContent(group, x, y + 0.03, w, 0.90, 1.78, accent, variant);
    this._circle3(group, [x + w / 2, y + 0.218, 1.02], 1.9, accentVar(accent));

    var tower = this._tower(group, x + towerDx, y + towerDy, accent, 2.62);
    var towerDepth = x + towerDx + y + towerDy + tower.w + tower.d;
    return {
      port: [x + towerDx + tower.w * 0.60, y + towerDy + tower.d + 0.54, 0.12],
      depth: Math.max(x + y + w + 0.20, towerDepth)
    };
  };

  DeviceGraph.prototype._reveal = function (element) {
    if (!this.animated) {
      element.classList.add('is-visible');
      return;
    }
    global.requestAnimationFrame(function () {
      global.requestAnimationFrame(function () {
        element.classList.add('is-visible');
      });
    });
  };

  DeviceGraph.prototype._sortDevices = function () {
    var layer = this.deviceLayer;
    Array.prototype.slice.call(layer.children).sort(function (a, b) {
      return Number(a.getAttribute('data-depth')) - Number(b.getAttribute('data-depth'));
    }).forEach(function (child) { layer.appendChild(child); });
  };

  DeviceGraph.prototype.spawn = function (spec) {
    if (!spec || !spec.id || !spec.type) throw new Error('spawn requiere id y type');
    if (this.devices.has(spec.id)) return this.devices.get(spec.id);
    if (['rack', 'laptop', 'pc'].indexOf(spec.type) === -1) {
      throw new Error('Tipo de dispositivo no soportado: ' + spec.type);
    }

    var group = svgNode('g', {
      class: 'ndg-device',
      'data-device-id': spec.id,
      'data-device-type': spec.type
    }, this.deviceLayer);

    /* El cuerpo se escala alrededor de su ancla de piso; el puerto se transforma
       con la misma referencia para que cable y hardware sigan coincidiendo. */
    var scale = spec.scale === undefined ? DEVICE_SCALE : spec.scale;
    var anchor = project(spec.x, spec.y, 0);
    var body = svgNode('g', {
      class: 'ndg-device-body',
      transform: 'translate(' + anchor[0].toFixed(2) + ' ' + anchor[1].toFixed(2) + ')' +
        ' scale(' + scale + ') translate(' + (-anchor[0]).toFixed(2) + ' ' + (-anchor[1]).toFixed(2) + ')'
    }, group);

    var result;
    if (spec.type === 'rack') result = this._rack(body, spec);
    else if (spec.type === 'laptop') result = this._laptop(body, spec);
    else result = this._desktop(body, spec);

    if (scale !== 1) {
      result.port = [
        spec.x + (result.port[0] - spec.x) * scale,
        spec.y + (result.port[1] - spec.y) * scale,
        result.port[2] * scale
      ];
      result.depth = spec.x + spec.y + (result.depth - spec.x - spec.y) * scale;
    }

    group.setAttribute('data-depth', result.depth);
    var device = {
      id: spec.id,
      type: spec.type,
      spec: spec,
      group: group,
      port: result.port,
      depth: result.depth
    };
    this._socket(group, result.port, spec.accent || (spec.type === 'rack' ? 'magenta' : 'teal'), scale);
    this.devices.set(spec.id, device);
    this._sortDevices();
    this._reveal(group);
    return device;
  };

  DeviceGraph.prototype._curve = function (from, to, targetType) {
    // La laptop se aborda por el frente: el último tramo nunca cruza su base.
    var frontY = Math.min(Math.max(from[1], to[1] + 0.75), WORLD.depth - 0.60);
    var midY = targetType === 'laptop'
      ? frontY
      : from[1] + (to[1] - from[1]) * 0.52;
    return [
      [from[0], from[1], 0.10],
      [from[0], midY, 0.10],
      [to[0], midY, 0.10],
      [to[0], to[1], 0.10]
    ];
  };

  DeviceGraph.prototype._curvePath = function (curve) {
    var s = project(curve[0][0], curve[0][1], curve[0][2]);
    var a = project(curve[1][0], curve[1][1], curve[1][2]);
    var b = project(curve[2][0], curve[2][1], curve[2][2]);
    var e = project(curve[3][0], curve[3][1], curve[3][2]);
    return 'M ' + s[0].toFixed(1) + ' ' + s[1].toFixed(1) +
      ' C ' + a[0].toFixed(1) + ' ' + a[1].toFixed(1) +
      ', ' + b[0].toFixed(1) + ' ' + b[1].toFixed(1) +
      ', ' + e[0].toFixed(1) + ' ' + e[1].toFixed(1);
  };

  DeviceGraph.prototype.connect = function (from, to, options) {
    options = options || {};
    var a = typeof from === 'string' ? this.devices.get(from) : from;
    var b = typeof to === 'string' ? this.devices.get(to) : to;
    if (!a || !b) throw new Error('connect requiere dos dispositivos ya spawneados');
    var id = options.id || (a.id + '--' + b.id);
    if (this.links.has(id)) return this.links.get(id);

    var accent = options.accent || 'teal';
    var width = options.width || 2.7;
    var group = svgNode('g', {
      class: 'ndg-link ndg-link--' + accent,
      'data-link-id': id
    }, this.linkLayer);
    var d = this._curvePath(this._curve(a.port, b.port, b.type));

    [
      { name: 'glow', width: width + 12, opacity: 0.07, filter: this._url('lineGlow') },
      { name: 'halo', width: width + 4, opacity: 0.18 },
      { name: 'core', width: width * 1.10, opacity: 0.96 }
    ].forEach(function (layer) {
      svgNode('path', {
        d: d,
        fill: 'none',
        class: 'ndg-link-' + layer.name,
        'stroke-width': layer.width,
        'vector-effect': 'non-scaling-stroke',
        'stroke-linecap': 'round',
        'stroke-linejoin': 'round',
        opacity: layer.opacity,
        filter: layer.filter,
        pathLength: '1'
      }, group);
    });

    /* Capa de flujo separada: no altera el trazo/reveal de los tres cables base. */
    svgNode('path', {
      d: d,
      fill: 'none',
      class: 'ndg-link-flow',
      'stroke-width': Math.max(1.4, width * 1.20),
      'vector-effect': 'non-scaling-stroke',
      'stroke-linecap': 'round',
      'stroke-linejoin': 'round',
      pathLength: '100'
    }, group);

    var link = { id: id, from: a.id, to: b.id, group: group, accent: accent };
    this.links.set(id, link);
    this._reveal(group);
    return link;
  };

  DeviceGraph.prototype.applyPlan = function (plan, progress) {
    var p = Math.max(0, Math.min(1, Number(progress) || 0));
    this.progress = Math.max(this.progress, p);
    (plan || []).forEach(function (step, index) {
      if (this.progress + 0.0001 < step.at || this.planDone.has(index)) return;
      var beforeDevices = new Set(this.devices.keys());
      var beforeLinks = new Set(this.links.keys());
      var effects = { devices: [], links: [] };
      this.planDone.add(index);
      step.run(this, step);
      this.devices.forEach(function (device, id) {
        if (!beforeDevices.has(id)) effects.devices.push(id);
      });
      this.links.forEach(function (link, id) {
        if (!beforeLinks.has(id)) effects.links.push(id);
      });
      this.planEffects.set(index, effects);
    }, this);
    return this;
  };

  /*
   * Avance y rebobinado por scroll. Al subir se retiran sólo los pasos cuyo
   * umbral quedó atrás; los anteriores no se reconstruyen ni parpadean.
   */
  DeviceGraph.prototype.seek = function (plan, progress) {
    var p = Math.max(0, Math.min(1, Number(progress) || 0));
    if (p + 0.0001 < this.progress) {
      var self = this;
      var remove = [];
      (plan || []).forEach(function (step, index) {
        if (self.planDone.has(index) && p + 0.0001 < step.at) remove.push(index);
      });
      remove.sort(function (a, b) { return b - a; }).forEach(function (index) {
        var effects = self.planEffects.get(index);
        if (effects) {
          effects.links.forEach(function (id) {
            var link = self.links.get(id);
            if (!link) return;
            if (link.group.parentNode) link.group.parentNode.removeChild(link.group);
            self.links.delete(id);
          });
          effects.devices.forEach(function (id) {
            var device = self.devices.get(id);
            if (!device) return;
            if (device.group.parentNode) device.group.parentNode.removeChild(device.group);
            self.devices.delete(id);
          });
        }
        self.planDone.delete(index);
        self.planEffects.delete(index);
      });
      this.progress = p;
    }
    return this.applyPlan(plan, p);
  };

  DeviceGraph.prototype.setTheme = function (theme) {
    this.theme = theme === 'dark' ? 'dark' : 'light';
    this.svg.setAttribute('data-theme', this.theme);
    return this;
  };

  DeviceGraph.prototype.reset = function () {
    this.deviceLayer.replaceChildren();
    this.linkLayer.replaceChildren();
    this.devices.clear();
    this.links.clear();
    this.planDone.clear();
    this.planEffects.clear();
    this.progress = 0;
    this.setZoom(0);
    return this;
  };

  DeviceGraph.prototype.destroy = function () {
    this.mount.replaceChildren();
    this.mount.classList.remove('ndg-stage');
    this.devices.clear();
    this.links.clear();
  };

  DeviceGraph.prototype.toSVG = function () {
    var clone = this.svg.cloneNode(true);
    clone.setAttribute('xmlns', NS);
    clone.setAttribute('width', String(FINAL_VIEW.width));
    clone.setAttribute('height', String(FINAL_VIEW.height));
    clone.setAttribute('viewBox', [FINAL_VIEW.x, FINAL_VIEW.y,
      FINAL_VIEW.width, FINAL_VIEW.height].join(' '));
    clone.setAttribute('role', 'img');
    clone.removeAttribute('aria-hidden');
    clone.setAttribute('aria-label', 'Infraestructura Nubecita conectada');
    clone.querySelectorAll('.ndg-device,.ndg-link').forEach(function (element) {
      element.classList.add('is-visible');
      element.style.opacity = '1';
      element.style.transform = 'none';
    });
    clone.querySelectorAll('.ndg-link path').forEach(function (path) {
      path.style.strokeDasharray = 'none';
      path.style.strokeDashoffset = '0';
    });
    var style = svgNode('style', { text: exportCSS(this.theme) });
    clone.insertBefore(style, clone.firstChild);
    return new XMLSerializer().serializeToString(clone);
  };

  function bindScroll(graph, plan, options) {
    options = options || {};
    var target = options.scrollElement || global;
    var start = options.start || 0;
    var end = options.end;
    var destroyed = false;
    var reduced = graph.motionQuery && graph.motionQuery.matches;
    var staticScene = reduced || options.animated === false || graph.animated === false;
    if (staticScene) graph.svg.classList.add('ndg-static');

    function progressNow() {
      var scrollTop = target === global ? (global.scrollY || document.documentElement.scrollTop || 0) : target.scrollTop;
      var max = end === undefined ?
        (target === global ? document.documentElement.scrollHeight - global.innerHeight : target.scrollHeight - target.clientHeight) : end - start;
      if (max <= 0) return end === undefined ? 0 : 1;
      return Math.max(0, Math.min(1, (scrollTop - start) / max));
    }

    function update() {
      if (destroyed) return;
      if (staticScene) {
        if (typeof graph.setZoom === 'function') graph.setZoom(1);
        graph.applyPlan(plan, 1);
        return;
      }
      var p = progressNow();
      // La cámara acompaña el mismo progreso: al bajar se aleja y revela más
      // equipos; al subir revierte zoom y efectos en el mismo gesto.
      if (typeof graph.setZoom === 'function') graph.setZoom(p);
      // seek mantiene la escena sincronizada en ambos sentidos; las transiciones
      // CSS suavizan el alta y al subir sólo se retiran los pasos superados.
      if (typeof graph.seek === 'function') graph.seek(plan, p);
      else graph.applyPlan(plan, p);
    }

    function onScroll() {
      if (destroyed) return;
      update();
    }

    if (staticScene) {
      if (typeof graph.setZoom === 'function') graph.setZoom(1);
      graph.applyPlan(plan, 1);
    } else {
      target.addEventListener('scroll', onScroll, { passive: true });
      global.addEventListener('resize', onScroll, { passive: true });
      update();
    }

    return {
      update: update,
      progress: progressNow,
      destroy: function () {
        destroyed = true;
        target.removeEventListener('scroll', onScroll);
        global.removeEventListener('resize', onScroll);
      }
    };
  }

  global.NubecitaDeviceGraph = DeviceGraph;
  global.NubecitaDeviceGraph.bindScroll = bindScroll;
  global.NubecitaDeviceGraph.PALETTES = PALETTES;
  global.NubecitaDeviceGraph.exportCSS = exportCSS;
  global.NubecitaDeviceGraph.project = project;
}(window));