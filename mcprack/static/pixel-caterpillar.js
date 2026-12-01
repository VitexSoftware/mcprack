// Pixel caterpillar loading mascot. API mirrors the standalone preview.
(function () {
  'use strict';

  var scene = document.getElementById('pixel-caterpillar-scene');
  var actor = document.getElementById('pixel-caterpillar-mascot');
  if (!scene || !actor) return;

  var reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  var activities = ['idle', 'eating', 'drinking', 'thinking', 'sleeping'];
  var x = 0;
  var direction = 1;
  var mode = 'crawl';
  var running = false;
  var lastTime = 0;
  var activityTimer = 0;
  var elapsed = 0;
  var frame = 0;
  var completionTimer = 0;

  function setMode(next) {
    mode = next;
    actor.className = 'pixel-caterpillar-mascot is-' + next +
      (direction < 0 ? ' facing-left' : '');
  }

  function setDirection(next) {
    direction = next;
    actor.classList.toggle('facing-left', direction < 0);
  }

  function maxX() {
    return Math.max(0, scene.clientWidth - actor.offsetWidth);
  }

  function tick(now) {
    if (!running) return;
    if (!lastTime) lastTime = now;
    var delta = Math.min(50, now - lastTime);
    lastTime = now;

    if (mode === 'crawl' && !reducedMotion.matches) {
      x += direction * delta * 0.035;
      if (x >= maxX()) {
        x = maxX();
        setDirection(-1);
      }
      if (x <= 0) {
        x = 0;
        setDirection(1);
      }
      actor.style.transform = 'translateX(' + Math.round(x) + 'px)';
    }

    if (mode === 'crawl') {
      elapsed += delta;
      if (elapsed > 5000) {
        elapsed = 0;
        setMode(activities[Math.floor(Math.random() * activities.length)]);
        activityTimer = 2600 + Math.random() * 2400;
      }
    } else {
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

  function show() {
    scene.hidden = false;
  }

  function hide() {
    scene.hidden = true;
  }

  window.pixelCaterpillar = {
    start: function () {
      window.clearTimeout(completionTimer);
      show();
      if (running) return;
      running = true;
      lastTime = 0;
      setMode(reducedMotion.matches ? 'idle' : 'crawl');
      frame = window.requestAnimationFrame(tick);
    },
    stop: function () {
      window.clearTimeout(completionTimer);
      running = false;
      window.cancelAnimationFrame(frame);
      setMode('idle');
      hide();
    },
    complete: function () {
      window.clearTimeout(completionTimer);
      running = false;
      window.cancelAnimationFrame(frame);
      setMode('celebrating');
      completionTimer = window.setTimeout(function () {
        setMode('idle');
        hide();
      }, 1100);
    },
    setActivity: function (name) {
      if (name === 'crawl' || activities.indexOf(name) >= 0 || name === 'celebrating') {
        preview(name);
      }
    }
  };

  window.addEventListener('resize', function () {
    x = Math.min(x, maxX());
    actor.style.transform = 'translateX(' + Math.round(x) + 'px)';
  });
}());
