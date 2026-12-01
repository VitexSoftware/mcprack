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
  var MAX_ROUNDS = 15;
  var messages = [];

  function load(key) { try { return window.sessionStorage.getItem(key); } catch (e) { return null; } }
  function save(key, value) { try { window.sessionStorage.setItem(key, value); } catch (e) { /* private mode */ } }
  try { messages = JSON.parse(load(STORE) || '[]'); if (!Array.isArray(messages)) messages = []; } catch (e) { messages = []; }
  autoRo.checked = load(STORE + '-auto') === '1';
  autoRo.addEventListener('change', function () { save(STORE + '-auto', autoRo.checked ? '1' : '0'); });
  function persist() { save(STORE, JSON.stringify(messages)); }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function scroll() { log.scrollTop = log.scrollHeight; }
  function bubble(role, text) {
    var b = el('div', 'chat-msg chat-' + role, text);
    log.appendChild(b); scroll(); return b;
  }
  // html comes only from the server's Markdown renderer, never from storage
  function setHtml(b, html) {
    if (!html) return;
    b.classList.add('markdown-body');
    b.innerHTML = html;
    Array.prototype.forEach.call(b.querySelectorAll('a[href]'), function (a) {
      a.target = '_blank'; a.rel = 'noopener noreferrer nofollow';
    });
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

  function toolCard(call, meta) {
    var card = el('div', 'chat-tool');
    card.dataset.callId = call.id;
    var head = el('div', 'chat-tool-head');
    head.appendChild(el('strong', null, d.tTool + ': ' + ((meta && meta.title) || call.function.name)));
    if (meta && meta.read_only) head.appendChild(el('span', 'badge badge-success', d.tReadonly));
    card.appendChild(head);
    var args = call.function.arguments;
    try { args = JSON.stringify(JSON.parse(args || '{}'), null, 2); } catch (e) { /* show as sent */ }
    card.appendChild(el('pre', 'chat-tool-args', args));
    log.appendChild(card); scroll();
    return card;
  }

  function showResult(card, text, isError) {
    var details = el('details', 'chat-tool-result' + (isError ? ' is-error' : ''));
    details.appendChild(el('summary', null, isError ? d.tError : d.tResult));
    details.appendChild(el('pre', null, text));
    card.appendChild(details); scroll();
  }

  // Ask the user (or auto-approve a read-only tool); resolves with the tool message.
  function runCall(call, meta) {
    var card = toolCard(call, meta);
    return new Promise(function (resolve) {
      function finish(text, isError) {
        showResult(card, text, isError);
        resolve({ role: 'tool', tool_call_id: call.id, content: text });
      }
      function run() {
        actions.remove();
        var status = el('div', 'text-sm text-muted', d.tRunning);
        card.appendChild(status);
        post(d.toolUrl, { name: call.function.name, arguments: call.function.arguments })
          .then(function (res) { status.remove(); finish(res.content, res.is_error); })
          .catch(function (err) { status.remove(); finish('Tool call failed: ' + err.message, true); });
      }
      var actions = el('div', 'chat-tool-actions');
      var ok = el('button', 'btn btn-primary', d.tApprove); ok.type = 'button';
      var no = el('button', 'btn btn-secondary', d.tDeny); no.type = 'button';
      ok.addEventListener('click', run);
      no.addEventListener('click', function () { actions.remove(); finish(d.tDenied, true); });
      actions.appendChild(ok); actions.appendChild(no);
      card.appendChild(actions); scroll();
      if (meta && meta.read_only && autoRo.checked) run(); else ok.focus();
    });
  }

  function turn(round) {
    if (round >= MAX_ROUNDS) { bubble('note', d.tLimit); return Promise.resolve(); }
    var thinking = bubble('note', d.tThinking);
    return post(d.completeUrl, { messages: messages }).then(function (res) {
      thinking.remove();
      if (res.note) bubble('note', res.note);
      var msg = res.message;
      messages.push(msg); persist();
      if (res.reasoning) {
        var thought = el('details', 'chat-reasoning');
        thought.appendChild(el('summary', null, d.tReasoning));
        thought.appendChild(el('pre', null, res.reasoning));
        log.appendChild(thought); scroll();
      }
      if (msg.content) setHtml(bubble('assistant', msg.content), res.content_html);
      if (!msg.tool_calls || !msg.tool_calls.length) return null;
      // one after another, in the order the model asked
      return msg.tool_calls.reduce(function (p, call) {
        return p.then(function () {
          return runCall(call, (res.tools || {})[call.function.name]).then(function (toolMsg) {
            messages.push(toolMsg); persist();
          });
        });
      }, Promise.resolve()).then(function () { return turn(round + 1); });
    }).catch(function (err) {
      thinking.remove();
      bubble('error', err.message);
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
      if (m.role === 'user') bubble('user', m.content);
      else if (m.role === 'assistant') {
        if (m.content) replies.push({ node: bubble('assistant', m.content), text: m.content });
        (m.tool_calls || []).forEach(function (c) { toolCard(c, null); });
      } else if (m.role === 'tool') {
        var match = Array.prototype.filter.call(log.querySelectorAll('.chat-tool'), function (c) {
          return c.dataset.callId === m.tool_call_id;
        });
        if (match.length) showResult(match[0], m.content, false);
      }
    });
    renderStored(replies);
  }

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var text = input.value.trim();
    if (!text || send.disabled) return;
    if (!messages.length) log.textContent = '';
    input.value = '';
    messages.push({ role: 'user', content: text }); persist();
    bubble('user', text);
    busy(true);
    turn(0).then(function () { busy(false); input.focus(); });
  });
  input.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); form.requestSubmit(); }
  });
  document.getElementById('chat-new').addEventListener('click', function () {
    messages = []; persist(); render(); input.focus();
  });

  fetch(d.toolsUrl, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (data) {
      if (data && data.tools) document.getElementById('chat-tool-count').textContent = '(' + data.tools.length + ')';
    }).catch(function () {});

  render();
  input.focus();
})();
