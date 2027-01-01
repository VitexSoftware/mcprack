// Icons for scripts; same drawing as templates/_icons.html.
(function () {
  'use strict';
  var ICONS = {
    plus: 'M12 5v14M5 12h14',
    check: 'M5 13l4 4L19 7',
    x: 'M6 6l12 12M18 6L6 18',
    warning: 'M12 4l9 16H3zM12 10v4M12 17h.01',
    edit: 'M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4',
    shield: 'M12 3l8 4v5c0 5-3.5 8-8 9-4.5-1-8-4-8-9V7z',
    star: 'M12 4l2.5 5 5.5.8-4 3.9.9 5.5L12 16.6l-4.9 2.6.9-5.5-4-3.9 5.5-.8z'
  };
  var NS = 'http://www.w3.org/2000/svg';

  window.mcprackIcon = function (name) {
    var svg = document.createElementNS(NS, 'svg');
    var path = document.createElementNS(NS, 'path');
    var attrs = {viewBox: '0 0 24 24', width: '16', height: '16', 'aria-hidden': 'true',
                 focusable: 'false', 'class': 'icon icon-' + name};
    Object.keys(attrs).forEach(function (key) { svg.setAttribute(key, attrs[key]); });
    var stroke = {d: ICONS[name], fill: 'none', stroke: 'currentColor', 'stroke-width': '1.8',
                  'stroke-linecap': 'round', 'stroke-linejoin': 'round'};
    Object.keys(stroke).forEach(function (key) { path.setAttribute(key, stroke[key]); });
    svg.appendChild(path);
    return svg;
  };
}());
