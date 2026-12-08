/* Script embedded into the HTML export of a chat: turns every [data-json] block
 * into a collapsible tree. No dependencies, no network. */
(function () {
  'use strict';
  var EXPAND_DEPTH = 2;

  function span(cls, text) {
    var s = document.createElement('span');
    if (cls) s.className = cls;
    s.textContent = text;
    return s;
  }
  function scalar(value) {
    if (value === null) return span('json-null', 'null');
    if (typeof value === 'string') return span('json-string', JSON.stringify(value));
    if (typeof value === 'number') return span('json-number', String(value));
    return span('json-boolean', String(value));
  }
  function label(key) {
    var frag = document.createDocumentFragment();
    if (key !== null) {
      frag.appendChild(span('json-key', JSON.stringify(String(key))));
      frag.appendChild(span('json-punctuation', ': '));
    }
    return frag;
  }
  function node(key, value, depth) {
    var isArray = Array.isArray(value);
    if (value === null || typeof value !== 'object') {
      var leaf = document.createElement('div');
      leaf.className = 'jt-leaf';
      leaf.appendChild(label(key));
      leaf.appendChild(scalar(value));
      return leaf;
    }
    var keys = Object.keys(value);
    var details = document.createElement('details');
    if (depth < EXPAND_DEPTH) details.open = true;
    var summary = document.createElement('summary');
    summary.appendChild(label(key));
    summary.appendChild(span('json-punctuation', isArray ? '[' : '{'));
    var hint = span('jt-hint', ' … ' + keys.length + (isArray ? ' items' : ' keys') + ' ');
    summary.appendChild(hint);
    summary.appendChild(span('json-punctuation', isArray ? ']' : '}'));
    details.appendChild(summary);
    keys.forEach(function (k) { details.appendChild(node(isArray ? null : k, value[k], depth + 1)); });
    details.addEventListener('toggle', function () { hint.hidden = details.open; });
    hint.hidden = details.open;
    return details;
  }

  Array.prototype.forEach.call(document.querySelectorAll('[data-json]'), function (raw) {
    var parsed;
    try { parsed = JSON.parse(raw.getAttribute('data-json')); } catch (e) { return; }
    if (parsed === null || typeof parsed !== 'object') return;
    var tree = document.createElement('div');
    tree.className = 'json-tree';
    tree.appendChild(node(null, parsed, 0));
    var toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'json-toggle';
    var showingTree = true;
    toggle.textContent = document.body.dataset.tRaw || 'Raw';
    toggle.addEventListener('click', function () {
      showingTree = !showingTree;
      tree.hidden = showingTree ? false : true;
      raw.hidden = showingTree;
      toggle.textContent = showingTree ? (document.body.dataset.tRaw || 'Raw') : (document.body.dataset.tTree || 'Tree');
    });
    raw.hidden = true;
    raw.parentNode.insertBefore(tree, raw);
    raw.parentNode.insertBefore(toggle, raw.nextSibling);
  });

  function setAll(open) {
    Array.prototype.forEach.call(document.querySelectorAll('.json-tree details'), function (d) { d.open = open; });
  }
  var expand = document.getElementById('export-expand');
  var collapse = document.getElementById('export-collapse');
  if (expand) expand.addEventListener('click', function () { setAll(true); });
  if (collapse) collapse.addEventListener('click', function () { setAll(false); });
})();
