// Client configuration page: type-ahead over the application links (which
// keep working without JavaScript), group select and the reader's OS row.
document.addEventListener("DOMContentLoaded", function () {
  var select = document.querySelector("select[data-auto-submit]");
  if (select) {
    select.addEventListener("change", function () {
      select.form.submit();
    });
  }

  var platform = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "";
  var os = /win/i.test(platform) ? "Windows" : /mac/i.test(platform) ? "macOS" : "Linux";
  document.querySelectorAll(".client-detail .config-paths td:first-child").forEach(function (cell) {
    if (cell.textContent.indexOf(os) !== -1) {
      cell.parentElement.classList.add("os-current");
    }
  });

  var box = document.getElementById("client-search");
  if (!box) {
    return;
  }
  var input = document.getElementById("client-search-input");
  var list = document.getElementById("client-search-list");
  var empty = box.querySelector(".client-search-empty");
  var apps = Array.from(document.querySelectorAll(".client-chip"));
  var matches = [];
  var index = 0;

  function normalize(text) {
    return text.toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");
  }

  function close() {
    list.hidden = true;
    empty.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function highlight() {
    Array.from(list.children).forEach(function (option, i) {
      option.setAttribute("aria-selected", i === index ? "true" : "false");
    });
    if (list.children[index]) {
      input.setAttribute("aria-activedescendant", list.children[index].id);
      list.children[index].scrollIntoView({ block: "nearest" });
    }
  }

  function open() {
    var words = normalize(input.value).split(/\s+/).filter(Boolean);
    matches = apps.filter(function (app) {
      var haystack = normalize(app.dataset.search);
      return words.every(function (word) { return haystack.indexOf(word) !== -1; });
    });
    index = 0;
    list.textContent = "";
    matches.forEach(function (app) {
      var option = document.createElement("li");
      option.id = "client-option-" + app.dataset.client;
      option.setAttribute("role", "option");
      Array.from(app.childNodes).forEach(function (node) {
        option.appendChild(node.cloneNode(true));
      });
      // mousedown, so the input's blur does not close the list first
      option.addEventListener("mousedown", function (event) {
        event.preventDefault();
        window.location.assign(app.href);
      });
      list.appendChild(option);
    });
    list.hidden = matches.length === 0;
    empty.hidden = matches.length !== 0;
    input.setAttribute("aria-expanded", matches.length ? "true" : "false");
    highlight();
  }

  box.hidden = false;
  input.addEventListener("input", open);
  input.addEventListener("click", open);
  input.addEventListener("blur", close);
  input.addEventListener("keydown", function (event) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (list.hidden) {
        open();
        return;
      }
      index = (index + (event.key === "ArrowDown" ? 1 : matches.length - 1)) % matches.length;
      highlight();
    } else if (event.key === "Enter" && !list.hidden && matches[index]) {
      event.preventDefault();
      window.location.assign(matches[index].href);
    } else if (event.key === "Escape") {
      close();
    }
  });
});
