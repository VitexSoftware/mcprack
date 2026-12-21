(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var form = document.getElementById('server-selection');
    var table = document.getElementById('server-selection-table');
    if (!table) { return; }

    function getDataTable() {
      return window.jQuery && jQuery.fn.DataTable &&
        jQuery.fn.DataTable.isDataTable(table) ? jQuery(table).DataTable() : null;
    }

    var filters = document.getElementById('server-filters');
    var nameInput = document.getElementById('server-name-filter');
    var topicInput = document.getElementById('server-topic-filter');
    var pills = document.getElementById('selected-server-topics');
    var empty = document.getElementById('server-filter-empty');
    var selectedTopics = new Set();
    var dataTable = getDataTable();
    var rows = dataTable ? dataTable.rows().nodes().toArray() :
      Array.from(table.tBodies[0].rows);
    var rowTopics = new Map(rows.map(function (row) {
      return [row, JSON.parse(row.dataset.serverTopics)];
    }));

    function matches(row) {
      var name = nameInput.value.trim().toLocaleLowerCase();
      var names = (row.dataset.serverName + ' ' + row.dataset.serverLabel).toLocaleLowerCase();
      return names.includes(name) && Array.from(selectedTopics).every(function (topic) {
        return rowTopics.get(row).includes(topic);
      });
    }

    function updateEmpty() {
      var listing = getDataTable();
      empty.hidden = listing ? listing.rows({ search: 'applied' }).count() > 0 :
        rows.some(function (row) { return !row.hidden; });
    }

    function refresh() {
      var listing = getDataTable();
      rows.forEach(function (row) { row.hidden = listing ? false : !matches(row); });
      if (listing) { listing.draw(); }
      updateEmpty();
    }

    function renderPills() {
      pills.replaceChildren();
      selectedTopics.forEach(function (topic) {
        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'badge topic-pill';
        button.textContent = topic + ' \u00d7';
        button.setAttribute('aria-label', pills.dataset.removeLabel + ': ' + topic);
        button.addEventListener('click', function () {
          selectedTopics.delete(topic);
          renderPills();
          refresh();
          topicInput.focus();
        });
        pills.appendChild(button);
      });
      Array.from(topicInput.options).forEach(function (option) {
        option.disabled = selectedTopics.has(option.value);
      });
    }

    nameInput.addEventListener('input', refresh);
    nameInput.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') { event.preventDefault(); }
    });
    topicInput.addEventListener('change', function () {
      if (topicInput.value) { selectedTopics.add(topicInput.value); }
      topicInput.value = '';
      renderPills();
      refresh();
    });
    document.getElementById('clear-server-filters').addEventListener('click', function () {
      nameInput.value = '';
      selectedTopics.clear();
      renderPills();
      var listing = getDataTable();
      if (listing) { listing.search(''); }
      refresh();
    });

    if (window.jQuery && jQuery.fn.DataTable) {
      jQuery.fn.dataTable.ext.search.push(function (settings, _data, dataIndex) {
        return settings.nTable !== table || matches(settings.aoData[dataIndex].nTr);
      });
      jQuery(table).on('init.dt', refresh).on('draw.dt', updateEmpty);
    }
    filters.hidden = false;
    refresh();

    var status = document.getElementById('subscription-status');
    if (!form) { return; }
    table.addEventListener('change', function (event) {
      var radio = event.target;
      var group = radio.closest ? radio.closest('.segmented[data-url]') : null;
      if (!group || radio.type !== 'radio') { return; }
      var radios = Array.from(group.querySelectorAll('input[type=radio]'));
      var previous = radios.find(function (r) { return r !== radio; });
      var wasDisabled = radios.map(function (r) { return r.disabled; });
      radios.forEach(function (r) { r.disabled = true; });
      var body = new URLSearchParams({ action: radio.value, csrf_token: form.dataset.csrf });
      fetch(group.dataset.url, {
        method: 'POST',
        headers: { 'Accept': 'application/json', 'X-CSRFToken': form.dataset.csrf },
        body: body,
        credentials: 'same-origin'
      }).then(function (response) {
        if (!response.ok) { throw new Error(response.status); }
        status.textContent = form.dataset.saved;
      }).catch(function () {
        previous.checked = true;
        status.textContent = form.dataset.error;
      }).then(function () {
        radios.forEach(function (r, i) { r.disabled = wasDisabled[i]; });
        // after a failed subscribe the "subscribe" radio stays enabled; after a successful
        // unsubscribe of an unusable server it must be disabled again
        var sub = radios[0];
        if (!sub.checked && group.dataset.selectable === '0') { sub.disabled = true; }
      });
    });
  });
})();
