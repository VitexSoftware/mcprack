(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var table = document.getElementById('llm-models-table');
    var status = document.getElementById('llm-model-status');
    if (!table || !status) { return; }

    // One browser window per available model, tiled over the screen. All of
    // them are opened inside the click, or the browser blocks them.
    var openChats = document.getElementById('llm-open-chats');
    var MIN_WIDTH = 480;
    var MIN_HEIGHT = 400;
    var CONFIRM_ABOVE = 8;

    function setWindows(windows) {
      openChats.dataset.windows = JSON.stringify(windows);
      openChats.disabled = !windows.length;
      document.getElementById('llm-chat-count').textContent = windows.length;
    }

    function openWindow(model, features) {
      // A fixed name per model: a window that is already open is only raised,
      // so a half-written chat in it is not reloaded.
      var win = window.open('', 'mcprack-chat-' + model.id, features);
      if (!win) { return false; }
      try {
        if (win.location.href === 'about:blank') { win.location.replace(model.url); }
      } catch (e) { /* it has navigated elsewhere; leave it */ }
      win.focus();
      return true;
    }

    openChats.addEventListener('click', function () {
      var windows = JSON.parse(openChats.dataset.windows || '[]');
      var count = windows.length;
      if (!count) { return; }
      if (count > CONFIRM_ABOVE && !window.confirm(openChats.dataset.confirm.replace('{count}', count))) { return; }
      var screenWidth = window.screen.availWidth;
      var screenHeight = window.screen.availHeight;
      var columns = Math.ceil(Math.sqrt(count));
      var rows = Math.ceil(count / columns);
      var width = Math.max(MIN_WIDTH, Math.floor(screenWidth / columns));
      var height = Math.max(MIN_HEIGHT, Math.floor(screenHeight / rows));
      // below the minimum size the windows overlap instead of leaving the screen
      var stepX = columns > 1 ? Math.max(0, screenWidth - width) / (columns - 1) : 0;
      var stepY = rows > 1 ? Math.max(0, screenHeight - height) / (rows - 1) : 0;
      var blocked = windows.filter(function (model, i) {
        var left = (window.screen.availLeft || 0) + Math.round((i % columns) * stepX);
        var top = (window.screen.availTop || 0) + Math.round(Math.floor(i / columns) * stepY);
        return !openWindow(model, 'popup,width=' + width + ',height=' + height + ',left=' + left + ',top=' + top);
      }).length;
      status.textContent = blocked ? openChats.dataset.blocked.replace('{count}', blocked) : '';
    });

    table.addEventListener('change', function (event) {
      var radio = event.target;
      var group = radio.closest ? radio.closest('.segmented[data-url]') : null;
      if (!group || radio.type !== 'radio') { return; }
      var radios = Array.from(group.querySelectorAll('input[type=radio]'));
      var previous = radios.find(function (r) { return r !== radio; });
      var wasDisabled = radios.map(function (r) { return r.disabled; });
      radios.forEach(function (r) { r.disabled = true; });
      fetch(group.dataset.url, {
        method: 'POST',
        headers: { 'Accept': 'application/json', 'X-CSRFToken': table.dataset.csrf },
        body: new URLSearchParams({ state: radio.value, csrf_token: table.dataset.csrf }),
        credentials: 'same-origin'
      }).then(function (response) {
        // A redirect is the "confirm your password" (or sign-in) page: nothing was saved.
        if (response.redirected) { window.location.assign(response.url); throw new Error('redirected'); }
        if (!response.ok) { throw new Error(response.status); }
        status.textContent = status.dataset.saved;
        return response.json().then(function (data) { setWindows(data.chat_windows || []); });
      }).catch(function () {
        previous.checked = true;
        status.textContent = status.dataset.error;
      }).then(function () {
        radios.forEach(function (r, i) { r.disabled = wasDisabled[i]; });
      });
    });
  });
})();
