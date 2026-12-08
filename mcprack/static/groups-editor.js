/* Group editor on /groups: a pillbox of member servers (icon + name + remove),
 * a searchable combobox to add more, create / save / delete through
 * /servers/groups. Also the "copy aggregate URL" buttons of the cards. */
(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var page = document.getElementById('groups-page');
    if (!page) { return; }
    var d = page.dataset;
    var isAdmin = d.admin === '1';
    var groups = JSON.parse(d.groups || '[]');
    var servers = JSON.parse(d.servers || '[]');
    var uid = 0;

    function tr(key, vars) {
      var text = d[key] || '';
      Object.keys(vars || {}).forEach(function (n) { text = text.split('{' + n + '}').join(vars[n]); });
      return text;
    }
    function el(tag, attrs, children) {
      var node = document.createElement(tag);
      Object.keys(attrs || {}).forEach(function (k) {
        if (k === 'text') { node.textContent = attrs[k]; } else { node.setAttribute(k, attrs[k]); }
      });
      (children || []).forEach(function (c) { node.appendChild(c); });
      return node;
    }
    function request(method, url, body) {
      return fetch(url, {
        method: method, credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': d.csrf, 'Accept': 'application/json' },
        body: body ? JSON.stringify(body) : undefined
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (data) {
          if (!r.ok) { throw new Error(data.error || String(r.status)); }
          return data;
        });
      });
    }
    var byId = {};
    servers.forEach(function (s) { byId[s.id] = s; });

    /* ---- pillbox ------------------------------------------------------- */
    function pillbox(ids, getScope) {
      var id = ++uid;
      var chips = el('span', { class: 'pillbox-chips' });
      var input = el('input', {
        type: 'text', class: 'pillbox-input', autocomplete: 'off', role: 'combobox',
        'aria-expanded': 'false', 'aria-controls': 'pb-list-' + id, 'aria-autocomplete': 'list',
        'aria-label': tr('tAdd'), placeholder: tr('tAdd')
      });
      var list = el('ul', { class: 'pillbox-list', id: 'pb-list-' + id, role: 'listbox', hidden: '' });
      var box = el('div', { class: 'pillbox' }, [chips, input, list]);
      var active = -1;
      var shown = [];

      function chip(sid) {
        var s = byId[sid];
        if (!s) { return null; }
        var remove = el('button', { type: 'button', class: 'pill-remove',
          title: tr('tRemove', { name: s.name }), 'aria-label': tr('tRemove', { name: s.name }), text: '×' });
        remove.addEventListener('click', function (e) {
          e.stopPropagation();
          ids.splice(ids.indexOf(sid), 1);
          draw(); input.focus();
        });
        return el('span', { class: s.subscribed ? 'pill' : 'pill pill-inactive', title: s.subscribed ? '' : tr('tNotSubscribed') }, [
          el('img', { src: s.icon, alt: '', width: '20', height: '20' }),
          el('span', { class: 'pill-name', text: s.name }),
          remove
        ]);
      }
      function draw() {
        chips.replaceChildren();
        ids.forEach(function (sid) { var c = chip(sid); if (c) { chips.appendChild(c); } });
        if (!list.hidden) { openList(); }
      }
      function closeList() {
        list.hidden = true; active = -1;
        input.setAttribute('aria-expanded', 'false');
        input.removeAttribute('aria-activedescendant');
      }
      function highlight(i) {
        active = i;
        Array.prototype.forEach.call(list.children, function (li, n) {
          li.setAttribute('aria-selected', n === i ? 'true' : 'false');
          if (n === i) { input.setAttribute('aria-activedescendant', li.id); li.scrollIntoView({ block: 'nearest' }); }
        });
      }
      function add(sid) {
        if (ids.indexOf(sid) < 0) { ids.push(sid); }
        input.value = '';
        draw(); openList(); input.focus();
      }
      function openList() {
        var q = input.value.trim().toLowerCase();
        shown = servers.filter(function (s) {
          return (s.subscribed || getScope() === 'all') && ids.indexOf(s.id) < 0 && (!q || s.name.toLowerCase().indexOf(q) >= 0);
        });
        list.replaceChildren();
        shown.forEach(function (s, n) {
          var li = el('li', { role: 'option', id: 'pb-' + id + '-' + n, 'aria-selected': 'false' }, [
            el('img', { src: s.icon, alt: '', width: '24', height: '24', loading: 'lazy' }),
            el('span', { text: s.name })
          ]);
          // mousedown, not click: the input must not lose focus first
          li.addEventListener('mousedown', function (e) { e.preventDefault(); add(s.id); });
          list.appendChild(li);
        });
        if (!shown.length) {
          var anySubscribed = servers.some(function (s) { return s.subscribed; }) || getScope() === 'all';
          list.appendChild(el('li', { class: 'pillbox-empty', text: anySubscribed ? tr('tNoMatch') : tr('tNoSubscribed') }));
        }
        list.hidden = false;
        input.setAttribute('aria-expanded', 'true');
        highlight(shown.length ? 0 : -1);
      }
      input.addEventListener('focus', openList);
      input.addEventListener('input', openList);
      input.addEventListener('blur', closeList);
      input.addEventListener('keydown', function (e) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (list.hidden) { openList(); } else if (shown.length) { highlight((active + 1) % shown.length); }
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          if (shown.length) { highlight((active - 1 + shown.length) % shown.length); }
        } else if (e.key === 'Enter') {
          if (!list.hidden && shown[active]) { e.preventDefault(); add(shown[active].id); }
        } else if (e.key === 'Escape') {
          if (!list.hidden) { e.preventDefault(); e.stopPropagation(); closeList(); }
        } else if (e.key === 'Backspace' && !input.value && ids.length) {
          ids.pop(); draw();
        }
      });
      box.addEventListener('click', function () { input.focus(); });
      draw();
      return { node: box, input: input };
    }

    /* ---- editor (existing card or a new one) -------------------------- */
    function openEditor(card, group) {
      if (card.querySelector('.group-editor')) { return; }
      var isNew = !group;
      var ids = isNew ? [] : group.server_ids.slice();
      var nameInput = el('input', { type: 'text', class: 'form-control', maxlength: '100',
        'aria-label': tr('tName'), placeholder: tr('tName') });
      nameInput.value = isNew ? '' : group.name;
      var scope = null;
      var pb = pillbox(ids, function () { return scope ? scope.value : (isNew ? 'private' : group.scope); });
      var msg = el('p', { class: 'text-sm', role: 'alert', hidden: '' });
      var save = el('button', { type: 'button', class: 'btn btn-primary', text: tr('tSave') });
      var cancel = el('button', { type: 'button', class: 'btn btn-secondary', text: tr('tCancel') });
      var del = el('button', { type: 'button', class: 'btn btn-danger', text: tr('tDelete') });
      var fields = [nameInput, pb.node];
      if (isAdmin && (isNew || group.scope !== 'users')) {
        scope = el('select', { class: 'form-control', 'aria-label': tr('tVisibleTo') }, [
          el('option', { value: 'private', text: tr('tMine') }),
          el('option', { value: 'all', text: tr('tPredefined') })
        ]);
        scope.value = isNew ? 'private' : group.scope;
        fields.push(scope);
      }
      function say(text) { msg.hidden = !text; msg.textContent = text || ''; msg.style.color = 'var(--color-error)'; }

      var buttons = [save, cancel];
      if (!isNew && group.editable) { buttons.push(del); }
      var editor = el('div', { class: 'group-editor' },
        fields.concat([msg, el('div', { class: 'group-actions' }, buttons)]));
      card.appendChild(editor);
      Array.prototype.forEach.call(card.querySelectorAll('.group-view'), function (n) { n.hidden = true; });

      function close() {
        editor.remove();
        Array.prototype.forEach.call(card.querySelectorAll('.group-view'), function (n) { n.hidden = false; });
        if (isNew) { card.remove(); }
      }
      cancel.addEventListener('click', close);
      editor.addEventListener('keydown', function (e) { if (e.key === 'Escape') { close(); } });
      save.addEventListener('click', function () {
        var name = nameInput.value.trim();
        if (!name) { say(tr('tNeedName')); nameInput.focus(); return; }
        if (!ids.length) { say(tr('tNeedServer')); pb.input.focus(); return; }
        var body = { name: name, server_ids: ids };
        if (scope) { body.scope = scope.value; } else if (!isNew) { body.scope = group.scope; }
        save.disabled = true;
        var call = isNew ? request('POST', d.groupsUrl, body)
                         : request('PUT', d.groupsUrl + '/' + group.id, body);
        call.then(function () { window.location.reload(); })
          .catch(function (e) { say(tr('tFailed') + ' ' + e.message); save.disabled = false; });
      });
      del.addEventListener('click', function () {
        if (!window.confirm(tr('tConfirmDelete', { name: group.name }))) { return; }
        request('DELETE', d.groupsUrl + '/' + group.id)
          .then(function () { window.location.reload(); })
          .catch(function (e) { say(tr('tFailed') + ' ' + e.message); });
      });
      nameInput.focus();
    }

    function openById(id) {
      var group = groups.filter(function (g) { return g.id === id; })[0];
      var card = document.querySelector('.group-card[data-group-id="' + id + '"]');
      if (group && card && group.editable) {
        openEditor(card, group);
        card.scrollIntoView({ block: 'center' });
      }
    }

    document.querySelectorAll('.group-edit-open').forEach(function (btn) {
      btn.addEventListener('click', function () { openById(parseInt(btn.dataset.groupId, 10)); });
    });

    var newBtn = document.getElementById('group-new');
    if (newBtn) {
      newBtn.addEventListener('click', function () {
        var grid = document.querySelector('.groups-grid');
        if (!grid) {
          grid = el('div', { class: 'groups-grid' });
          page.appendChild(grid);
          var empty = page.querySelector('.empty-state');
          if (empty) { empty.hidden = true; }
        }
        var card = el('article', { class: 'group-card' });
        grid.insertBefore(card, grid.firstChild);
        openEditor(card, null);
      });
    }

    document.querySelectorAll('.group-url-copy').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var input = btn.parentNode.querySelector('input');
        input.select();
        if (navigator.clipboard) { navigator.clipboard.writeText(input.value); } else { document.execCommand('copy'); }
      });
    });

    // /groups?group=ID (the old /servers?group=ID link) opens that group
    var wanted = parseInt(new URLSearchParams(window.location.search).get('group'), 10);
    if (wanted) { openById(wanted); }
  });
})();
