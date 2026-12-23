(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var table = document.getElementById('llm-models-table');
    var status = document.getElementById('llm-model-status');
    if (!table || !status) { return; }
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
      }).catch(function () {
        previous.checked = true;
        status.textContent = status.dataset.error;
      }).then(function () {
        radios.forEach(function (r, i) { r.disabled = wasDisabled[i]; });
      });
    });
  });
})();
