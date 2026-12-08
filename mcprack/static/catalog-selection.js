(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var form = document.getElementById('server-selection-form');
    var table = document.getElementById('server-selection-table');
    if (!form || !table) { return; }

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

    form.addEventListener('submit', function (event) {
      // the group editor (server-groups.js) borrows the checkboxes: they are
      // not the subscription while it is open
      if (form.dataset.groupEditing) { event.preventDefault(); return; }
      var dataTable = getDataTable();
      if (!dataTable) { return; }
      dataTable.$('input[name="server_id"]:checked:not(:disabled)', {
        page: 'all',
        search: 'none'
      }).each(function () {
        var hidden = document.createElement('input');
        hidden.type = 'hidden';
        hidden.name = 'server_id';
        hidden.value = this.value;
        form.appendChild(hidden);
        this.disabled = true;
      });
    });
  });
})();