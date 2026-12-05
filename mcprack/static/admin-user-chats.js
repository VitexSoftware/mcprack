(function () {
  'use strict';
  Array.prototype.forEach.call(document.querySelectorAll('[data-delete-chat]'), function (button) {
    button.addEventListener('click', function () {
      if (!window.confirm('Delete this saved chat and all of its files?')) return;
      button.disabled = true;
      fetch(button.dataset.deleteChat, {
        method: 'POST',
        headers: {
          'Accept': 'application/json',
          'X-CSRFToken': button.dataset.csrf
        },
        credentials: 'same-origin'
      }).then(function (response) {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json().catch(function () { throw new Error('Re-authentication required.'); });
      }).then(function (data) {
        if (!data.deleted) throw new Error('Chat was not deleted.');
        button.closest('li').remove();
      }).catch(function () {
        button.disabled = false;
      });
    });
  });
}());
