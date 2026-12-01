// Pixel caterpillar loading mascot: a Larentiinae (carpet moth, Geometridae)
// looper. Such larvae have three pairs of true legs behind the head and
// prolegs only on A6 and the anal segment, nothing in between, so they walk
// by "looping": the rear prolegs are pulled up right behind the front legs
// (the body is thrown into an Ω loop), then the front end stretches forward.
// At rest they stand stiff off the twig, holding on with the rear prolegs.
// The body is a chain of pixel segments laid along the current pose.
(function () {
  'use strict';

  var scene = document.getElementById('pixel-caterpillar-scene');
  var actor = document.getElementById('pixel-caterpillar-mascot');
  var body = document.getElementById('pixel-caterpillar-body');
  var props = document.getElementById('pixel-caterpillar-props');
  var shadow = document.getElementById('pixel-caterpillar-shadow');
  if (!scene || !actor || !body) return;

  var UNIT = 2;          // CSS px per SVG unit
  var VIEW_W = 34;       // SVG viewBox width
  var TAIL = 1;          // local x of the anal segment
  var GROUND = 18;       // top of a body cell lying on the twig
  var LENGTH = 26;       // tail cell to head cell, stretched out
  var MIN_SPAN = 11;     // tail to head at the top of the loop
  var STRIDE = LENGTH - MIN_SPAN;
  var FOOT = 4;          // flat part gripped at each end
  var SEGMENTS = 13;     // head + thorax + 10 abdominal segments
  var CYCLE = 1050;      // ms per stride
  var TWIG_ANGLE = 0.62; // resting "twig" posture, radians off the substrate

  var C_DARK = '#244b35';
  var C_BODY = '#65ad4b';
  var C_STRIPE = '#a5d66a';
  var C_HEAD = '#8ea24a';
  var C_EYE = '#1f1a26';

  var reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  var activities = ['idle', 'eating', 'drinking', 'thinking', 'sleeping'];
  var direction = 1;
  var strideStart = TAIL; // world x (SVG units) of the tail when a stride begins
  var tailX = TAIL;
  var gaitTime = 0;
  var mode = 'crawl';
  var modeTime = 0;
  var running = false;
  var lastTime = 0;
  var activityTimer = 0;
  var elapsed = 0;
  var frame = 0;
  var completionTimer = 0;
  var lastKey = '';

  function ease(a) {
    return a < 0.5 ? 2 * a * a : 1 - 2 * (1 - a) * (1 - a);
  }

  function humpLength(width, height) {
    var len = 0;
    var px = 0;
    var py = 0;
    for (var i = 1; i <= 24; i++) {
      var u = i / 24;
      var x = width * u;
      var y = height * Math.sin(Math.PI * u);
      len += Math.sqrt((x - px) * (x - px) + (y - py) * (y - py));
      px = x;
      py = y;
    }
    return len;
  }

  // Tail and head both gripping, `span` apart; the middle arches up.
  function loopPath(span) {
    var hump = span - 2 * FOOT;
    var need = LENGTH - 2 * FOOT;
    var height = 0;
    if (hump < need) {
      var lo = 0;
      var hi = LENGTH;
      for (var k = 0; k < 18; k++) {
        var mid = (lo + hi) / 2;
        if (humpLength(hump, mid) < need) lo = mid; else hi = mid;
      }
      height = (lo + hi) / 2;
    }
    var pts = [[TAIL, GROUND], [TAIL + FOOT, GROUND]];
    for (var i = 1; i <= 24; i++) {
      var u = i / 24;
      pts.push([TAIL + FOOT + hump * u, GROUND - height * Math.sin(Math.PI * u)]);
    }
    pts.push([TAIL + span, GROUND]);
    return pts;
  }

  // Stretched out on the twig, the front end optionally raised.
  function flatPath(lift) {
    var pts = loopPath(LENGTH);
    var from = TAIL + LENGTH - 6;
    if (lift) {
      pts = pts.map(function (p) {
        return p[0] > from ? [p[0], p[1] - lift * (p[0] - from) / 6] : p;
      });
    }
    return pts;
  }

  // Resting: rigid like a twig, held only by the rear prolegs.
  function twigPath(angle) {
    var rest = LENGTH - FOOT;
    return [
      [TAIL, GROUND],
      [TAIL + FOOT, GROUND],
      [TAIL + FOOT + rest * Math.cos(angle), GROUND - rest * Math.sin(angle)]
    ];
  }

  function sample(pts) {
    var acc = [0];
    for (var i = 1; i < pts.length; i++) {
      var dx = pts[i][0] - pts[i - 1][0];
      var dy = pts[i][1] - pts[i - 1][1];
      acc.push(acc[i - 1] + Math.sqrt(dx * dx + dy * dy));
    }
    var total = acc[acc.length - 1];
    var cells = [];
    var j = 1;
    for (var s = 0; s < SEGMENTS; s++) {
      var target = total * s / (SEGMENTS - 1);
      while (j < pts.length - 1 && acc[j] < target) j++;
      var seg = acc[j] - acc[j - 1] || 1;
      var t = Math.min(1, Math.max(0, (target - acc[j - 1]) / seg));
      cells.push([
        Math.round(pts[j - 1][0] + (pts[j][0] - pts[j - 1][0]) * t),
        Math.round(pts[j - 1][1] + (pts[j][1] - pts[j - 1][1]) * t)
      ]);
    }
    return cells;
  }

  function rect(x, y, w, h, fill) {
    return '<rect x="' + x + '" y="' + y + '" width="' + w + '" height="' + h +
      '"' + (fill ? ' fill="' + fill + '"' : '') + '/>';
  }

  function render(pts) {
    var cells = sample(pts);
    var key = cells.join(';');
    if (key === lastKey) return;
    lastKey = key;

    var head = cells[SEGMENTS - 1];
    var dark = '';
    var fill = '';
    var stripe = '';
    var legs = '';
    for (var i = 0; i < SEGMENTS - 1; i++) {
      var x = cells[i][0];
      var y = cells[i][1];
      dark += rect(x, y, 3, 3);
      fill += rect(x, y, 3, 2);
      if (i % 2 === 0) stripe += rect(x + 1, y + 1, 1, 1);
      if (i === 0 || i === 2) legs += rect(x, y + 3, 2, 1);           // anal + A6 prolegs
      if (i >= SEGMENTS - 4) legs += rect(x + 1, y + 3, 1, 1);        // thoracic legs
    }
    body.innerHTML =
      '<g fill="' + C_DARK + '">' + legs + dark + '</g>' +
      '<g fill="' + C_BODY + '">' + fill + '</g>' +
      '<g fill="' + C_STRIPE + '">' + stripe + '</g>' +
      rect(head[0], head[1] - 1, 4, 4, C_DARK) +
      rect(head[0], head[1] - 1, 3, 3, C_HEAD) +
      rect(head[0] + 2, head[1], 1, 1, C_EYE);

    if (props) {
      props.setAttribute('transform', 'translate(' + head[0] + ' ' + (head[1] - 1) + ')');
    }
    if (shadow) {
      var minX = Math.min(cells[0][0], head[0]);
      var maxX = Math.max(cells[0][0], head[0] + 4);
      shadow.setAttribute('x', minX);
      shadow.setAttribute('width', maxX - minX);
    }
  }

  function sceneUnits() {
    return scene.clientWidth / UNIT;
  }

  function place() {
    var left = direction > 0 ? tailX - TAIL : tailX - (VIEW_W - TAIL);
    actor.style.transform = 'translateX(' + Math.round(left) * UNIT + 'px)';
  }

  // Turn round in place (same footprint) when the next stride would leave the scene.
  function maybeTurn() {
    var reach = STRIDE + LENGTH + 6;
    var out = direction > 0 ?
      strideStart + reach > sceneUnits() :
      strideStart - reach < 0;
    if (out) {
      strideStart += direction * (VIEW_W - 2 * TAIL);
      direction = -direction;
      actor.classList.toggle('facing-left', direction < 0);
    }
  }

  function crawl(delta) {
    gaitTime += delta;
    while (gaitTime >= CYCLE) {
      gaitTime -= CYCLE;
      strideStart += direction * STRIDE;
      maybeTurn();
    }
    var q = gaitTime / CYCLE;
    var span;
    var shift;
    if (q < 0.45) {
      // Head holds on, the rear is pulled up behind the thoracic legs.
      var a = ease(q / 0.45);
      span = LENGTH - STRIDE * a;
      shift = STRIDE * a;
    } else if (q < 0.9) {
      // Rear prolegs hold on, the front end reaches forward.
      span = MIN_SPAN + STRIDE * ease((q - 0.45) / 0.45);
      shift = STRIDE;
    } else {
      span = LENGTH;
      shift = STRIDE;
    }
    tailX = strideStart + direction * shift;
    place();
    render(loopPath(span));
  }

  function pose(t) {
    switch (mode) {
      case 'eating': return flatPath(Math.floor(t / 140) % 2);
      case 'drinking': return flatPath(1);
      case 'thinking': return flatPath(3);
      case 'sleeping': return twigPath(TWIG_ANGLE);
      case 'celebrating':
        return loopPath(LENGTH - STRIDE * 0.7 * Math.abs(Math.sin(t * Math.PI / 250)));
      default: return flatPath(Math.floor(t / 900) % 2);
    }
  }

  function setMode(next) {
    if (mode === 'crawl' && next !== 'crawl') {
      // Settle the stride so the tail stays where it is.
      strideStart = tailX;
      gaitTime = 0;
    }
    mode = next;
    modeTime = 0;
    actor.className = 'pixel-caterpillar-mascot is-' + next +
      (direction < 0 ? ' facing-left' : '');
    draw(0);
  }

  function draw(delta) {
    if (mode === 'crawl' && !reducedMotion.matches) {
      crawl(delta);
      return;
    }
    modeTime += delta;
    place();
    render(pose(reducedMotion.matches ? 0 : modeTime));
  }

  function tick(now) {
    if (!running) return;
    if (!lastTime) lastTime = now;
    var delta = Math.min(50, now - lastTime);
    lastTime = now;

    draw(delta);

    if (mode === 'crawl') {
      elapsed += delta;
      // Only break off between strides, when the body is stretched out.
      if (elapsed > 5000 && gaitTime >= 0.9 * CYCLE) {
        elapsed = 0;
        setMode(activities[Math.floor(Math.random() * activities.length)]);
        activityTimer = 2600 + Math.random() * 2400;
      }
    } else if (mode !== 'celebrating') {
      activityTimer -= delta;
      if (activityTimer <= 0) {
        setMode('crawl');
        elapsed = 0;
      }
    }
    frame = window.requestAnimationFrame(tick);
  }

  function preview(next) {
    if (next === 'crawl') {
      activityTimer = 0;
      elapsed = 0;
      setMode('crawl');
      return;
    }
    activityTimer = 3500;
    setMode(next);
  }

  function halt() {
    running = false;
    window.cancelAnimationFrame(frame);
  }

  window.pixelCaterpillar = {
    start: function () {
      window.clearTimeout(completionTimer);
      scene.hidden = false;
      if (running && mode !== 'celebrating') return;
      halt();
      running = true;
      lastTime = 0;
      elapsed = 0;
      setMode(reducedMotion.matches ? 'idle' : 'crawl');
      frame = window.requestAnimationFrame(tick);
    },
    stop: function () {
      window.clearTimeout(completionTimer);
      halt();
      setMode('idle');
      scene.hidden = true;
    },
    complete: function () {
      window.clearTimeout(completionTimer);
      setMode('celebrating');
      if (!running) {
        running = true;
        lastTime = 0;
        frame = window.requestAnimationFrame(tick);
      }
      completionTimer = window.setTimeout(function () {
        halt();
        setMode('idle');
        scene.hidden = true;
      }, 1100);
    },
    setActivity: function (name) {
      if (name === 'crawl' || activities.indexOf(name) >= 0 || name === 'celebrating') {
        preview(name);
      }
    }
  };

  window.addEventListener('resize', function () {
    var limit = sceneUnits() - LENGTH - 6;
    if (direction > 0 && tailX > limit) {
      tailX = strideStart = Math.max(TAIL, limit);
      gaitTime = 0;
    }
    place();
  });

  setMode('idle');
}());
