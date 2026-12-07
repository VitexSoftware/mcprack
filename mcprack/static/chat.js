// mcprack web chat: the conversation lives in this tab (sessionStorage); the
// server asks the LLM and runs approved tool calls through the user's relay.
// Everything the LLM or a tool returns is inserted as text, never as HTML -
// except assistant replies, which the server renders from Markdown with raw
// HTML escaped (chat._markdown_html); the browser never builds HTML itself.
(function () {
  'use strict';
  var root = document.getElementById('chat');
  if (!root) return;
  var d = root.dataset;
  var log = document.getElementById('chat-log');
  var form = document.getElementById('chat-form');
  var input = document.getElementById('chat-input');
  var send = document.getElementById('chat-send');
  var autoRo = document.getElementById('chat-auto-readonly');
  var STORE = 'mcprack-chat-v1';
  var CHAT_KEY = STORE + '-chat-id';
  var MAX_ROUNDS = 15;
  var messages = [];
  var toolMeta = {};
  var contextLabel = document.getElementById('chat-context-label');
  var contextMeter = document.getElementById('chat-context-meter');
  var contextSegments = contextMeter.querySelectorAll('.chat-context-segment');
  var contextNote = document.getElementById('chat-context-note');
  var contextTimer;
  var contextVersion = 0;
  var artifacts = [];
  var usageBytes = 0;
  var quotaBytes = 0;
  var savedChats = {};
  var chatId = load(CHAT_KEY);
  if (!chatId) {
    chatId = window.crypto && crypto.randomUUID ? crypto.randomUUID() :
      'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
        var r = Math.random() * 16 | 0;
        return (c === 'x' ? r : (r & 3 | 8)).toString(16);
      });
    save(CHAT_KEY, chatId);
  }

  if (window.ResizeObserver) {
    new ResizeObserver(function () {
      contextMeter.style.setProperty('--chat-input-height', input.offsetHeight + 'px');
    }).observe(input);
  }

  function load(key) { try { return window.sessionStorage.getItem(key); } catch (e) { return null; } }
  function save(key, value) { try { window.sessionStorage.setItem(key, value); } catch (e) { /* private mode */ } }
  try { messages = JSON.parse(load(STORE) || '[]'); if (!Array.isArray(messages)) messages = []; } catch (e) { messages = []; }
  autoRo.checked = load(STORE + '-auto') === '1';
  autoRo.addEventListener('change', function () { save(STORE + '-auto', autoRo.checked ? '1' : '0'); });
  function persist() { save(STORE, JSON.stringify(messages)); scheduleContext(); }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function scroll() { log.scrollTop = log.scrollHeight; }
  function timestamp(value) {
    if (!value) return null;
    var parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }
  function addTime(parent, value) {
    var date = timestamp(value);
    if (!date) return;
    var time = el('time', 'chat-msg-time', date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }));
    time.dateTime = date.toISOString();
    time.title = date.toLocaleString();
    parent.appendChild(time);
  }
  function bubble(role, text, createdAt) {
    var b = el('div', 'chat-msg chat-' + role);
    var body = el('div', 'chat-msg-body', text);
    b.appendChild(body);
    if (role === 'user' || role === 'assistant' || role === 'error') addTime(b, createdAt);
    log.appendChild(b); scroll(); return b;
  }
  function highlightJson(node) {
    var text = node.textContent;
    try { JSON.parse(text); } catch (e) { return; }
    var tokenPattern = /"(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|[^"\\\u0000-\u001F])*"|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?|\b(?:true|false|null)\b|[{}\[\],:]/g;
    var fragment = document.createDocumentFragment();
    var token;
    var offset = 0;
    while ((token = tokenPattern.exec(text))) {
      if (token.index > offset) fragment.appendChild(document.createTextNode(text.slice(offset, token.index)));
      var span = el('span');
      var value = token[0];
      if (value[0] === '"') {
        span.className = /^\s*:/.test(text.slice(tokenPattern.lastIndex)) ? 'json-key' : 'json-string';
      } else if (/^-?\d/.test(value)) {
        span.className = 'json-number';
      } else if (value === 'true' || value === 'false') {
        span.className = 'json-boolean';
      } else if (value === 'null') {
        span.className = 'json-null';
      } else {
        span.className = 'json-punctuation';
      }
      span.textContent = value;
      fragment.appendChild(span);
      offset = tokenPattern.lastIndex;
    }
    if (offset < text.length) fragment.appendChild(document.createTextNode(text.slice(offset)));
    node.textContent = '';
    node.appendChild(fragment);
    node.classList.add('json-highlighted');
  }
  // html comes only from the server's Markdown renderer, never from storage
  function setHtml(b, html) {
    if (!html) return;
    var body = b.querySelector('.chat-msg-body');
    b.classList.add('markdown-body');
    if (!body) return;
    body.innerHTML = html;
    Array.prototype.forEach.call(body.querySelectorAll('a[href]'), function (a) {
      a.target = '_blank'; a.rel = 'noopener noreferrer nofollow';
    });
    Array.prototype.forEach.call(body.querySelectorAll('code.language-json'), highlightJson);
    scroll();
  }
  function busy(on) { send.disabled = on; input.disabled = on; }

  function post(url, body) {
    return fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
      credentials: 'same-origin',
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
        return data;
      });
    });
  }

  function removeArtifact(item) {
    return fetch(d.artifactsUrl + '/' + encodeURIComponent(chatId) + '/' +
      encodeURIComponent(item.id), {
      method: 'DELETE',
      headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
      credentials: 'same-origin'
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      artifacts = artifacts.filter(function (candidate) { return candidate.id !== item.id; });
      usageBytes = Math.max(0, usageBytes - (item.size || 0));
      renderArtifactList();
      updateQuotaMeter();
    });
  }

  function addArtifact(item) {
    if (!artifacts.some(function (candidate) { return candidate.id === item.id; })) {
      artifacts.push(item);
      usageBytes += item.size || 0;
      renderArtifactList();
      updateQuotaMeter();
      scheduleContext();
    }
  }

  function renderArtifactList() {
    var list = document.getElementById('chat-artifact-list');
    if (!list) return;
    list.textContent = '';
    if (!artifacts.length) {
      list.hidden = true;
      return;
    }
    list.hidden = false;
    artifacts.forEach(function (item) {
      var row = el('li', 'chat-artifact-item');
      var link = el('a', null, item.name || item.id);
      link.href = item.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      row.appendChild(link);
      row.appendChild(el('span', 'text-sm text-muted', item.id));
      var remove = el('button', 'btn btn-secondary btn-sm', d.tRemove);
      remove.type = 'button';
      remove.addEventListener('click', function () {
        remove.disabled = true;
        removeArtifact(item).catch(function (err) { remove.disabled = false; bubble('error', err.message); });
      });
      row.appendChild(remove);
      list.appendChild(row);
    });
  }

  function loadArtifacts() {
    return fetch(d.artifactsUrl + '?chat_id=' + encodeURIComponent(chatId), {
      headers: { 'Accept': 'application/json' }, credentials: 'same-origin'
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function (data) {
      artifacts = data.artifacts || [];
      usageBytes = data.usage_bytes || 0;
      quotaBytes = data.quota_bytes || 0;
      renderArtifactList();
      updateQuotaMeter();
      scheduleContext();
    });
  }

  function saveHistory() {
    var title = '';
    messages.some(function (message) {
      if (message.role !== 'user') return false;
      title = message.content.trim().slice(0, 80);
      return true;
    });
    return post(d.historyUrl + '/' + encodeURIComponent(chatId), {
      title: title, messages: messages
    }).then(function () {
      savedChats[chatId] = true;
      save(CHAT_KEY, chatId);
      return loadHistory();
    });
  }

  function readableBytes(value) {
    var units = ['B', 'KiB', 'MiB', 'GiB'];
    var amount = Math.max(0, value || 0);
    var unit = 0;
    while (amount >= 1024 && unit < units.length - 1) {
      amount /= 1024;
      unit++;
    }
    return amount.toFixed(unit ? 1 : 0) + ' ' + units[unit];
  }

  function updateQuotaMeter() {
    var label = document.getElementById('chat-quota-label');
    var meter = document.getElementById('chat-quota-meter');
    if (!label || !meter) return;
    var segments = meter.querySelectorAll('.chat-context-segment');
    if (!quotaBytes) {
      label.textContent = d.tStorageUnavailable;
      Array.prototype.forEach.call(segments, function (segment) {
        segment.classList.remove('is-lit');
      });
      meter.removeAttribute('aria-valuenow');
      return;
    }
    var percent = Math.min(100, usageBytes / quotaBytes * 100);
    label.textContent = d.tStorageValue.replace('{used}', readableBytes(usageBytes))
      .replace('{limit}', readableBytes(quotaBytes)).replace('{percent}', Math.round(percent) + '%');
    meter.setAttribute('aria-valuenow', String(Math.round(percent)));
    var lit = Math.ceil(percent / 100 * segments.length);
    Array.prototype.forEach.call(segments, function (segment, index) {
      segment.classList.toggle('is-lit', index < lit);
    });
  }

  function openHistory(chatIdToOpen) {
    return fetch(d.historyUrl + '/' + encodeURIComponent(chatIdToOpen), {
      headers: { 'Accept': 'application/json' }, credentials: 'same-origin'
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function (data) {
      chatId = chatIdToOpen;
      savedChats[chatId] = true;
      artifacts = data.artifacts || [];
      var byId = {};
      artifacts.forEach(function (item) { byId[item.id] = item; });
      messages = (data.messages || []).map(function (message) {
        if (message.artifacts) {
          message.artifacts = message.artifacts.map(function (item) {
            return byId[item.id];
          }).filter(Boolean);
        }
        return message;
      });
      save(CHAT_KEY, chatId);
      persist();
      render();
      renderArtifactList();
      input.focus();
    });
  }

  function loadHistory() {
    if (!d.historyUrl) return Promise.resolve();
    return fetch(d.historyUrl, {
      headers: { 'Accept': 'application/json' }, credentials: 'same-origin'
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function (data) {
      var retention = document.getElementById('chat-history-retention');
      if (retention) retention.value = String(data.retention_days);
      var list = document.getElementById('chat-history-list');
      if (!list) return;
      list.textContent = '';
      (data.chats || []).forEach(function (item) {
        savedChats[item.chat_id] = true;
        var row = el('li', 'chat-history-item');
        row.appendChild(el('strong', null, item.title));
        row.appendChild(el('span', 'text-sm text-muted',
          new Date(item.updated_at).toLocaleString() + ' · ' + item.message_count));
        var open = el('button', 'btn btn-secondary btn-sm', d.tOpen);
        open.type = 'button';
        open.addEventListener('click', function () {
          openHistory(item.chat_id).catch(function (err) { bubble('error', err.message); });
        });
        var remove = el('button', 'btn btn-secondary btn-sm', d.tDelete);
        remove.type = 'button';
        remove.addEventListener('click', function () {
          fetch(d.historyUrl + '/' + encodeURIComponent(item.chat_id), {
            method: 'DELETE',
            headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
            credentials: 'same-origin'
          }).then(loadHistory).catch(function (err) { bubble('error', err.message); });
        });
        row.appendChild(open);
        row.appendChild(remove);
        list.appendChild(row);
      });
    });
  }

  var artifactUpload = document.getElementById('chat-artifact-upload');
  if (artifactUpload) {
    artifactUpload.addEventListener('change', function () {
      var files = Array.prototype.slice.call(artifactUpload.files || []);
      if (!files.length) return;
      artifactUpload.disabled = true;
      files.reduce(function (pending, file) {
        return pending.then(function () {
          var form = new FormData();
          form.append('chat_id', chatId);
          form.append('file', file);
          return fetch(d.artifactUploadUrl, {
            method: 'POST',
            headers: { 'X-CSRFToken': d.csrf, 'Accept': 'application/json' },
            credentials: 'same-origin',
            body: form
          }).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (data) {
              if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
              addArtifact(data.artifact);
            });
          });
        });
      }, Promise.resolve()).then(function () {
        artifactUpload.value = '';
        artifactUpload.disabled = false;
      }).catch(function (err) {
        artifactUpload.value = '';
        artifactUpload.disabled = false;
        bubble('error', err.message);
      });
    });
  }

  function scheduleContext() {
    var version = ++contextVersion;
    clearTimeout(contextTimer);
    contextTimer = setTimeout(function () {
      var pending = messages.slice();
      var draft = input.value.trim();
      if (draft) pending.push({ role: 'user', content: draft });
      post(d.contextUrl, {
        messages: pending, chat_id: chatId,
        artifact_ids: artifacts.map(function (item) { return item.id; })
      }).then(function (res) {
        if (version !== contextVersion) return;
        var used = res.used.toLocaleString();
        var container = contextMeter.parentNode;
        container.classList.remove('is-warning', 'is-full');
        contextNote.textContent = res.note ? d.tContextIncomplete : '';
        if (res.limit === null) {
          contextLabel.textContent = d.tContextUnknown.replace('{used}', used);
          updateContextMeter(null);
          return;
        }
        var percent = Math.round(res.used / res.limit * 100);
        contextLabel.textContent = d.tContextValue.replace('{used}', used)
          .replace('{limit}', res.limit.toLocaleString()).replace('{percent}', percent + '%');
        updateContextMeter(res.used / res.limit * 100);
        if (res.used > res.limit) {
          container.classList.add('is-full');
          contextNote.textContent = (contextNote.textContent ? contextNote.textContent + ' ' : '') + d.tContextTrim;
        } else if (percent >= 80) {
          container.classList.add('is-warning');
        }
      }).catch(function () {
        if (version !== contextVersion) return;
        contextLabel.textContent = d.tContextUnavailable;
        updateContextMeter(null);
        contextMeter.parentNode.classList.remove('is-warning', 'is-full');
        contextNote.textContent = '';
      });
    }, 700);
  }

  function updateContextMeter(percent) {
    var bounded = percent === null ? 0 : Math.max(0, Math.min(100, percent));
    var lit = Math.ceil(bounded / 100 * contextSegments.length);
    Array.prototype.forEach.call(contextSegments, function (segment, index) {
      segment.classList.toggle('is-lit', index < lit);
    });
    if (percent === null) {
      contextMeter.removeAttribute('aria-valuenow');
    } else {
      contextMeter.setAttribute('aria-valuenow', String(Math.round(bounded)));
    }
  }

  function serverIcon(meta, cls) {
    if (!meta || !meta.server_icon_url) return null;
    var icon = el('img', cls || 'chat-server-icon');
    icon.src = meta.server_icon_url;
    icon.alt = '';
    icon.loading = 'lazy';
    icon.width = 20;
    icon.height = 20;
    return icon;
  }
  function toolServer(head, meta) {
    var old = head.querySelector('.chat-tool-server');
    if (old) old.remove();
    if (!meta || !meta.server_icon_url || !meta.server_page_url) return;
    var link = el('a', 'chat-tool-server');
    link.href = meta.server_page_url;
    link.title = meta.server || meta.title || '';
    if (meta.server_id !== undefined) link.dataset.serverId = String(meta.server_id);
    link.setAttribute('aria-label', link.title);
    var icon = serverIcon(meta, 'chat-tool-icon');
    if (icon) link.appendChild(icon);
    head.appendChild(link);
  }
  function toolCard(call, meta, createdAt) {
    var card = el('div', 'chat-tool');
    card.dataset.callId = call.id;
    card.dataset.toolName = call.function.name;
    var head = el('div', 'chat-tool-head');
    head.appendChild(el('strong', null, d.tTool + ': ' + ((meta && meta.title) || call.function.name)));
    toolServer(head, meta);
    if (meta && meta.read_only) head.appendChild(el('span', 'badge badge-success', d.tReadonly));
    if (meta && meta.destructive) head.appendChild(el('span', 'badge badge-error', d.tDestructive));
    card.appendChild(head);
    var args = call.function.arguments;
    try { args = JSON.stringify(JSON.parse(args || '{}'), null, 2); } catch (e) { /* show as sent */ }
    var argsPre = el('pre', 'chat-tool-args', args);
    highlightJson(argsPre);
    card.appendChild(argsPre);
    addTime(card, createdAt);
    log.appendChild(card); scroll();
    return card;
  }

  function renderArtifact(parent, item) {
    var wrap = el('div', 'chat-tool-artifact');
    if (item.mime_type && item.mime_type.indexOf('image/') === 0 && item.source === 'mcp') {
      var image = el('img', 'chat-tool-artifact-image');
      image.src = item.url;
      image.alt = item.name;
      image.loading = 'lazy';
      wrap.appendChild(image);
    }
    var link = el('a', 'chat-tool-artifact-link', item.name || item.id);
    link.href = item.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.download = item.name || '';
    wrap.appendChild(link);
    parent.appendChild(wrap);
  }

  function showResult(card, text, isError, items) {
    var details = el('details', 'chat-tool-result' + (isError ? ' is-error' : ''));
    details.appendChild(el('summary', null, isError ? d.tError : d.tResult));
    var resultPre = el('pre', null, text);
    highlightJson(resultPre);
    details.appendChild(resultPre);
    (items || []).forEach(function (item) { renderArtifact(details, item); });
    card.appendChild(details); scroll();
  }

  function setToolRunning(card, on) {
    var iconLink = card.querySelector('.chat-tool-server');
    var serverId = iconLink && iconLink.dataset.serverId;
    if (iconLink) {
      iconLink.classList.toggle('is-running', on);
      iconLink.setAttribute('aria-busy', on ? 'true' : 'false');
    }
    if (!serverId) return;
    Array.prototype.forEach.call(document.querySelectorAll('.chat-server-item'), function (item) {
      if (item.dataset.serverId === serverId) {
        item.classList.toggle('is-running', on);
        item.setAttribute('aria-busy', on ? 'true' : 'false');
      }
    });
  }

  // Ask the user (or auto-approve a read-only tool); resolves with the tool message.
  function runCall(call, meta) {
    var card = toolCard(call, meta, new Date().toISOString());
    return new Promise(function (resolve) {
      function finish(text, isError, items) {
        setToolRunning(card, false);
        showResult(card, text, isError, items);
        (items || []).forEach(addArtifact);
        resolve({
          role: 'tool', tool_call_id: call.id, content: text,
          artifacts: items || []
        });
      }
      function run(alwaysApprove) {
        actions.remove();
        setToolRunning(card, true);
        var status = el('div', 'text-sm text-muted', d.tRunning);
        card.appendChild(status);
        post(d.toolUrl, {
          name: call.function.name, arguments: call.function.arguments,
          always_approve: alwaysApprove === true, chat_id: chatId,
          artifact_ids: artifacts.map(function (item) { return item.id; })
        })
          .then(function (res) {
            if (res.always_approved && meta) meta.always_approved = true;
            status.remove(); finish(res.content, res.is_error, res.artifacts);
          })
          .catch(function (err) { status.remove(); finish('Tool call failed: ' + err.message, true); });
      }
      var actions = el('div', 'chat-tool-actions');
      var ok = el('button', 'btn btn-primary', d.tApprove); ok.type = 'button';
      var no = el('button', 'btn btn-secondary', d.tDeny); no.type = 'button';
      var always = el('button', 'btn btn-secondary', d.tAlwaysApprove); always.type = 'button';
      always.title = d.tAlwaysApproveHint;
      always.addEventListener('click', function () { run(true); });
      ok.addEventListener('click', function () { run(false); });
      no.addEventListener('click', function () { actions.remove(); finish(d.tDenied, true); });
      actions.appendChild(ok);
      // a destructive tool is approved call by call; the server refuses "always" for it too
      if (!(meta && meta.destructive)) actions.appendChild(always);
      actions.appendChild(no);
      card.appendChild(actions); scroll();
      if (meta && (meta.always_approved || (meta.read_only && autoRo.checked))) run(false); else ok.focus();
    });
  }

  // "Always run" approvals: list and revoke (vitex#265)
  var approvalsBox = document.getElementById('chat-approvals');
  var approvalsList = document.getElementById('chat-approvals-list');
  var revokeAll = document.getElementById('chat-approvals-revoke-all');
  function forgetApproval(serverId, toolName) {
    Object.keys(toolMeta).forEach(function (alias) {
      var m = toolMeta[alias];
      if (m && (serverId === null || (m.server_id === serverId && m.tool_name === toolName))) m.always_approved = false;
    });
  }
  function revoke(body) {
    return post(d.revokeUrl, body).then(function () {
      forgetApproval(body.all ? null : body.server_id, body.tool_name);
      return loadApprovals();
    }).catch(function (err) { bubble('error', err.message); });
  }
  function loadApprovals() {
    return fetch(d.approvalsUrl, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var items = (data && data.approvals) || [];
        approvalsList.textContent = '';
        revokeAll.hidden = items.length === 0;
        if (!items.length) { approvalsList.appendChild(el('li', 'text-sm text-muted', d.tNoApprovals)); return; }
        items.forEach(function (item) {
          var li = el('li', 'chat-approval');
          li.appendChild(el('span', null, item.server + ' · '));
          li.appendChild(el('code', null, item.tool_name));
          if (item.expired) li.appendChild(el('span', 'badge badge-warning', d.tApprovalExpired));
          var btn = el('button', 'btn btn-secondary btn-sm', d.tRevoke); btn.type = 'button';
          btn.addEventListener('click', function () {
            btn.disabled = true;
            revoke({ server_id: item.server_id, tool_name: item.tool_name });
          });
          li.appendChild(btn);
          approvalsList.appendChild(li);
        });
      })
      .catch(function () { /* the list is optional; the chat keeps working */ });
  }
  if (approvalsBox) {
    approvalsBox.addEventListener('toggle', function () { if (approvalsBox.open) loadApprovals(); });
    revokeAll.addEventListener('click', function () { revoke({ all: true }); });
  }

  function turn(round) {
    if (round >= MAX_ROUNDS) { bubble('note', d.tLimit); return Promise.resolve(); }
    if (window.pixelCaterpillar) window.pixelCaterpillar.start();
    return post(d.completeUrl, {
      messages: messages, chat_id: chatId,
      artifact_ids: artifacts.map(function (item) { return item.id; })
    }).then(function (res) {
      if (window.pixelCaterpillar) window.pixelCaterpillar.complete();
      if (res.note) bubble('note', res.note);
      var msg = res.message;
      msg.created_at = new Date().toISOString();
      messages.push(msg); persist();
      Object.keys(res.tools || {}).forEach(function (name) { toolMeta[name] = res.tools[name]; });
      if (res.reasoning) {
        var thought = el('details', 'chat-reasoning');
        thought.appendChild(el('summary', null, d.tReasoning));
        thought.appendChild(el('pre', null, res.reasoning));
        log.appendChild(thought); scroll();
      }
      if (msg.content) setHtml(bubble('assistant', msg.content, msg.created_at), res.content_html);
      if (!msg.tool_calls || !msg.tool_calls.length) return null;
      // one after another, in the order the model asked
      return msg.tool_calls.reduce(function (p, call) {
        return p.then(function () {
          return runCall(call, (res.tools || {})[call.function.name]).then(function (toolMsg) {
            toolMsg.created_at = new Date().toISOString();
            messages.push(toolMsg); persist();
          });
        });
      }, Promise.resolve()).then(function () { return turn(round + 1); });
    }).catch(function (err) {
      if (window.pixelCaterpillar) window.pixelCaterpillar.stop();
      bubble('error', err.message, new Date().toISOString());
    });
  }

  // Stored replies are shown as text first, then rendered by the server again.
  function renderStored(bubbles) {
    if (!bubbles.length || !d.renderUrl) return;
    post(d.renderUrl, { texts: bubbles.map(function (b) { return b.text; }) }).then(function (res) {
      (res.html || []).forEach(function (html, i) {
        if (bubbles[i] && bubbles[i].node.isConnected) setHtml(bubbles[i].node, html);
      });
    }).catch(function () { /* keep the plain text */ });
  }

  function render() {
    log.textContent = '';
    if (!messages.length) { bubble('note', d.tEmpty); return; }
    var replies = [];
    messages.forEach(function (m) {
      if (m.role === 'user') bubble('user', m.content, m.created_at);
      else if (m.role === 'assistant') {
        if (m.content) replies.push({ node: bubble('assistant', m.content, m.created_at), text: m.content });
        (m.tool_calls || []).forEach(function (c) { toolCard(c, toolMeta[c.function.name], m.created_at); });
      } else if (m.role === 'tool') {
        var match = Array.prototype.filter.call(log.querySelectorAll('.chat-tool'), function (c) {
          return c.dataset.callId === m.tool_call_id;
        });
        if (match.length) showResult(match[0], m.content, false, m.artifacts);
      }
    });
    renderStored(replies);
  }

  function renderServerStrip(data) {
    var strip = document.getElementById('chat-server-strip');
    if (!strip) return;
    Array.prototype.forEach.call(strip.querySelectorAll('.chat-server-item'), function (node) {
      node.remove();
    });
    // Only the user's subscribed servers: every available one made the strip unreadable.
    (data.servers || []).filter(function (server) { return server.selected; }).forEach(function (server) {
      var link = el('a', 'chat-server-item is-' + server.state);
      link.href = server.page_url;
      link.title = server.label + ': ' + server.status_label;
      link.dataset.serverId = String(server.id);
      link.setAttribute('aria-label', link.title);
      var icon = serverIcon({
        server_icon_url: server.icon_url,
        server: server.label
      });
      if (icon) link.appendChild(icon);
      link.appendChild(el('span', 'visually-hidden', server.label));
      strip.appendChild(link);
    });
  }

  function hydrateToolCards() {
    Array.prototype.forEach.call(log.querySelectorAll('.chat-tool'), function (card) {
      var meta = toolMeta[card.dataset.toolName];
      if (!meta) return;
      var head = card.querySelector('.chat-tool-head');
      if (!head) return;
      var title = head.querySelector('strong');
      if (title) title.textContent = d.tTool + ': ' + (meta.title || card.dataset.toolName);
      toolServer(head, meta);
      if (meta.read_only && !head.querySelector('.badge-success')) {
        head.appendChild(el('span', 'badge badge-success', d.tReadonly));
      }
    });
  }

  function loadServerData() {
    if (!d.serversUrl) return;
    fetch(d.serversUrl, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (data) {
        (data.tools || []).forEach(function (tool) { toolMeta[tool.name] = tool; });
        renderServerStrip(data);
        hydrateToolCards();
        if (data.note) bubble('note', data.note);
        var count = document.getElementById('chat-tool-count');
        if (count && data.tools) {
          var serverCount = new Set(data.tools.map(function (tool) { return tool.server_id; })).size;
          count.textContent = d.tToolsSummary.replace('{tools}', data.tools.length)
            .replace('{servers}', serverCount).replace('{selected}', (data.default || []).length);
        }
      }).catch(function () {
        var count = document.getElementById('chat-tool-count');
        if (count) count.textContent = d.tToolsUnavailable;
      });
  }

  function download(content, mime, extension) {
    var url = URL.createObjectURL(new Blob([content], { type: mime }));
    var anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = 'mcprack-chat-' + new Date().toISOString().slice(0, 10) + '.' + extension;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  }
  function markdownExport() {
    var lines = ['# ' + d.tExportTitle, ''];
    messages.forEach(function (message) {
      var date = timestamp(message.created_at);
      var heading = message.role === 'user' ? 'User' : (message.role === 'tool' ? 'Tool result' : 'Assistant');
      if (date) heading += ' - ' + date.toLocaleString();
      lines.push('## ' + heading, '', message.content || '');
      (message.tool_calls || []).forEach(function (call) {
        var meta = toolMeta[call.function.name] || {};
        lines.push('', '### Tool call: ' + (meta.title || call.function.name), '', '```json',
          call.function.arguments || '{}', '```');
      });
      lines.push('');
    });
    return lines.join('\n');
  }

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var text = input.value.trim();
    if ((!text && !artifacts.length) || send.disabled) return;
    if (!text) text = 'Process the attached file' + (artifacts.length > 1 ? 's' : '') + '.';
    if (!messages.length) log.textContent = '';
    input.value = '';
    var userMessage = { role: 'user', content: text, created_at: new Date().toISOString() };
    messages.push(userMessage); persist();
    bubble('user', text, userMessage.created_at);
    busy(true);
    turn(0).then(function () {
      var update = savedChats[chatId] ? saveHistory() : Promise.resolve();
      return update.then(function () { busy(false); input.focus(); });
    }).catch(function (err) {
      bubble('error', err.message);
      busy(false);
      input.focus();
    });
  });
  input.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); form.requestSubmit(); }
  });
  input.addEventListener('input', scheduleContext);
  document.getElementById('chat-new').addEventListener('click', function () {
    var previousChatId = chatId;
    fetch(d.artifactsUrl + '/' + encodeURIComponent(previousChatId), {
      method: 'DELETE',
      headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
      credentials: 'same-origin'
    }).catch(function () { /* saved chats keep their files */ });
    messages = [];
    artifacts = [];
    chatId = window.crypto && crypto.randomUUID ? crypto.randomUUID() :
      'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
        var r = Math.random() * 16 | 0;
        return (c === 'x' ? r : (r & 3 | 8)).toString(16);
      });
    save(CHAT_KEY, chatId);
    persist();
    render();
    renderArtifactList();
    input.focus();
  });
  document.getElementById('chat-download-md').addEventListener('click', function () {
    download(markdownExport(), 'text/markdown;charset=utf-8', 'md');
  });
  document.getElementById('chat-download-json').addEventListener('click', function () {
    download(JSON.stringify({
      format: 'mcprack-chat',
      version: 1,
      exported_at: new Date().toISOString(),
      messages: messages
    }, null, 2), 'application/json;charset=utf-8', 'json');
  });
  document.getElementById('chat-save').addEventListener('click', function () {
    saveHistory().catch(function (err) { bubble('error', err.message); });
  });
  var historyRetention = document.getElementById('chat-history-retention');
  if (historyRetention) {
    historyRetention.addEventListener('change', function () {
      post(d.historySettingsUrl, { retention_days: Number(historyRetention.value) })
        .then(loadHistory)
        .catch(function (err) { bubble('error', err.message); });
    });
  }

  render();
  loadServerData();
  loadArtifacts().catch(function (err) { bubble('error', err.message); });
  loadHistory().catch(function (err) { bubble('error', err.message); });
  scheduleContext();
  input.focus();
})();
