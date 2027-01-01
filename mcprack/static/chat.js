// mcprack web chat: the server owns the conversation (ChatHistory, resumed via
// /chat/api/history); only UI preferences stay in the browser. The server asks
// the LLM and runs approved tool calls through the user's relay.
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
  // The tab belongs to one account. After a sign-out in the same tab nothing
  // of the previous user may be shown - or autosaved under the new account.
  try {
    if (window.sessionStorage.getItem(STORE + '-user') !== String(d.userId)) {
      for (var stale = window.sessionStorage.length - 1; stale >= 0; stale--) {
        var staleKey = window.sessionStorage.key(stale);
        if (staleKey && staleKey.indexOf(STORE) === 0) window.sessionStorage.removeItem(staleKey);
      }
      try { window.localStorage.removeItem(STORE + '-preset'); } catch (e) { /* private mode */ }
      window.sessionStorage.setItem(STORE + '-user', String(d.userId));
    }
  } catch (e) { /* private mode */ }
  var messages = [];
  var toolMeta = {};
  var contextLabel = document.getElementById('chat-context-label');
  var contextMeter = document.getElementById('chat-context-meter');
  var contextSegments = contextMeter.querySelectorAll('.chat-context-segment');
  var contextNote = document.getElementById('chat-context-note');
  var contextTimer;
  var contextVersion = 0;
  var artifacts = [];
  var pendingArtifacts = [];
  var usageBytes = 0;
  var quotaBytes = 0;
  var savedChats = {};
  // The chat session sidebar: the last /api/history payload, the search
  // filter and whether selection (bulk delete) mode is on.
  var historyItems = [];
  var historyActiveId = null;
  var historyManaging = false;
  var historySearch = '';
  var resumedOnce = false;
  // The conversation lives on the server. chatRevision is the version this
  // tab last saw; a save with an older one is refused (chat.history_item).
  var chatRevision = 0;
  var hydrating = false;      // applying a server payload: do not save it back
  var inTurn = false;         // an LLM/tool round is running
  var pendingConflict = false;
  var saveTimer = null;
  var saveWanted = false;
  var saving = false;
  var saveChain = Promise.resolve();
  var conflictRetries = 0;
  var USAGE_KEY = STORE + '-usage';
  var toolServers = null;  // servers the model picked for the current turn
  // Servers the user left out of this tab's chat (a click on the strip) to
  // free room in a small context window; kept for the tab, not per chat.
  var EXCLUDED_KEY = STORE + '-excluded';
  var excluded = {};
  // Servers of a reopened chat whose group was changed or deleted: the
  // preset id is preferred, this snapshot is the fallback (null = all).
  var chatServers = null;
  // Named server groups: the chat starts with one of them (or with all the
  // user's servers); the choice is kept for the browser.
  var presets = [];
  try { presets = JSON.parse(d.presets || '[]') || []; } catch (e) { presets = []; }
  var presetSelect = document.getElementById('chat-preset');
  var PRESET_KEY = STORE + '-preset';
  var activePreset = '';
  function findPreset(id) {
    for (var i = 0; i < presets.length; i++) if (String(presets[i].id) === String(id)) return presets[i];
    return null;
  }
  try {
    var storedPreset = window.localStorage.getItem(PRESET_KEY);
    if (storedPreset && findPreset(storedPreset)) activePreset = storedPreset;
  } catch (e) { activePreset = ''; }
  // A link from the groups page (/chat/?group=ID) opens that group.
  if (d.initialPreset && findPreset(d.initialPreset)) {
    activePreset = String(d.initialPreset);
    try { window.localStorage.setItem(PRESET_KEY, activePreset); } catch (e) { /* private mode */ }
  }
  if (d.initialPreset && window.history && history.replaceState) {
    try {
      var cleaned = new URL(window.location.href);
      cleaned.searchParams.delete('group');
      history.replaceState(null, '', cleaned.pathname + cleaned.search + cleaned.hash);
    } catch (e) { /* keep the URL */ }
  }
  if (presetSelect) presetSelect.value = activePreset;
  // "Test in a new chat" from a server's page: this chat has that server only,
  // and the page says itself whether one of its tools really ran.
  var diagnosis = null;
  var onlyOption = null;
  try { diagnosis = JSON.parse(d.diagnosis || 'null'); } catch (e) { diagnosis = null; }
  if (diagnosis) {
    activePreset = '';
    chatServers = [diagnosis.server_id];
    if (presetSelect) {
      onlyOption = document.createElement('option');
      onlyOption.value = 'only';
      onlyOption.textContent = d.tOnlyServer;
      presetSelect.appendChild(onlyOption);
      presetSelect.value = 'only';
    }
  }
  function dropOnlyOption() {
    if (onlyOption) { onlyOption.remove(); onlyOption = null; }
  }
  function shownPreset() { return onlyOption ? 'only' : activePreset; }
  // ids of the active group, or null when all the user's servers are in play
  function scopeIds() {
    var preset = activePreset ? findPreset(activePreset) : null;
    return preset ? preset.server_ids : chatServers;
  }
  function newChatId() {
    return window.crypto && crypto.randomUUID ? crypto.randomUUID() :
      'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
        var r = Math.random() * 16 | 0;
        return (c === 'x' ? r : (r & 3 | 8)).toString(16);
      });
  }
  // A draft id until /api/history says which chat this user left (or the user
  // sends the first message). Nothing about it is kept in the browser.
  var chatId = newChatId();

  if (window.ResizeObserver) {
    new ResizeObserver(function () {
      contextMeter.style.setProperty('--chat-input-height', input.offsetHeight + 'px');
    }).observe(input);
  }

  function load(key) { try { return window.sessionStorage.getItem(key); } catch (e) { return null; } }
  function save(key, value) { try { window.sessionStorage.setItem(key, value); } catch (e) { /* private mode */ } }
  try {
    (JSON.parse(load(EXCLUDED_KEY) || '[]') || []).forEach(function (id) { excluded[String(id)] = true; });
  } catch (e) { excluded = {}; }
  autoRo.checked = load(STORE + '-auto') === '1';
  autoRo.addEventListener('change', function () { save(STORE + '-auto', autoRo.checked ? '1' : '0'); });
  function persist() { scheduleContext(); requestSave(); }

  // Model and reasoning the user picked; kept across tabs and chats
  // (localStorage) and sent with every LLM request. An unknown stored value
  // falls back to the default model / the model's own reasoning default.
  var models = [];
  try { models = JSON.parse(d.models || '[]') || []; } catch (e) { models = []; }
  var modelSelect = document.getElementById('chat-model');
  var reasoningBox = document.getElementById('chat-reasoning-box');
  var thinkingBox = document.getElementById('chat-thinking');
  var effortBox = document.getElementById('chat-effort-box');
  var effortSelect = document.getElementById('chat-effort');
  var MODEL_KEY = STORE + '-model';
  var THINKING_KEY = STORE + '-thinking';
  var EFFORT_KEY = STORE + '-effort';
  function loadPref(key) { try { return window.localStorage.getItem(key); } catch (e) { return null; } }
  function savePref(key, value) { try { window.localStorage.setItem(key, value); } catch (e) { /* private mode */ } }
  var skillCheckboxes = document.querySelectorAll('.chat-skill-checkbox');
  var SKILLS_KEY = STORE + '-skills-' + d.userId;
  var selectedSkills = [];
  try {
    var storedSkills = JSON.parse(window.localStorage.getItem(SKILLS_KEY) || '[]');
    if (Array.isArray(storedSkills)) {
      selectedSkills = storedSkills.filter(function (id) { return typeof id === 'string'; }).slice(0, 5);
    }
  } catch (e) { selectedSkills = []; }
  function updateSkillSelection(refreshContext) {
    selectedSkills = Array.prototype.filter.call(skillCheckboxes, function (checkbox) { return checkbox.checked; })
      .map(function (checkbox) { return checkbox.value; });
    try { window.localStorage.setItem(SKILLS_KEY, JSON.stringify(selectedSkills)); } catch (e) { /* private mode */ }
    Array.prototype.forEach.call(skillCheckboxes, function (checkbox) {
      checkbox.disabled = !checkbox.checked && selectedSkills.length >= 5;
    });
    var count = document.getElementById('chat-skill-count');
    if (count) {
      count.textContent = String(selectedSkills.length);
      count.hidden = !selectedSkills.length;
    }
    if (refreshContext) scheduleContext();
  }
  Array.prototype.forEach.call(skillCheckboxes, function (checkbox) {
    checkbox.checked = selectedSkills.indexOf(checkbox.value) >= 0;
    checkbox.addEventListener('change', function () { updateSkillSelection(true); });
  });
  updateSkillSelection(false);

  // Type-ahead in the skill menu: every word must occur in the name or the
  // description (case and diacritics ignored); ticked skills stay listed.
  // Arrows move the highlight, Enter toggles it, Esc clears, then closes.
  (function initSkillSearch() {
    var picker = document.getElementById('chat-skills');
    var search = document.getElementById('chat-skill-search');
    if (!picker || !search) return;
    var options = Array.prototype.slice.call(picker.querySelectorAll('.chat-skill-option'));
    var empty = document.getElementById('chat-skill-empty');
    var active = null;
    function fold(text) { return text.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase(); }
    function highlight(option) {
      if (active) active.classList.remove('is-active');
      active = option || null;
      if (active) { active.classList.add('is-active'); active.scrollIntoView({ block: 'nearest' }); }
    }
    function shown() { return options.filter(function (option) { return !option.hidden; }); }
    function filter() {
      var words = fold(search.value).split(/\s+/).filter(Boolean);
      var matches = [];
      options.forEach(function (option) {
        var text = fold(option.textContent + ' ' + option.title);
        var match = words.every(function (word) { return text.indexOf(word) >= 0; });
        if (match) matches.push(option);
        option.hidden = !match && !option.querySelector('input').checked;
      });
      empty.hidden = matches.length > 0;
      highlight(words.length ? matches[0] : null);
    }
    search.addEventListener('input', filter);
    search.addEventListener('keydown', function (ev) {
      if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        ev.preventDefault();
        var list = shown();
        if (!list.length) return;
        var step = ev.key === 'ArrowDown' ? 1 : -1;
        var at = list.indexOf(active);
        highlight(list[at < 0 ? (step > 0 ? 0 : list.length - 1) : (at + step + list.length) % list.length]);
      } else if (ev.key === 'Enter') {
        ev.preventDefault();  // never submit the message form from here
        if (active && !active.hidden) active.querySelector('input').click();
      }
    });
    picker.addEventListener('keydown', function (ev) {
      if (ev.key !== 'Escape') return;
      ev.preventDefault();
      if (search.value) { search.value = ''; filter(); return; }
      picker.open = false;
      picker.querySelector('summary').focus();
    });
    picker.addEventListener('toggle', function () {
      if (picker.open) search.focus();
      else { search.value = ''; filter(); }
    });
  })();
  // The pop-up menus close on a click elsewhere, like any menu.
  document.addEventListener('click', function (ev) {
    Array.prototype.forEach.call(document.querySelectorAll('.chat-skill-picker[open], .chat-more[open]'), function (menu) {
      if (!menu.contains(ev.target)) menu.open = false;
    });
  });
  function findModel(id) {
    for (var i = 0; i < models.length; i++) if (models[i].id === id) return models[i];
    return null;
  }
  // A window opened for one model (/chat/?model=…): its choice stays in its
  // own URL, so the other windows and the remembered model are not touched.
  var pinned = !!(d.initialModel || d.initialNew || d.modelUnavailable);
  var currentModel = findModel(d.initialModel) ||
    (d.modelUnavailable ? null : findModel(loadPref(MODEL_KEY))) || models[0] || null;
  var baseTitle = document.title;
  // Keeps the URL of a pinned window pointing at its model and conversation,
  // so that a reload brings both back.
  function syncUrl() {
    if (!pinned || !currentModel) return;
    document.title = currentModel.name + ' — ' + baseTitle;
    if (!window.history || !history.replaceState) return;
    var query = 'model=' + encodeURIComponent(currentModel.id) +
      (savedChats[chatId] ? '&chat=' + encodeURIComponent(chatId) : '&new=1');
    history.replaceState(null, '', window.location.pathname + '?' + query);
  }
  function effortLabel(value) {
    if (value === '') return d.tReasoningDefault;
    var key = 'tEffort' + value.charAt(0).toUpperCase() + value.slice(1);
    return d[key] || value;
  }
  // Two controls: a switch (only for a model whose thinking can be turned
  // off) and an effort list (only for a model with efforts, and only while
  // thinking is on). Kept per model.
  function renderReasoning() {
    if (!reasoningBox) return;
    var id = currentModel ? currentModel.id : '';
    var toggle = !!(currentModel && currentModel.thinking_toggle);
    var efforts = (currentModel && currentModel.efforts) || [];
    reasoningBox.hidden = !toggle;
    thinkingBox.checked = loadPref(THINKING_KEY + '-' + id) !== '0';
    var stored = loadPref(EFFORT_KEY + '-' + id) || '';
    effortSelect.textContent = '';
    [''].concat(efforts).forEach(function (value) {
      var option = el('option', null, effortLabel(value));
      option.value = value;
      effortSelect.appendChild(option);
    });
    effortSelect.value = efforts.indexOf(stored) >= 0 ? stored : '';
    updateEffortVisibility();
  }
  function updateEffortVisibility() {
    var efforts = (currentModel && currentModel.efforts) || [];
    var thinking = !(currentModel && currentModel.thinking_toggle) || thinkingBox.checked;
    effortBox.hidden = !efforts.length || !thinking;
  }
  function applyModelPrices() {
    if (!currentModel) return;
    d.priceInput = String(currentModel.price_input || 0);
    d.priceOutput = String(currentModel.price_output || 0);
  }
  if (modelSelect && currentModel) modelSelect.value = currentModel.id;
  applyModelPrices();
  renderReasoning();
  if (modelSelect) {
    modelSelect.addEventListener('change', function () {
      currentModel = findModel(modelSelect.value) || models[0] || null;
      if (pinned) syncUrl();
      else savePref(MODEL_KEY, currentModel ? currentModel.id : '');
      applyModelPrices();
      renderReasoning();
      renderUsage();
      // another model may have another context window and tool budget
      toolServers = null;
      scheduleContext();
    });
  }
  if (thinkingBox) {
    thinkingBox.addEventListener('change', function () {
      if (currentModel) savePref(THINKING_KEY + '-' + currentModel.id, thinkingBox.checked ? '1' : '0');
      updateEffortVisibility();
    });
    effortSelect.addEventListener('change', function () {
      if (currentModel) savePref(EFFORT_KEY + '-' + currentModel.id, effortSelect.value);
    });
  }
  // model + reasoning for a request body
  function withModel(body) {
    if (currentModel) body.model = currentModel.id;
    if (currentModel && thinkingBox) {
      if (currentModel.thinking_toggle && !thinkingBox.checked) body.reasoning = 'off';
      else if (!effortBox.hidden && effortSelect.value) body.reasoning = effortSelect.value;
    }
    return body;
  }
  function withSkills(body) {
    body.skills = selectedSkills.slice();
    return body;
  }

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
    if (role === 'assistant') addCopy(b, text);
    log.appendChild(b); scroll(); return b;
  }
  // navigator.clipboard exists only on https; intranet instances run on http.
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    var area = el('textarea', 'visually-hidden', text);
    document.body.appendChild(area);
    area.select();
    var done = document.execCommand('copy');
    area.remove();
    return done ? Promise.resolve() : Promise.reject(new Error('copy failed'));
  }
  function addCopy(b, text) {
    var button = el('button', 'chat-link-button chat-msg-copy', d.tCopy);
    button.type = 'button';
    button.addEventListener('click', function () {
      copyText(text).then(function () {
        button.textContent = d.tCopied;
        setTimeout(function () { button.textContent = d.tCopy; }, 1500);
      }).catch(function (err) { bubble('error', err.message); });
    });
    b.appendChild(button);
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
  function busy(on) { send.disabled = on; }
  // The message box grows with its text (up to the CSS max-height).
  function fitInput() {
    input.style.height = 'auto';
    input.style.height = input.scrollHeight + 'px';
  }

  // The chat session sidebar is a column on wide screens and a drawer on
  // narrow ones (CSS decides; this only toggles the class).
  var chatPage = document.querySelector('.chat-page');
  var sessionsToggle = document.getElementById('chat-sessions-toggle');
  function setSessionsOpen(open) {
    if (!chatPage) return;
    chatPage.classList.toggle('chat-sessions-open', open);
    if (sessionsToggle) sessionsToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  function post(url, body, method) {
    return fetch(url, {
      method: method || 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
      credentials: 'same-origin',
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) {
          var err = new Error(data.error || ('HTTP ' + r.status));
          err.status = r.status;
          err.data = data;
          throw err;
        }
        return data;
      });
    });
  }

  // null = the user's whole selection (the server's default); else the ids
  // of the strip's servers the user did not leave out.
  function requestedServers() {
    var scope = scopeIds();
    if (scope) {
      var kept = scope.filter(function (id) { return !excluded[String(id)]; });
      return kept;
    }
    if (!Object.keys(excluded).length) return null;
    var strip = document.getElementById('chat-server-strip');
    if (!strip) return null;
    return Array.prototype.map.call(strip.querySelectorAll('.chat-server-item'), function (node) {
      return node.dataset.serverId;
    }).filter(function (id) { return !excluded[id]; }).map(Number);
  }
  function withServers(body) {
    var ids = requestedServers();
    if (ids) body.servers = ids;
    return body;
  }

  // Tokens this chat used, as the LLM reported them (or estimated), and their price.
  var usage = { chat: null, input: 0, output: 0, estimated: false };
  try {
    var storedUsage = JSON.parse(load(USAGE_KEY) || 'null');
    if (storedUsage && typeof storedUsage.input === 'number') usage = storedUsage;
  } catch (e) { /* start from zero */ }
  function renderUsage() {
    var label = document.getElementById('chat-usage-label');
    if (!label) return;
    var total = usage.input + usage.output;
    if (!total) { label.textContent = d.tUsageEmpty; return; }
    var text = d.tUsageValue.replace('{total}', total.toLocaleString())
      .replace('{input}', usage.input.toLocaleString()).replace('{output}', usage.output.toLocaleString());
    var priceIn = parseFloat(d.priceInput) || 0;
    var priceOut = parseFloat(d.priceOutput) || 0;
    // each call at the price of the model it used (the user may switch)
    var cost = typeof usage.cost === 'number' ? usage.cost : (usage.input * priceIn + usage.output * priceOut) / 1e6;
    // shown only when a price is known: never a misleading 0.00
    if (usage.training) {
      text += ' · ' + (d.tTrainingFree || 'training mode');
    } else if (cost || priceIn || priceOut) {
      text += ' · ' + d.tUsageCost.replace('{cost}', cost.toLocaleString(undefined, {
        minimumFractionDigits: 2, maximumFractionDigits: cost < 1 ? 4 : 2
      })).replace('{unit}', usage.currency || d.creditUnit);
    }
    if (usage.estimated) text += ' ' + d.tUsageEstimated;
    label.textContent = text;
  }
  function addUsage(reported, fallbackInput) {
    if (usage.chat !== chatId) usage = { chat: chatId, input: 0, output: 0, cost: 0, estimated: false, training: false };
    var addIn = 0, addOut = 0;
    if (reported && (reported.prompt_tokens || reported.completion_tokens)) {
      addIn = reported.prompt_tokens || 0;
      addOut = reported.completion_tokens || 0;
    } else if (fallbackInput) {
      addIn = fallbackInput;
      usage.estimated = true;
    }
    if (reported && reported.training) usage.training = true;
    if (typeof usage.cost === 'number') {
      // the server priced this call at the model that answered; the page's
      // current prices are only a fallback for an estimate
      usage.cost += reported && typeof reported.cost === 'number' ? reported.cost :
        (addIn * (parseFloat(d.priceInput) || 0) + addOut * (parseFloat(d.priceOutput) || 0)) / 1e6;
      if (reported && reported.currency) usage.currency = reported.currency;
    }
    usage.input += addIn;
    usage.output += addOut;
    save(USAGE_KEY, JSON.stringify(usage));
    renderUsage();
  }
  function resetUsage() {
    usage = { chat: chatId, input: 0, output: 0, cost: 0, estimated: false, training: false };
    save(USAGE_KEY, JSON.stringify(usage));
    renderUsage();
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
      pendingArtifacts = pendingArtifacts.filter(function (candidate) { return candidate.id !== item.id; });
      usageBytes = Math.max(0, usageBytes - (item.size || 0));
      renderArtifactList();
      updateQuotaMeter();
    });
  }

  function addArtifact(item, asPending) {
    if (!artifacts.some(function (candidate) { return candidate.id === item.id; })) {
      artifacts.push(item);
      usageBytes += item.size || 0;
    }
    if (asPending && !pendingArtifacts.some(function (candidate) { return candidate.id === item.id; })) {
      pendingArtifacts.push(item);
    }
    renderArtifactList();
    updateQuotaMeter();
    scheduleContext();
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
    var pendingIds = {};
    pendingArtifacts.forEach(function (item) { pendingIds[item.id] = true; });
    artifacts.forEach(function (item) {
      var row = el('li', 'chat-artifact-item' + (pendingIds[item.id] ? ' is-pending' : ''));
      var link = el('a', null, item.name || item.id);
      link.href = item.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      row.appendChild(link);
      if (pendingIds[item.id]) row.appendChild(el('span', 'badge badge-info', d.tNextMessage));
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
    var target = chatId;
    return fetch(d.artifactsUrl + '?chat_id=' + encodeURIComponent(target), {
      headers: { 'Accept': 'application/json' }, credentials: 'same-origin'
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function (data) {
      if (chatId !== target) return;  // the tab resumed another chat meanwhile
      artifacts = data.artifacts || [];
      usageBytes = data.usage_bytes || 0;
      quotaBytes = data.quota_bytes || 0;
      renderArtifactList();
      updateQuotaMeter();
      scheduleContext();
    });
  }

  // Server ids the user left out of this chat (the strip's disabled members).
  function excludedIds() {
    return Object.keys(excluded).filter(function (id) { return excluded[id]; })
      .map(Number).filter(function (id) { return id > 0; });
  }

  function saveTitle() {
    var title = '';
    messages.some(function (message) {
      if (message.role !== 'user') return false;
      title = message.content.trim().slice(0, 80);
      return true;
    });
    return title;
  }

  // Compare a saved (cleaned) message with the browser's copy. The server
  // keeps only the protocol fields, so timestamps and artifact details are
  // ignored here.
  function messageKey(message) {
    var calls = (message.tool_calls || []).map(function (call) {
      var fn = call.function || {};
      return [call.id, fn.name, fn.arguments].join(':');
    }).join('|');
    return [message.role, message.tool_call_id || '', message.content || '',
      (message.artifact_ids || []).join(','), calls].join('\u0000');
  }

  function isPrefix(shorter, longer) {
    if (shorter.length > longer.length) return false;
    for (var i = 0; i < shorter.length; i++) {
      if (messageKey(shorter[i]) !== messageKey(longer[i])) return false;
    }
    return true;
  }

  // The server owns the conversation: every step (the user's message, an
  // assistant reply, each tool result) is saved, so a closed tab or a crash
  // loses at most the reply that was still in flight.
  function requestSave() {
    if (!d.historyUrl || hydrating) return;
    if (!messages.some(function (message) { return message.role !== 'note'; })) return;
    saveWanted = true;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(function () { runSave(); }, 300);
  }

  function runSave() {
    clearTimeout(saveTimer);
    saveTimer = null;
    if (!d.historyUrl || !saveWanted || saving || pendingConflict) return saveChain;
    saveWanted = false;
    saving = true;
    var target = chatId;
    var body = {
      title: saveTitle(), messages: messages, preset: activePreset || null,
      servers: scopeIds(), excluded: excludedIds()
    };
    if (chatRevision) body.revision = chatRevision;
    saveChain = post(d.historyUrl + '/' + encodeURIComponent(target), body, 'PUT')
      .then(function (data) {
        if (chatId !== target) return;  // the tab moved to another chat meanwhile
        conflictRetries = 0;
        chatRevision = (data.chat && data.chat.revision) || chatRevision;
        savedChats[target] = true;
        syncUrl();
      })
      .catch(function (err) {
        if (chatId !== target) return;
        if (err.status === 409) handleConflict(err.data || {});
        else { saveWanted = true; bubble('error', err.message); }
      })
      .then(function () {
        saving = false;
        if (saveWanted && !pendingConflict) return runSave();
      });
    return saveChain;
  }

  function handleConflict(data) {
    var serverMessages = data.messages || [];
    var serverRevision = (data.chat && data.chat.revision) || 0;
    conflictRetries++;
    if (conflictRetries <= 3 && serverRevision && isPrefix(serverMessages, messages)) {
      // The server knows only a prefix of ours: our newer messages sit on top
      // of its copy, so saving them again with its revision is safe.
      chatRevision = serverRevision;
      saveWanted = true;
      return;
    }
    saveWanted = false;
    if (!pendingConflict) bubble('note', d.tChatConflict);
    pendingConflict = true;
    reloadIfIdle();
  }

  // Load the server's version when this tab is not in the middle of a round;
  // during one, the note stays until the turn is over.
  function reloadIfIdle() {
    if (!pendingConflict || inTurn || hydrating) return;
    pendingConflict = false;
    openHistory(chatId).catch(function (err) { bubble('error', err.message); });
  }

  // Save the current state now (end of a turn, before the tab closes).
  function flushSave() {
    clearTimeout(saveTimer);
    saveTimer = null;
    if (messages.some(function (message) { return message.role !== 'note'; })) saveWanted = true;
    return runSave();
  }

  // Drop a queued save (a chat that is being deleted must not come back).
  function cancelSaves() {
    clearTimeout(saveTimer);
    saveTimer = null;
    saveWanted = false;
  }

  function setActiveChat(id) {
    if (!d.historyActiveUrl) return Promise.resolve();
    return fetch(d.historyActiveUrl, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
      credentials: 'same-origin',
      body: JSON.stringify({ chat_id: id })
    }).catch(function () { /* the next save sets it again */ });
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
      // A running round owns the tab's conversation; replacing it now would
      // pull the messages out from under the turn.
      if (inTurn) return;
      hydrating = true;
      chatId = chatIdToOpen;
      savedChats[chatId] = true;
      historyActiveId = chatId;
      syncUrl();
      markActiveHistory();
      setSessionsOpen(false);
      // The pointer follows the chat the user is looking at, so a later
      // sign-in (another tab or device) resumes this one.
      setActiveChat(chatId);
      toolServers = null;
      pendingConflict = false;
      conflictRetries = 0;
      if (usage.chat !== chatId) resetUsage();
      var chat = data.chat || {};
      chatRevision = chat.revision || 0;
      if (chat.preset_id && findPreset(chat.preset_id)) {
        activePreset = String(chat.preset_id);
        chatServers = null;
      } else {
        activePreset = '';
        chatServers = Array.isArray(chat.servers) ? chat.servers : null;
      }
      try { window.localStorage.setItem(PRESET_KEY, activePreset); } catch (e) { /* private mode */ }
      dropOnlyOption();
      diagnosis = null;
      if (presetSelect) presetSelect.value = activePreset;
      // The servers this chat had left out come back with it.
      excluded = {};
      (chat.excluded || []).forEach(function (id) { excluded[String(id)] = true; });
      save(EXCLUDED_KEY, JSON.stringify(Object.keys(excluded)));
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
      // A tab closed during tool approval leaves an assistant tool call with
      // no result, and the LLM API rejects a conversation like that. Mark the
      // missing ones as interrupted (in memory; saved with the next step).
      var answered = {};
      messages.forEach(function (message) {
        if (message.role === 'tool') answered[message.tool_call_id] = true;
      });
      var repaired = [];
      messages.forEach(function (message) {
        repaired.push(message);
        if (message.role !== 'assistant') return;
        (message.tool_calls || []).forEach(function (call) {
          if (answered[call.id]) return;
          repaired.push({ role: 'tool', tool_call_id: call.id, content: d.tInterrupted });
          answered[call.id] = true;
        });
      });
      messages = repaired;
      persist();
      hydrating = false;
      render();
      renderArtifactList();
      loadServerData();
      input.focus();
    }).catch(function (err) {
      hydrating = false;
      throw err;
    });
  }

  // --- chat session sidebar ---------------------------------------------------------
  function sessionLabel(item) {
    return item.name || item.title || 'Chat';
  }
  function sessionTime(value) {
    var date = timestamp(value);
    if (!date) return '';
    return date.toDateString() === new Date().toDateString()
      ? date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
      : date.toLocaleDateString();
  }
  function sessionDay(value) {
    var date = timestamp(value);
    if (!date) return null;
    return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  }
  function sessionGroup(item) {
    var day = sessionDay(item.updated_at);
    if (day === null) return d.tOlder;
    var days = Math.round((sessionDay(new Date().toISOString()) - day) / 86400000);
    if (days <= 0) return d.tToday;
    if (days === 1) return d.tYesterday;
    if (days <= 7) return d.tPreviousSeven;
    if (days <= 30) return d.tPreviousThirty;
    return d.tOlder;
  }
  function historyRow(item) {
    var row = el('li', 'chat-session-item');
    row.dataset.chatId = item.chat_id;
    if (item.chat_id === (historyActiveId || chatId)) row.classList.add('is-active');
    if (item.pinned) row.classList.add('is-pinned');
    var check = document.createElement('input');
    check.type = 'checkbox';
    check.className = 'chat-history-check';
    check.value = item.chat_id;
    check.setAttribute('aria-label', d.tSelectChat + ': ' + sessionLabel(item));
    row.appendChild(check);
    var open = el('button', 'chat-session-open');
    open.type = 'button';
    open.title = sessionLabel(item);
    open.appendChild(el('span', 'chat-session-title', sessionLabel(item)));
    var group = findPreset(item.preset_id);
    var groupLabel = group ? group.name : (item.servers ? item.servers.length + ' servers' : '');
    var meta = [sessionTime(item.updated_at), String(item.message_count || 0)];
    if (groupLabel) meta.push(groupLabel);
    open.appendChild(el('span', 'chat-session-meta', meta.join(' · ')));
    open.addEventListener('click', function () {
      openHistory(item.chat_id).catch(function (err) { bubble('error', err.message); });
    });
    row.appendChild(open);
    if (item.pinned) {
      var pin = el('span', 'chat-session-pin');
      pin.appendChild(mcprackIcon('star'));
      pin.setAttribute('role', 'img');
      pin.title = d.tPinnedTitle;
      pin.setAttribute('aria-label', d.tPinnedTitle);
      row.appendChild(pin);
    }
    row.appendChild(historyMenu(item, row));
    return row;
  }
  function historyMenu(item, row) {
    var menu = el('details', 'chat-session-menu');
    var summary = el('summary', 'chat-session-menu-toggle', '⋯');
    summary.setAttribute('aria-label', d.tChatActions);
    summary.title = d.tChatActions;
    menu.appendChild(summary);
    var list = el('div', 'chat-session-menu-list');
    function action(label, handler, danger) {
      var button = el('button', 'chat-session-menu-item' + (danger ? ' is-danger' : ''), label);
      button.type = 'button';
      button.addEventListener('click', function () { menu.open = false; handler(); });
      list.appendChild(button);
    }
    action(d.tRename, function () { startRename(row, item); });
    action(item.pinned ? d.tUnpin : d.tPin, function () { togglePin(item); });
    action(d.tExportMd, function () { exportHistoryItem(item, 'md'); });
    action(d.tExportJson, function () { exportHistoryItem(item, 'json'); });
    action(d.tDelete, function () { deleteHistoryItem(item); }, true);
    menu.appendChild(list);
    return menu;
  }
  function startRename(row, item) {
    var title = row.querySelector('.chat-session-title');
    if (!title) return;
    var renameInput = document.createElement('input');
    renameInput.className = 'form-control chat-session-rename';
    renameInput.maxLength = 100;
    renameInput.value = item.name || item.title || '';
    title.replaceWith(renameInput);
    renameInput.focus();
    renameInput.select();
    var finished = false;
    function finish(keep) {
      if (finished) return;
      finished = true;
      var name = renameInput.value.trim();
      if (!keep || !name || name === (item.name || '')) { renderHistory(); return; }
      post(d.historyUrl + '/' + encodeURIComponent(item.chat_id) + '/keep', { name: name }, 'PUT')
        .then(function (data) {
          if (data.chat) item.name = data.chat.name;
          addKeptToNav(item.chat_id, name);
          return loadHistory();
        })
        .catch(function (err) { bubble('error', err.message); renderHistory(); });
    }
    renameInput.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); finish(true); }
      else if (ev.key === 'Escape') { finish(false); }
    });
    renameInput.addEventListener('blur', function () { finish(true); });
  }
  function togglePin(item) {
    return post(d.historyUrl + '/' + encodeURIComponent(item.chat_id) + '/pin',
      { pinned: !item.pinned }, 'PUT')
      .then(function (data) {
        item.pinned = !!(data.chat && data.chat.pinned);
        return loadHistory();
      })
      .catch(function (err) { bubble('error', err.message); });
  }
  function deleteHistoryItem(item) {
    if (item.chat_id === chatId) { deleteCurrentChat(); return; }
    if (!window.confirm(d.tDeleteChatConfirm)) return;
    fetch(d.historyUrl + '/' + encodeURIComponent(item.chat_id), {
      method: 'DELETE',
      headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
      credentials: 'same-origin'
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      savedChats[item.chat_id] = false;
      return loadHistory();
    }).catch(function (err) { bubble('error', err.message); });
  }
  function exportHistoryItem(item, kind) {
    fetch(d.historyUrl + '/' + encodeURIComponent(item.chat_id), {
      headers: { 'Accept': 'application/json' }, credentials: 'same-origin'
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function (data) {
      var heading = sessionLabel(item);
      if (kind === 'json') {
        download(JSON.stringify({
          format: 'mcprack-chat', version: 1, exported_at: new Date().toISOString(),
          title: heading, chat_id: item.chat_id, messages: data.messages || []
        }, null, 2), 'application/json;charset=utf-8', 'json', heading);
      } else {
        download(markdownFromMessages(data.messages || [], heading),
          'text/markdown;charset=utf-8', 'md', heading);
      }
    }).catch(function (err) { bubble('error', err.message); });
  }
  function markActiveHistory() {
    Array.prototype.forEach.call(
      document.querySelectorAll('#chat-history-list .chat-session-item'),
      function (row) {
        row.classList.toggle('is-active', row.dataset.chatId === historyActiveId);
      }
    );
  }
  function renderHistory() {
    var list = document.getElementById('chat-history-list');
    if (!list) return;
    var empty = document.getElementById('chat-history-empty');
    var query = historySearch.trim().toLocaleLowerCase();
    var items = historyItems.filter(function (item) {
      if (!query) return true;
      return sessionLabel(item).toLocaleLowerCase().indexOf(query) >= 0;
    });
    list.textContent = '';
    if (empty) {
      empty.hidden = items.length > 0;
      empty.textContent = historyItems.length ? d.tNoMatches : d.tNoChats;
    }
    var groups = [];
    var pinned = items.filter(function (item) { return item.pinned; });
    if (pinned.length) groups.push([d.tPinned, pinned]);
    var buckets = {};
    var order = [];
    items.forEach(function (item) {
      if (item.pinned) return;
      var label = sessionGroup(item);
      if (!buckets[label]) { buckets[label] = []; order.push(label); }
      buckets[label].push(item);
    });
    order.forEach(function (label) { groups.push([label, buckets[label]]); });
    groups.forEach(function (group) {
      var head = el('li', 'chat-session-group', group[0]);
      head.setAttribute('role', 'presentation');
      list.appendChild(head);
      group[1].forEach(function (item) { list.appendChild(historyRow(item)); });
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
      historyItems = data.chats || [];
      historyItems.forEach(function (item) { savedChats[item.chat_id] = true; });
      historyActiveId = data.active_chat_id || null;
      if (savedChats[chatId]) historyActiveId = chatId;
      // a window opened for a new chat has no active one until it is saved
      else if (d.initialNew && !resumedOnce) historyActiveId = null;
      renderHistory();
      // Resume: the server knows the chat this user left, in any tab or device.
      // (The tab no longer restores a conversation from sessionStorage.)
      if (!resumedOnce) {
        resumedOnce = true;
        // A link from the workspace menu wins over the last active chat.
        var active = d.initialChat || (d.initialNew ? null : data.active_chat_id);
        if (active) {
          savedChats[active] = true;
          var empty = !messages.some(function (m) { return m.role !== 'note'; });
          if (active !== chatId && empty && !inTurn) {
            return openHistory(active).catch(function (err) { bubble('error', err.message); });
          }
        }
      }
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
              addArtifact(data.artifact, true);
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
      post(d.contextUrl, withModel(withSkills(withServers({
        messages: pending, chat_id: chatId,
        artifact_ids: artifacts.map(function (item) { return item.id; })
      })))).then(function (res) {
        if (version !== contextVersion) return;
        var used = res.used.toLocaleString();
        var container = contextMeter.parentNode;
        container.classList.remove('is-warning', 'is-full');
        contextNote.textContent = [res.note ? d.tContextIncomplete : '', res.tools_selected ? d.tToolsSelected : '']
          .filter(Boolean).join(' ');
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

  // Images the browser may show from our origin; SVG is a text/download only
  // (it can run script when opened directly).
  function previewableArtifact(item) {
    return !!(item && item.mime_type && /^image\/(png|jpe?g|gif|webp|bmp)$/.test(item.mime_type));
  }

  function playableArtifact(item) {
    return !!(item && item.mime_type && /^audio\//.test(item.mime_type));
  }

  function renderArtifact(parent, item) {
    var wrap = el('div', 'chat-tool-artifact');
    if (previewableArtifact(item)) {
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
    card.appendChild(details);
    // A generated image is the answer the user waits for: show it in the
    // conversation, not only inside the collapsed result.
    (items || []).forEach(function (item) {
      if (playableArtifact(item)) {
        var box = el('div', 'chat-tool-audio');
        var audio = el('audio');
        audio.controls = true;
        audio.preload = 'none';
        audio.src = item.url;
        audio.setAttribute('aria-label', item.name || '');
        box.appendChild(audio);
        var file = el('a', 'chat-tool-artifact-link', item.name || item.id);
        file.href = item.url;
        file.download = item.name || '';
        box.appendChild(file);
        card.appendChild(box);
      }
      if (!previewableArtifact(item)) return;
      var link = el('a', 'chat-tool-image');
      link.href = item.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      var image = el('img', 'chat-tool-artifact-image');
      image.src = item.url;
      image.alt = item.name || '';
      link.appendChild(image);
      card.appendChild(link);
    });
    scroll();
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
        if (diagnosis && !isError && meta && meta.server_id === diagnosis.server_id) {
          diagnosis.tool = meta.tool_name || call.function.name;
        }
        setToolRunning(card, false);
        showResult(card, text, isError, items);
        (items || []).forEach(function (item) { addArtifact(item); });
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
        post(d.toolUrl, withServers({
          name: call.function.name, arguments: call.function.arguments,
          always_approve: alwaysApprove === true, chat_id: chatId,
          artifact_ids: artifacts.map(function (item) { return item.id; })
        }))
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
      if (meta && (meta.always_approved || (meta.read_only && autoRo.checked))) run(false);
      // Never take the focus from a field the user may be typing in: an Enter
      // meant for the message would approve the tool.
      else if (!document.activeElement || document.activeElement === document.body) ok.focus();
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
    var body = {
      messages: messages, chat_id: chatId,
      artifact_ids: artifacts.map(function (item) { return item.id; })
    };
    if (toolServers) body.tool_servers = toolServers;
    withModel(withSkills(withServers(body)));
    return post(d.completeUrl, body).then(function (res) {
      if (window.pixelCaterpillar) window.pixelCaterpillar.complete();
      if (res.tool_servers) toolServers = res.tool_servers;
      addUsage(res.usage);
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
      if (!msg.tool_calls || !msg.tool_calls.length) {
        if (diagnosis) {
          bubble('note', diagnosis.tool
            ? d.tDiagnosisOk.replace('{tool}', diagnosis.tool)
            : d.tDiagnosisFailed);
          diagnosis = null;
        }
        return null;
      }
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
      var b = bubble('error', err.message, new Date().toISOString());
      if (err.status === 413) overflowActions(b);
      else retryAction(b, round);
    });
  }

  // Under a failed request (HTTP 401, a timeout, ...): run the same turn again.
  // The conversation already ends with the message that went unanswered, so
  // nothing is added to it.
  function retryAction(b, round) {
    var row = el('div', 'chat-overflow-actions');
    var retryBtn = el('button', 'btn btn-secondary btn-sm', d.tRetry || 'Retry'); retryBtn.type = 'button';
    retryBtn.addEventListener('click', function () {
      if (send.disabled) return;
      b.remove();
      busy(true);
      inTurn = true;
      turn(round).then(function () {
        return flushSave().then(function () {
          inTurn = false; reloadIfIdle(); busy(false); input.focus();
        });
      }).catch(function (err) {
        inTurn = false; reloadIfIdle(); bubble('error', err.message); busy(false); input.focus();
      });
    });
    row.appendChild(retryBtn);
    b.appendChild(row);
    scroll();
  }

  // Under a "does not fit" error: the two ways out, as buttons.
  function overflowActions(b) {
    var row = el('div', 'chat-overflow-actions');
    row.appendChild(el('span', 'text-sm', d.tOverflowActions));
    var compactBtn = el('button', 'btn btn-primary btn-sm', '/compact'); compactBtn.type = 'button';
    var clearBtn = el('button', 'btn btn-secondary btn-sm', '/clear'); clearBtn.type = 'button';
    compactBtn.addEventListener('click', function () { row.remove(); runCommand('/compact'); });
    clearBtn.addEventListener('click', function () { row.remove(); runCommand('/clear'); });
    row.appendChild(compactBtn);
    row.appendChild(clearBtn);
    b.appendChild(row);
    scroll();
  }

  function compactChat() {
    var conversation = messages.filter(function (m) { return m.role !== 'note'; });
    if (!conversation.length) { bubble('note', d.tCompactNothing); return Promise.resolve(false); }
    busy(true);
    inTurn = true;
    var status = bubble('note', d.tCompacting);
    if (window.pixelCaterpillar) window.pixelCaterpillar.start();
    return post(d.compactUrl, withModel({ messages: conversation, chat_id: chatId })).then(function (res) {
      if (window.pixelCaterpillar) window.pixelCaterpillar.complete();
      addUsage(res.usage);
      var now = new Date().toISOString();
      messages = [
        { role: 'user', content: d.tCompactRequest, created_at: now },
        { role: 'assistant', content: res.summary, created_at: now }
      ];
      toolServers = null;
      persist();
      render();
      bubble('note', d.tCompacted.replace('{count}', res.compacted));
      return flushSave().then(function () { return true; });
    }).catch(function (err) {
      if (window.pixelCaterpillar) window.pixelCaterpillar.stop();
      status.remove();
      bubble('error', err.message, new Date().toISOString());
      return false;
    }).then(function (ok) {
      inTurn = false; reloadIfIdle(); busy(false); input.focus(); return ok;
    });
  }

  function runCommand(text) {
    var command = text.trim().toLowerCase();
    if (command === '/clear' || command === '/new') { newChat(); return true; }
    if (command === '/compact') { compactChat(); return true; }
    if (command === '/help' || command === '/?') { bubble('note', d.tCommands); return true; }
    return false;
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
    if (!messages.length) { bubble('note', d.tEmpty).classList.add('chat-welcome'); return; }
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

  // The page draws the subscribed servers grey ("checking"); this colours
  // them by what /api/servers found. Only subscribed servers are shown:
  // every available one made the strip unreadable.
  function renderServerStrip(data) {
    var strip = document.getElementById('chat-server-strip');
    if (!strip) return;
    var shown = {};
    var scope = scopeIds();
    (data.servers || []).filter(function (server) {
      return scope ? scope.indexOf(server.id) >= 0 : server.selected;
    }).forEach(function (server) {
      var id = String(server.id);
      shown[id] = true;
      var link = strip.querySelector('.chat-server-item[data-server-id="' + id + '"]');
      if (!link) {
        link = el('a', 'chat-server-item');
        link.dataset.serverId = id;
        var icon = serverIcon({ server_icon_url: server.icon_url, server: server.label });
        if (icon) link.appendChild(icon);
        link.appendChild(el('span', 'visually-hidden', server.label));
        strip.appendChild(link);
      }
      var running = link.classList.contains('is-running');
      link.className = 'chat-server-item is-' + server.state + (running ? ' is-running' : '');
      link.href = server.page_url;
      link.dataset.label = server.label;
      link.dataset.status = server.status_label;
      link.dataset.tokens = server.tool_tokens ? String(server.tool_tokens) : '';
      decorateServer(link);
    });
    Array.prototype.forEach.call(strip.querySelectorAll('.chat-server-item'), function (node) {
      if (!shown[node.dataset.serverId]) node.remove();
    });
  }

  function decorateServer(link) {
    var off = !!excluded[link.dataset.serverId];
    link.classList.toggle('is-excluded', off);
    link.setAttribute('aria-pressed', off ? 'false' : 'true');
    var label = link.dataset.label || link.getAttribute('aria-label') || '';
    var parts = [label + ': ' + (off ? d.tServerExcluded : (link.dataset.status || d.tChecking))];
    if (link.dataset.tokens) parts.push(d.tServerTokens.replace('{tokens}', Number(link.dataset.tokens).toLocaleString()));
    parts.push(off ? d.tServerInclude : d.tServerExclude);
    link.title = parts.join(' · ');
    link.setAttribute('aria-label', link.title);
  }
  (function initStrip() {
    var strip = document.getElementById('chat-server-strip');
    if (!strip) return;
    Array.prototype.forEach.call(strip.querySelectorAll('.chat-server-item'), function (link) {
      if (!link.dataset.label) link.dataset.label = (link.querySelector('.visually-hidden') || {}).textContent || '';
      decorateServer(link);
    });
    // A plain click leaves the server out of (or brings it back into) this
    // chat; Ctrl/Cmd/middle click still opens its page.
    strip.addEventListener('click', function (ev) {
      var link = ev.target.closest('.chat-server-item');
      if (!link || ev.button !== 0 || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey) return;
      ev.preventDefault();
      var id = link.dataset.serverId;
      if (excluded[id]) delete excluded[id]; else excluded[id] = true;
      save(EXCLUDED_KEY, JSON.stringify(Object.keys(excluded)));
      toolServers = null;
      decorateServer(link);
      scheduleContext();
    });
  })();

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
    var scope = scopeIds();
    var url = d.serversUrl + (scope ? (d.serversUrl.indexOf('?') < 0 ? '?' : '&') + 'servers=' + scope.join(',') : '');
    fetch(url, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (data) {
        (data.tools || []).forEach(function (tool) { toolMeta[tool.name] = tool; });
        renderServerStrip(data);
        hydrateToolCards();
        // Reloaded on every scope change: keep one copy of the server warning.
        var stale = log.querySelector('.chat-server-note');
        if (stale) stale.remove();
        if (data.note) bubble('note', data.note).classList.add('chat-server-note');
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

  function download(content, mime, extension, base) {
    var url = URL.createObjectURL(new Blob([content], { type: mime }));
    var anchor = document.createElement('a');
    var slug = String(base || 'mcprack-chat').toLowerCase()
      .normalize('NFKD').replace(/[\u0300-\u036f]/g, '')
      .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
    anchor.href = url;
    anchor.download = (slug || 'mcprack-chat') + '-' + new Date().toISOString().slice(0, 10) + '.' + extension;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  }
  function markdownFromMessages(list, heading) {
    var lines = ['# ' + (heading || d.tExportTitle), ''];
    list.forEach(function (message) {
      var date = timestamp(message.created_at);
      var role = message.role === 'user' ? 'User' : (message.role === 'tool' ? 'Tool result' : 'Assistant');
      if (date) role += ' - ' + date.toLocaleString();
      lines.push('## ' + role, '', message.content || '');
      (message.tool_calls || []).forEach(function (call) {
        var meta = toolMeta[call.function.name] || {};
        lines.push('', '### Tool call: ' + (meta.title || call.function.name), '', '```json',
          call.function.arguments || '{}', '```');
      });
      lines.push('');
    });
    return lines.join('\n');
  }
  function markdownExport() {
    return markdownFromMessages(messages, d.tExportTitle);
  }

  // --- self-contained HTML export -------------------------------------------------------
  function escapeHtml(value) {
    return String(value).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }
  function fetchText(url) {
    return fetch(url, { credentials: 'same-origin' }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.text();
    });
  }
  function toDataUri(url) {
    return fetch(url, { credentials: 'same-origin' }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.blob();
    }).then(function (blob) {
      return new Promise(function (resolve, reject) {
        var reader = new FileReader();
        reader.onload = function () { resolve(reader.result); };
        reader.onerror = function () { reject(reader.error); };
        reader.readAsDataURL(blob);
      });
    });
  }
  function unwrap(node, keepText) {
    var parent = node.parentNode;
    if (!parent) return;
    if (keepText) {
      parent.insertBefore(el('span', null, node.textContent), node);
    } else {
      while (node.firstChild) parent.insertBefore(node.firstChild, node);
    }
    parent.removeChild(node);
  }
  // A static copy of what the log shows now: nothing interactive, images inline.
  function exportedLog() {
    var copy = log.cloneNode(true);
    copy.removeAttribute('id');
    copy.removeAttribute('aria-live');
    Array.prototype.forEach.call(copy.querySelectorAll('[hidden], button, input, audio, .chat-tool-actions'), function (n) { n.remove(); });
    Array.prototype.forEach.call(copy.querySelectorAll('[aria-busy], [data-call-id], [data-tool-name], [data-server-id]'), function (n) {
      n.removeAttribute('aria-busy'); n.removeAttribute('data-call-id');
      n.removeAttribute('data-tool-name'); n.removeAttribute('data-server-id');
    });
    Array.prototype.forEach.call(copy.querySelectorAll('a[href]'), function (a) {
      var href = a.getAttribute('href') || '';
      if (a.classList.contains('chat-tool-artifact-link')) unwrap(a, true);       // file is not part of the export
      else if (a.classList.contains('chat-tool-server') || a.classList.contains('chat-tool-image')) unwrap(a, false);
      else if (!/^(https?:|mailto:)/i.test(href)) unwrap(a, false);               // relative link would be dead
      else { a.target = '_blank'; a.rel = 'noopener noreferrer nofollow'; }
    });
    Array.prototype.forEach.call(copy.querySelectorAll('pre.json-highlighted, code.language-json'), function (n) {
      n.setAttribute('data-json', n.textContent);
    });
    return copy;
  }
  function inlineImages(root) {
    var cache = {};
    var images = Array.prototype.slice.call(root.querySelectorAll('img'));
    return Promise.all(images.map(function (img) {
      var src = img.getAttribute('src') || '';
      if (/^data:/i.test(src)) return null;
      cache[src] = cache[src] || toDataUri(src);
      return cache[src].then(function (uri) { img.setAttribute('src', uri); img.removeAttribute('loading'); })
        .catch(function () { img.replaceWith(el('span', 'chat-note', img.alt || '')); });
    }));
  }
  function selectedLabel(id) {
    var select = document.getElementById(id);
    if (select && select.selectedOptions && select.selectedOptions.length) return select.selectedOptions[0].textContent.trim();
    var fixed = document.getElementById('chat-model-name');
    return id === 'chat-model' && fixed ? fixed.textContent.trim() : '';
  }
  function safeInline(text) { return text.replace(/<\/(script|style)/gi, '<\\/$1'); }
  function htmlExport() {
    var copy = exportedLog();
    return Promise.all([fetchText(d.exportCssUrl), fetchText(d.exportJsUrl), inlineImages(copy)]).then(function (res) {
      var now = new Date();
      var meta = [d.tExportedAt.replace('{date}', now.toLocaleString())];
      var model = selectedLabel('chat-model');
      if (model) meta.push(model);
      var group = selectedLabel('chat-preset');
      if (group) meta.push(group);
      meta.push(messages.length + ' messages');
      var lang = document.documentElement.lang || 'en';
      return '<!DOCTYPE html>\n<html lang="' + escapeHtml(lang) + '">\n<head>\n<meta charset="utf-8">\n' +
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n' +
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'; script-src \'unsafe-inline\'">\n' +
        '<title>' + escapeHtml(d.tExportTitle) + '</title>\n<style>\n' + safeInline(res[0]) + '\n</style>\n</head>\n' +
        '<body data-t-raw="' + escapeHtml(d.tRaw) + '" data-t-tree="' + escapeHtml(d.tTree) + '">\n' +
        '<header class="export-head">\n<h1>' + escapeHtml(d.tExportTitle) + '</h1>\n' +
        '<p class="export-meta">' + escapeHtml(meta.join(' · ')) + '</p>\n' +
        '<div class="export-actions"><button type="button" id="export-expand">' + escapeHtml(d.tExpandAll) +
        '</button><button type="button" id="export-collapse">' + escapeHtml(d.tCollapseAll) + '</button></div>\n</header>\n' +
        copy.outerHTML + '\n<script>\n' + safeInline(res[1]) + '\n</script>\n</body>\n</html>\n';
    });
  }

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var text = input.value.trim();
    if ((!text && !pendingArtifacts.length) || send.disabled) return;
    if (text.charAt(0) === '/' && runCommand(text)) { input.value = ''; fitInput(); return; }
    toolServers = null;
    if (!text) text = 'Process the attached file' + (pendingArtifacts.length > 1 ? 's' : '') + '.';
    if (!messages.length) log.textContent = '';
    input.value = '';
    fitInput();
    var userMessage = { role: 'user', content: text, created_at: new Date().toISOString() };
    if (pendingArtifacts.length) {
      userMessage.artifact_ids = pendingArtifacts.map(function (item) { return item.id; });
      pendingArtifacts = [];
      renderArtifactList();
    }
    messages.push(userMessage); persist();
    bubble('user', text, userMessage.created_at);
    busy(true);
    inTurn = true;
    turn(0).then(function () {
      return flushSave().then(function () {
        inTurn = false;
        reloadIfIdle();
        loadHistory().catch(function () { /* the panel is optional */ });
        busy(false);
        input.focus();
      });
    }).catch(function (err) {
      inTurn = false;
      reloadIfIdle();
      bubble('error', err.message);
      busy(false);
      input.focus();
    });
  });
  input.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); form.requestSubmit(); }
  });
  input.addEventListener('input', function () { fitInput(); scheduleContext(); });
  function resetChat() {
    messages = [];
    artifacts = [];
    pendingArtifacts = [];
    chatId = newChatId();
    historyActiveId = null;
    markActiveHistory();
    chatRevision = 0;
    pendingConflict = false;
    conflictRetries = 0;
    saveWanted = false;
    clearTimeout(saveTimer);
    saveTimer = null;
    toolServers = null;
    diagnosis = null;
    syncUrl();
    persist();
    resetUsage();
    render();
    renderArtifactList();
    input.focus();
  }
  function newChat() {
    if (inTurn) return;  // the running round still writes into this conversation
    var previousChatId = chatId;
    if (!savedChats[previousChatId]) {
      fetch(d.artifactsUrl + '/' + encodeURIComponent(previousChatId), {
        method: 'DELETE',
        headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
        credentials: 'same-origin'
      }).catch(function () { /* nothing to remove */ });
    }
    // Save what is pending first: clearing the active pointer after it keeps
    // the old chat from becoming "the last chat" again.
    flushSave().catch(function () { /* runSave already reported it */ }).then(function () {
      return setActiveChat(null);
    }).then(function () {
      resetChat();
    });
  }
  function deleteCurrentChat() {
    if (inTurn) return;
    if (!savedChats[chatId] && !messages.some(function (m) { return m.role !== 'note'; })) return;
    if (!window.confirm(d.tDeleteChatConfirm)) return;
    var target = chatId;
    cancelSaves();
    saveChain.catch(function () { /* the chat is going away anyway */ }).then(function () {
      return savedChats[target]
        ? fetch(d.historyUrl + '/' + encodeURIComponent(target), {
          method: 'DELETE',
          headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
          credentials: 'same-origin'
        })
        : fetch(d.artifactsUrl + '/' + encodeURIComponent(target), {
          method: 'DELETE',
          headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
          credentials: 'same-origin'
        });
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      savedChats[target] = false;
      return setActiveChat(null);
    }).then(function () {
      resetChat();
      return loadHistory();
    }).catch(function (err) { bubble('error', err.message); });
  }
  document.getElementById('chat-new').addEventListener('click', newChat);
  var deleteChatButton = document.getElementById('chat-delete');
  if (deleteChatButton) deleteChatButton.addEventListener('click', deleteCurrentChat);

  // Keep: give the chat a name and list it under Chat in the workspace menu.
  var keepButton = document.getElementById('chat-keep');
  var keepDialog = document.getElementById('chat-keep-dialog');
  var keepForm = document.getElementById('chat-keep-form');
  var keepName = document.getElementById('chat-keep-name');
  function addKeptToNav(targetId, name) {
    var list = document.getElementById('chat-kept-list');
    if (!list) return;
    Array.prototype.forEach.call(list.querySelectorAll('li[data-chat-id]'), function (row) {
      if (row.dataset.chatId === targetId) row.remove();  // keeping again renames
    });
    var row = el('li');
    row.dataset.chatId = targetId;
    var link = el('a', 'nav-subitem', name);
    link.href = d.chatUrl + '?chat=' + encodeURIComponent(targetId);
    row.appendChild(link);
    list.appendChild(row);
  }
  function closeKeepDialog() {
    if (!keepDialog) return;
    if (keepDialog.close) keepDialog.close();
    else keepDialog.removeAttribute('open');
  }
  if (keepButton && keepDialog) {
    keepButton.addEventListener('click', function () {
      if (!messages.some(function (m) { return m.role !== 'note'; })) {
        bubble('note', d.tKeepEmpty);
        return;
      }
      keepName.value = '';
      if (keepDialog.showModal) keepDialog.showModal();
      else keepDialog.setAttribute('open', '');
      keepName.focus();
    });
    document.getElementById('chat-keep-cancel').addEventListener('click', closeKeepDialog);
    keepForm.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var name = keepName.value.trim();
      if (!name) { keepName.focus(); return; }
      keepButton.disabled = true;
      flushSave().then(function () {
        if (!savedChats[chatId]) return null;  // runSave already showed the error
        return post(d.historyUrl + '/' + encodeURIComponent(chatId) + '/keep', { name: name }, 'PUT');
      }).then(function (data) {
        if (!data) return;
        chatRevision = (data.chat && data.chat.revision) || chatRevision;
        addKeptToNav(chatId, name);
        closeKeepDialog();
        bubble('note', d.tKept.replace('{name}', name));
        loadHistory().catch(function () { /* the panel is optional */ });
      }).catch(function (err) {
        bubble('error', err.message);
      }).then(function () { keepButton.disabled = false; });
    });
  }

  // Switching the group: the old group's tools are summarized away first
  // (compact), so the new group's tools start in a nearly empty context.
  function applyPreset(value, summarized) {
    activePreset = value;
    chatServers = null;
    diagnosis = null;
    dropOnlyOption();
    try { window.localStorage.setItem(PRESET_KEY, value); } catch (e) { /* private mode */ }
    excluded = {};
    save(EXCLUDED_KEY, '[]');
    toolServers = null;
    var preset = value ? findPreset(value) : null;
    var name = preset ? preset.name : d.tAllServers;
    bubble('note', (summarized ? d.tSwitched : d.tSwitchedEmpty).replace('{name}', name));
    loadServerData();
    scheduleContext();
  }
  if (presetSelect) {
    presetSelect.addEventListener('change', function () {
      var next = presetSelect.value;
      if (next === shownPreset()) return;
      var hasConversation = messages.some(function (m) { return m.role !== 'note'; });
      if (!hasConversation) { applyPreset(next, false); return; }
      var target = findPreset(next);
      if (send.disabled || !window.confirm(d.tSwitchConfirm.replace('{name}', target ? target.name : d.tAllServers))) {
        presetSelect.value = shownPreset();
        return;
      }
      presetSelect.disabled = true;
      compactChat().then(function (ok) {
        presetSelect.disabled = false;
        if (ok) applyPreset(next, true); else presetSelect.value = shownPreset();
      });
    });
  }
  var compactButton = document.getElementById('chat-compact');
  if (compactButton) compactButton.addEventListener('click', function () {
    if (!send.disabled) compactChat();
  });
  document.getElementById('chat-download-md').addEventListener('click', function () {
    download(markdownExport(), 'text/markdown;charset=utf-8', 'md');
  });
  var htmlButton = document.getElementById('chat-download-html');
  if (htmlButton) htmlButton.addEventListener('click', function () {
    htmlButton.disabled = true;
    htmlExport().then(function (html) {
      download(html, 'text/html;charset=utf-8', 'html');
    }).catch(function (err) {
      bubble('error', d.tExportFailed + ' ' + err.message);
    }).then(function () { htmlButton.disabled = false; });
  });
  document.getElementById('chat-download-json').addEventListener('click', function () {
    download(JSON.stringify({
      format: 'mcprack-chat',
      version: 1,
      exported_at: new Date().toISOString(),
      messages: messages
    }, null, 2), 'application/json;charset=utf-8', 'json');
  });
  function deleteChats(payload) {
    var touchesCurrent = payload.all || (payload.chat_ids || []).indexOf(chatId) >= 0;
    if (touchesCurrent) cancelSaves();
    // Let a save that is already in flight finish before its chat is deleted.
    var ready = touchesCurrent ? saveChain.catch(function () {}) : Promise.resolve();
    return ready.then(function () {
      return fetch(d.historyUrl, {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
        credentials: 'same-origin',
        body: JSON.stringify(payload)
      });
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
        var gone = payload.all || (payload.chat_ids || []).indexOf(chatId) >= 0;
        if (gone) { savedChats[chatId] = false; resetChat(); }
        bubble('note', d.tFreed.replace('{bytes}', readableBytes(data.freed_bytes || 0)));
        return Promise.all([loadHistory(), loadArtifacts().catch(function () {})]);
      });
    }).catch(function (err) { bubble('error', err.message); });
  }
  var sessionsManage = document.getElementById('chat-sessions-manage');
  function setManaging(on) {
    historyManaging = on;
    var sidebar = document.getElementById('chat-sessions');
    if (sidebar) sidebar.classList.toggle('is-managing', on);
    if (sessionsManage) {
      sessionsManage.textContent = on ? d.tDone : d.tSelect;
      sessionsManage.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
    var selectedButton = document.getElementById('chat-history-delete-selected');
    if (selectedButton) selectedButton.hidden = !on;
    if (!on) {
      Array.prototype.forEach.call(
        document.querySelectorAll('#chat-history-list .chat-history-check:checked'),
        function (box) { box.checked = false; }
      );
    }
  }
  if (sessionsManage) sessionsManage.addEventListener('click', function () { setManaging(!historyManaging); });
  var sessionsSearch = document.getElementById('chat-sessions-search');
  if (sessionsSearch) sessionsSearch.addEventListener('input', function () {
    historySearch = sessionsSearch.value;
    renderHistory();
  });
  if (sessionsToggle) sessionsToggle.addEventListener('click', function () {
    setSessionsOpen(!(chatPage && chatPage.classList.contains('chat-sessions-open')));
  });
  var sessionsClose = document.getElementById('chat-sessions-close');
  if (sessionsClose) sessionsClose.addEventListener('click', function () { setSessionsOpen(false); });
  var sessionsScrim = document.getElementById('chat-sessions-scrim');
  if (sessionsScrim) sessionsScrim.addEventListener('click', function () { setSessionsOpen(false); });
  var sessionsNew = document.getElementById('chat-sessions-new');
  if (sessionsNew) sessionsNew.addEventListener('click', function () {
    setSessionsOpen(false);
    newChat();
  });
  // Only one item's action menu is open at a time.
  document.addEventListener('click', function (ev) {
    Array.prototype.forEach.call(document.querySelectorAll('.chat-session-menu[open]'), function (menu) {
      if (!menu.contains(ev.target)) menu.open = false;
    });
  });
  var deleteSelected = document.getElementById('chat-history-delete-selected');
  if (deleteSelected) deleteSelected.addEventListener('click', function () {
    var ids = Array.prototype.map.call(
      document.querySelectorAll('#chat-history-list .chat-history-check:checked'),
      function (box) { return box.value; }
    );
    if (!ids.length) return;
    if (!window.confirm(d.tDeleteSelectedConfirm.replace('{count}', ids.length))) return;
    deleteChats({ chat_ids: ids }).then(function () { setManaging(false); });
  });
  var deleteAllChats = document.getElementById('chat-history-delete-all');
  if (deleteAllChats) deleteAllChats.addEventListener('click', function () {
    if (!window.confirm(d.tDeleteAllConfirm)) return;
    deleteChats({ all: true }).then(function () { setManaging(false); });
  });
  var deleteAllFiles = document.getElementById('chat-artifacts-delete-all');
  if (deleteAllFiles) deleteAllFiles.addEventListener('click', function () {
    if (!window.confirm(d.tDeleteFilesConfirm)) return;
    fetch(d.artifactsUrl + '/' + encodeURIComponent(chatId), {
      method: 'DELETE',
      headers: { 'Accept': 'application/json', 'X-CSRFToken': d.csrf },
      credentials: 'same-origin'
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
        artifacts = [];
        pendingArtifacts = [];
        renderArtifactList();
        loadArtifacts().catch(function () {});
        bubble('note', d.tFreed.replace('{bytes}', readableBytes(data.freed_bytes || 0)));
      });
    }).catch(function (err) { bubble('error', err.message); });
  });
  var historyRetention = document.getElementById('chat-history-retention');
  if (historyRetention) {
    historyRetention.addEventListener('change', function () {
      post(d.historySettingsUrl, { retention_days: Number(historyRetention.value) }, 'PUT')
        .then(loadHistory)
        .catch(function (err) { bubble('error', err.message); });
    });
  }

  if (usage.chat !== chatId) resetUsage(); else renderUsage();
  render();
  syncUrl();
  if (d.modelUnavailable) bubble('note', d.tModelUnavailable);
  loadServerData();
  loadArtifacts().catch(function (err) { bubble('error', err.message); });
  loadHistory().catch(function (err) { bubble('error', err.message); });
  scheduleContext();
  input.focus();
  if (diagnosis) {
    excluded = {};
    input.value = diagnosis.prompt;
    form.requestSubmit();
  }
})();
