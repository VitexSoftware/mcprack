/* Group editor on /groups: a pillbox of member servers (icon + name + remove),
 * a searchable combobox to add more, create / save / delete through
 * /servers/groups. Also the "copy aggregate URL" buttons of the cards, and
 * drag & drop of server icons between groups (/servers/groups/move). */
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
          if (!r.ok) {
            var error = new Error(data.error || String(r.status));
            error.data = data;
            throw error;
          }
          return data;
        });
      });
    }
    var byId = {};
    servers.forEach(function (s) { byId[s.id] = s; });

    var busy = false;
    var dialog = document.getElementById('group-name-dialog');
    var pageError = document.getElementById('group-drag-error');

    function groupById(id) {
      return groups.filter(function (g) { return g.id === id; })[0] || null;
    }
    function report(node, text) { node.textContent = text; node.hidden = !text; }
    function editorOpen() { return !!page.querySelector('.groups-grid .group-editor'); }

    // POST /servers/groups/move; `fail` shows the message of a refused move
    function move(body, fail) {
      busy = true;
      request('POST', d.groupsUrl + '/move', body)
        .then(function () { window.location.reload(); })
        .catch(function (e) {
          busy = false;
          if (e.data && e.data.empty) {
            if (window.confirm(tr('tConfirmEmpty', { name: groupById(body.from).name }))) {
              body.delete_empty = true;
              move(body, fail);
            } else if (dialog.open) {
              dialog.close();
            }
            return;
          }
          fail(tr('tMoveFailed') + ' ' + e.message);
        });
    }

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
    // `addServer` puts the cursor into the server search instead of the name
    function openEditor(card, group, addServer) {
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
        if (isNew) {
          var grid = card.parentNode;
          card.remove();
          if (!grid.children.length) { toggleNoGroups(false); }
        }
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
      (addServer ? pb.input : nameInput).focus();
    }

    function toggleNoGroups(hidden) {
      Array.prototype.forEach.call(page.querySelectorAll('.empty-state, #groups-mine-none'), function (n) {
        n.hidden = hidden;
      });
    }

    function openById(id, addServer) {
      var group = groups.filter(function (g) { return g.id === id; })[0];
      var card = document.querySelector('.group-card[data-group-id="' + id + '"]');
      if (group && card && group.editable) {
        openEditor(card, group, addServer);
        card.scrollIntoView({ block: 'center' });
      }
    }

    document.querySelectorAll('.group-edit-open').forEach(function (btn) {
      btn.addEventListener('click', function () { openById(parseInt(btn.dataset.groupId, 10)); });
    });
    document.querySelectorAll('.group-add').forEach(function (btn) {
      btn.addEventListener('click', function () { openById(parseInt(btn.dataset.groupId, 10), true); });
    });
    document.querySelectorAll('.group-member-remove').forEach(function (btn) {
      btn.addEventListener('click', function () {
        if (busy) { return; }
        // a reload would throw away what is being edited
        if (editorOpen()) { report(pageError, tr('tEditorOpen')); pageError.scrollIntoView({ block: 'nearest' }); return; }
        report(pageError, '');
        move({
          server_id: parseInt(btn.closest('[data-server-id]').dataset.serverId, 10),
          from: parseInt(btn.closest('.group-card').dataset.groupId, 10),
          to: null, copy: false
        }, function (text) { report(pageError, text); });
      });
    });

    var newBtn = document.getElementById('group-new');
    if (newBtn) {
      newBtn.addEventListener('click', function () {
        var grid = document.getElementById('groups-mine');
        toggleNoGroups(true);
        var card = el('article', { class: 'group-card' });
        grid.insertBefore(card, grid.firstChild);
        openEditor(card, null);
      });
    }

    document.querySelectorAll('.group-url-copy').forEach(function (btn) {
      var label = btn.textContent;
      var timer = null;
      function copied() {
        btn.textContent = btn.dataset.tCopied;
        clearTimeout(timer);
        timer = setTimeout(function () { btn.textContent = label; }, 2000);
      }
      // plain http (intranet) has no clipboard API; show the address if nothing works
      function fallback() {
        var area = el('textarea', {});
        area.value = btn.dataset.url;
        document.body.appendChild(area);
        area.select();
        var ok = document.execCommand('copy');
        area.remove();
        if (ok) { copied(); } else { window.prompt(label, btn.dataset.url); }
      }
      btn.addEventListener('click', function () {
        if (navigator.clipboard) { navigator.clipboard.writeText(btn.dataset.url).then(copied, fallback); } else { fallback(); }
      });
    });

    dragAndDrop();

    /* ---- drag & drop of server icons ---------------------------------- */
    function dragAndDrop() {
      var drag = null; // {sid, from: group or null}
      var dialogInput = dialog.querySelector('input');
      var dialogError = dialog.querySelector('[role="alert"]');
      var pending = null; // the move waiting for the new group's name

      // the request body for dropping the dragged icon on `target`, or null
      function plan(target, ctrl) {
        if (!drag || busy || editorOpen()) { return null; }
        var from = drag.from;
        var server = byId[drag.sid];
        var copy = !!from && (ctrl || !from.editable);
        var body = { server_id: drag.sid, from: from ? from.id : null, to: null, copy: copy };
        if (target.id === 'group-new') {
          return server.subscribed ? body : null;
        }
        if (target.id === 'group-unassigned') {
          if (!from || !from.editable) { return null; }
          body.copy = false;
          return body;
        }
        var to = groupById(parseInt(target.dataset.groupId, 10));
        if (!to || !to.editable || (from && from.id === to.id)) { return null; }
        var has = to.server_ids.indexOf(drag.sid) >= 0;
        if (has && (copy || !from)) { return null; }
        if (!has && !server.subscribed && to.scope !== 'all') { return null; }
        body.to = to.id;
        return body;
      }

      page.addEventListener('dragstart', function (e) {
        var chip = e.target.closest ? e.target.closest('[data-server-id]') : null;
        if (!chip) { return; }
        var sid = parseInt(chip.dataset.serverId, 10);
        var card = chip.closest('.group-card[data-group-id]');
        if (!byId[sid]) { return; }
        drag = { sid: sid, from: card ? groupById(parseInt(card.dataset.groupId, 10)) : null };
        e.dataTransfer.clearData(); // not the link's URL
        e.dataTransfer.setData('text/plain', byId[sid].name);
        e.dataTransfer.effectAllowed = 'copyMove';
        chip.classList.add('group-member-dragged');
        report(pageError, '');
      });
      page.addEventListener('dragend', function () {
        drag = null;
        Array.prototype.forEach.call(page.querySelectorAll('.drop-target, .group-member-dragged'), function (n) {
          n.classList.remove('drop-target', 'group-member-dragged');
        });
      });

      var targets = page.querySelectorAll('.group-card[data-group-id], #group-unassigned, #group-new');
      Array.prototype.forEach.call(targets, function (target) {
        function over(e) {
          var body = plan(target, e.ctrlKey || e.metaKey);
          target.classList.toggle('drop-target', !!body);
          if (!body) { return; }
          e.preventDefault();
          var keeps = body.copy || !drag.from;
          e.dataTransfer.dropEffect = keeps ? 'copy' : 'move';
        }
        target.addEventListener('dragenter', over);
        target.addEventListener('dragover', over);
        target.addEventListener('dragleave', function (e) {
          if (!target.contains(e.relatedTarget)) { target.classList.remove('drop-target'); }
        });
        target.addEventListener('drop', function (e) {
          e.preventDefault();
          var body = plan(target, e.ctrlKey || e.metaKey);
          target.classList.remove('drop-target');
          if (!body) { return; }
          if (target.id === 'group-new') {
            pending = body;
            dialogInput.value = '';
            report(dialogError, '');
            dialog.showModal();
            dialogInput.focus();
            return;
          }
          move(body, function (text) { report(pageError, text); });
        });
      });

      dialog.querySelector('form').addEventListener('submit', function (e) {
        e.preventDefault();
        var name = dialogInput.value.trim();
        if (!name) { report(dialogError, tr('tNeedName')); return; }
        if (busy) { return; }
        pending.new_name = name;
        move(pending, function (text) { report(dialogError, text); });
      });
      dialog.querySelector('.group-name-cancel').addEventListener('click', function () { dialog.close(); });
    }

    // /groups?group=ID (the old /servers?group=ID link) opens that group
    var wanted = parseInt(new URLSearchParams(window.location.search).get('group'), 10);
    if (wanted) { openById(wanted); }
  });
})();
