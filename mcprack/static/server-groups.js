/* Named server groups on /servers.
 *
 * A group is edited in the same table of checkboxes as the subscription: while
 * the editor is open the boxes show the group, and the subscription is put back
 * untouched when it is saved or cancelled. */
(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var panel = document.getElementById('group-panel');
    var form = document.getElementById('server-selection-form');
    var table = document.getElementById('server-selection-table');
    if (!panel || !form || !table) { return; }

    var T = {};
    Object.keys(panel.dataset).forEach(function (key) {
      if (key.indexOf('t') === 0 && key.charAt(1) >= 'A' && key.charAt(1) <= 'Z') { T[key] = panel.dataset[key]; }
    });
    function tr(key, vars) {
      var text = T[key] || '';
      Object.keys(vars || {}).forEach(function (name) { text = text.split('{' + name + '}').join(vars[name]); });
      return text;
    }

    var isAdmin = panel.dataset.admin === '1';
    var groupsUrl = panel.dataset.groupsUrl;
    var csrf = panel.dataset.csrf;
    var groups = JSON.parse(panel.dataset.groups || '[]');

    var picker = document.getElementById('group-picker');
    var card = document.getElementById('group-card');
    var cardServers = document.getElementById('group-card-servers');
    var cardMeta = document.getElementById('group-card-meta');
    var urlInput = document.getElementById('group-url');
    var urlNote = document.getElementById('group-url-note');
    var editBar = document.getElementById('group-edit-bar');
    var nameInput = document.getElementById('group-name');
    var scopeBox = document.getElementById('group-scope-box');
    var scopeSelect = document.getElementById('group-scope');
    var countEl = document.getElementById('group-count');
    var message = document.getElementById('group-message');
    var saveBtn = document.getElementById('group-save');
    var saveNewBtn = document.getElementById('group-save-new');
    var deleteBtn = document.getElementById('group-delete');
    var subscribeBtn = document.getElementById('save-subscriptions');
    var subscribeNote = document.getElementById('save-subscriptions-note');

    var editing = null;      // { group: object|null } while the editor is open
    var snapshot = null;     // subscription checkboxes while editing

    function dataTable() {
      return window.jQuery && jQuery.fn.DataTable && jQuery.fn.DataTable.isDataTable(table) ?
        jQuery(table).DataTable() : null;
    }

    function boxes() {
      var listing = dataTable();
      if (listing) { return listing.$('input.server-checkbox', { page: 'all', search: 'none' }).toArray(); }
      return Array.from(table.querySelectorAll('input.server-checkbox'));
    }

    function selectedGroup() {
      var id = parseInt(picker.value, 10);
      return groups.filter(function (group) { return group.id === id; })[0] || null;
    }

    function say(text, isError) {
      message.hidden = !text;
      message.textContent = text || '';
      message.style.color = isError ? 'var(--color-error)' : 'var(--color-success)';
    }

    function renderPicker(keepId) {
      picker.replaceChildren();
      var sets = [
        [tr('tMine'), function (g) { return g.mine; }],
        [tr('tPredefined'), function (g) { return !g.mine && g.scope === 'all'; }],
        [tr('tShared'), function (g) { return !g.mine && g.scope !== 'all'; }]
      ];
      var none = document.createElement('option');
      none.value = '';
      none.textContent = '—';
      picker.appendChild(none);
      sets.forEach(function (set) {
        var items = groups.filter(set[1]);
        if (!items.length) { return; }
        var optgroup = document.createElement('optgroup');
        optgroup.label = set[0];
        items.forEach(function (group) {
          var option = document.createElement('option');
          option.value = String(group.id);
          option.textContent = group.name;
          optgroup.appendChild(option);
        });
        picker.appendChild(optgroup);
      });
      if (keepId) { picker.value = String(keepId); }
      renderCard();
    }

    function renderCard() {
      var group = selectedGroup();
      card.hidden = !group || !!editing;
      if (!group) { return; }
      cardServers.textContent = (group.server_names || []).join(', ') ||
        tr('tServers', { count: group.server_ids.length });
      var meta = [tr('tServers', { count: group.server_ids.length })];
      if (group.unavailable) { meta.push(tr('tUnavailable', { count: group.unavailable })); }
      if (!group.mine && group.owner) { meta.push(group.owner); }
      cardMeta.textContent = meta.join(' · ');
      // with OAuth the Bearer URL is the right one; without it the signed URL
      // carries the access token in its path
      var signed = group.aggregate_url_signed && group.aggregate_url_signed !== group.aggregate_url;
      urlInput.value = signed ? group.aggregate_url_signed : group.aggregate_url;
      urlNote.hidden = !signed;
      deleteBtn.hidden = !group.editable;
    }

    function setBoxes(ids) {
      var wanted = new Set(ids.map(String));
      boxes().forEach(function (box) {
        var selectable = box.dataset.selectable === '1';
        box.disabled = !selectable;
        box.checked = selectable && wanted.has(box.value);
      });
    }

    function checkedIds() {
      return boxes().filter(function (box) { return box.checked && !box.disabled; })
        .map(function (box) { return parseInt(box.value, 10); });
    }

    function updateCount() {
      countEl.textContent = tr('tSelected', { count: checkedIds().length });
    }

    function openEditor(group) {
      if (!editing) {
        snapshot = boxes().map(function (box) { return [box, box.checked, box.disabled]; });
      }
      editing = { group: group };
      form.dataset.groupEditing = '1';
      setBoxes(group ? group.server_ids : checkedIds());
      nameInput.value = group ? group.name : '';
      scopeSelect.replaceChildren();
      scopeBox.hidden = !isAdmin;
      if (isAdmin) {
        [['private', null], ['all', null]].forEach(function (pair) {
          var option = document.createElement('option');
          option.value = pair[0];
          option.textContent = pair[0] === 'all' ? tr('tPredefined') : tr('tMine');
          scopeSelect.appendChild(option);
        });
        if (group && group.scope === 'users') {
          var keep = document.createElement('option');
          keep.value = 'users';
          keep.textContent = tr('tScopeUsers');
          scopeSelect.appendChild(keep);
        }
        scopeSelect.value = group ? group.scope : 'private';
      }
      saveBtn.hidden = !(group && group.editable);
      saveNewBtn.hidden = !group;
      if (!group) { saveBtn.hidden = false; }
      editBar.hidden = false;
      card.hidden = true;
      subscribeBtn.disabled = true;
      subscribeNote.hidden = false;
      say('');
      updateCount();
      nameInput.focus();
    }

    function closeEditor() {
      if (snapshot) {
        snapshot.forEach(function (item) { item[0].checked = item[1]; item[0].disabled = item[2]; });
      }
      snapshot = null;
      editing = null;
      delete form.dataset.groupEditing;
      editBar.hidden = true;
      subscribeBtn.disabled = false;
      subscribeNote.hidden = true;
      renderCard();
    }

    function request(method, url, body) {
      return fetch(url, {
        method: method,
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf, 'Accept': 'application/json' },
        body: body ? JSON.stringify(body) : undefined
      }).then(function (response) {
        return response.json().catch(function () { return {}; }).then(function (data) {
          if (!response.ok) { throw new Error(data.error || String(response.status)); }
          return data;
        });
      });
    }

    function save(asNew) {
      var name = nameInput.value.trim();
      var ids = checkedIds();
      if (!name) { say(tr('tNeedName'), true); nameInput.focus(); return; }
      if (!ids.length) { say(tr('tNeedServer'), true); return; }
      var body = { name: name, server_ids: ids };
      var existing = editing && editing.group;
      if (isAdmin && scopeSelect.value) { body.scope = scopeSelect.value; }
      if (!isAdmin && !asNew && existing) { body.scope = existing.scope; }
      var overwrite = existing && existing.editable && !asNew;
      var call = overwrite ? request('PUT', groupsUrl + '/' + existing.id, body) : request('POST', groupsUrl, body);
      saveBtn.disabled = saveNewBtn.disabled = true;
      call.then(function (data) {
        var saved = data.preset;
        groups = groups.filter(function (group) { return group.id !== saved.id; });
        groups.push(saved);
        groups.sort(function (a, b) { return a.name.localeCompare(b.name); });
        closeEditor();
        renderPicker(saved.id);
        say(tr('tSaved'), false);
      }).catch(function (error) {
        say(tr('tFailed') + ' ' + error.message, true);
      }).then(function () {
        saveBtn.disabled = saveNewBtn.disabled = false;
      });
    }

    picker.addEventListener('change', function () { say(''); renderCard(); });
    document.getElementById('group-new').addEventListener('click', function () { openEditor(null); });
    document.getElementById('group-edit').addEventListener('click', function () {
      var group = selectedGroup();
      if (group) { openEditor(group); }
    });
    document.getElementById('group-cancel').addEventListener('click', function () { say(''); closeEditor(); });
    saveBtn.addEventListener('click', function () { save(false); });
    saveNewBtn.addEventListener('click', function () { save(true); });
    deleteBtn.addEventListener('click', function () {
      var group = selectedGroup();
      if (!group || !window.confirm(tr('tConfirmDelete', { name: group.name }))) { return; }
      request('DELETE', groupsUrl + '/' + group.id).then(function () {
        groups = groups.filter(function (item) { return item.id !== group.id; });
        renderPicker();
        say(tr('tDeleted'), false);
      }).catch(function (error) { say(tr('tFailed') + ' ' + error.message, true); });
    });
    document.getElementById('group-url-copy').addEventListener('click', function () {
      urlInput.select();
      if (navigator.clipboard) { navigator.clipboard.writeText(urlInput.value); } else { document.execCommand('copy'); }
    });
    table.addEventListener('change', function (event) {
      if (editing && event.target.classList.contains('server-checkbox')) { updateCount(); }
    });
    nameInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') { event.preventDefault(); save(false); }
    });

    renderPicker();

    // A link from the groups page (/servers?group=ID) preselects that group.
    var wanted = new URLSearchParams(window.location.search).get('group');
    if (wanted && picker.querySelector('option[value="' + wanted.replace(/[^0-9]/g, '') + '"]')) {
      picker.value = wanted.replace(/[^0-9]/g, '');
      renderCard();
      picker.scrollIntoView({ block: 'center' });
    }
  });
})();
