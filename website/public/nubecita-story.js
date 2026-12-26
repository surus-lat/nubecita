/* Secuencia editorial: 30 máquinas distribuidas en una red de 40 × 22.
   La cámara se abre desde el núcleo y el reveal avanza por anillos. */
(function (global) {
  'use strict';

  var COLS = [2, 9.4, 16.8, 24.2, 31.6, 39];
  var ROWS = [1, 6, 11, 16, 21];
  var TYPES = [
    ['rack', 'pc', 'laptop', 'rack', 'laptop', 'pc'],
    ['pc', 'rack', 'laptop', 'pc', 'rack', 'laptop'],
    ['laptop', 'pc', 'rack', 'rack', 'pc', 'laptop'],
    ['laptop', 'rack', 'pc', 'laptop', 'rack', 'pc'],
    ['pc', 'laptop', 'rack', 'pc', 'laptop', 'rack']
  ];
  var CENTER = { x: 20.5, y: 11 };

  function accentFor(col) {
    return col < 2 ? 'magenta' : (col < 4 ? 'teal' : 'amber');
  }

  function positions() {
    var list = [];
    ROWS.forEach(function (y, row) {
      COLS.forEach(function (x, col) {
        var type = TYPES[row][col];
        var accent = accentFor(col);
        var spec = {
          id: 'n-r' + row + '-c' + col,
          type: type,
          x: x,
          y: y,
          accent: accent,
          variant: (row + col) % 2
        };
        if (type === 'rack') {
          spec.h = 3.4 + ((row * 2 + col) % 5) * 0.45;
        } else if (type === 'pc') {
          /* La torre queda a la derecha; en la última columna se reserva
             un poco más de margen sin comprimir la estación. */
          spec.x = col === 5 ? x - 0.75 : x;
          spec.towerDx = 2.60;
          spec.towerDy = -2.60;
        }
        list.push(spec);
      });
    });
    return list;
  }

  function distance(a, b) {
    var dx = a.x - b.x;
    var dy = a.y - b.y;
    return dx * dx + dy * dy;
  }

  function revealOrder(list) {
    var core = ['n-r2-c2', 'n-r2-c3'];
    var rest = list.filter(function (spec) {
      return core.indexOf(spec.id) === -1;
    }).sort(function (a, b) {
      var radial = distance(a, CENTER) - distance(b, CENTER);
      if (radial) return radial;
      return Math.atan2(a.y - CENTER.y, a.x - CENTER.x) -
        Math.atan2(b.y - CENTER.y, b.x - CENTER.x);
    });
    return core.map(function (id) {
      return list.find(function (spec) { return spec.id === id; });
    }).concat(rest);
  }

  function spawnStep(spec, parent) {
    return {
      at: 0,
      run: function (graph) {
        graph.spawn(spec);
        if (parent) {
          graph.connect(parent.id, spec.id, {
            id: parent.id + '--' + spec.id,
            accent: spec.accent,
            width: spec.type === 'pc' ? 2.5 : 2.3
          });
        }
      }
    };
  }

  function createPlan() {
    var list = positions();
    var order = revealOrder(list);
    var plan = [];
    var connected = new Set();

    /* Núcleo visible desde el primer frame. */
    plan.push({
      at: 0,
      run: function (graph) {
        graph.spawn(order[0]);
        graph.spawn(order[1]);
        graph.connect(order[0].id, order[1].id, {
          id: order[0].id + '--' + order[1].id,
          accent: 'amber',
          width: 4.0
        });
      }
    });
    connected.add(order[0].id + '|' + order[1].id);

    /* Cada máquina nueva se engancha a la más cercana ya revelada. */
    order.slice(2).forEach(function (spec, index) {
      var previous = order.slice(0, index + 2);
      var parent = previous.reduce(function (best, candidate) {
        return distance(spec, candidate) < distance(spec, best) ? candidate : best;
      });
      var step = spawnStep(spec, parent);
      step.at = 0.035 + index * (0.87 / 27);
      plan.push(step);
      connected.add([parent.id, spec.id].sort().join('|'));
    });

    /* Algunos enlaces de malla evitan que el resultado sea sólo un árbol. */
    var candidates = [];
    for (var i = 0; i < order.length; i += 1) {
      for (var j = i + 1; j < order.length; j += 1) {
        var a = order[i];
        var b = order[j];
        var key = [a.id, b.id].sort().join('|');
        var d = distance(a, b);
        if (!connected.has(key) && d >= 25 && d <= 75) candidates.push([a, b]);
      }
    }
    candidates.sort(function (pairA, pairB) {
      return distance(pairA[0], pairA[1]) - distance(pairB[0], pairB[1]);
    });
    var meshCount = Math.min(6, candidates.length);
    for (var k = 0; k < meshCount; k += 1) {
      (function (pair, at) {
        plan.push({
          at: at,
          run: function (graph) {
            graph.connect(pair[0].id, pair[1].id, {
              id: pair[0].id + '--' + pair[1].id,
              accent: pair[1].accent,
              width: 2.0
            });
          }
        });
      }(candidates[Math.floor(k * candidates.length / meshCount)], 0.935 + k * 0.01));
    }

    return plan;
  }

  global.NubecitaDeviceStory = { createPlan: createPlan };
}(window));