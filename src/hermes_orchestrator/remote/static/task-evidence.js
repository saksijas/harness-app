// INFRA-354: alert once per meaningful change. Each attention item carries
// a fingerprint of its owner record's identity and state; only fingerprints
// this browser tab has not already seen for this task are announced and
// highlighted, so an unchanged persistent failure never repeats its alert.
(function () {
  "use strict";
  var list = document.querySelector("[data-attention-scope]");
  if (!list) {
    return;
  }
  var key = "task-attention:" + list.getAttribute("data-attention-scope");
  var seen = [];
  try {
    seen = JSON.parse(window.sessionStorage.getItem(key) || "[]");
  } catch (error) {
    seen = [];
  }
  if (!Array.isArray(seen)) {
    seen = [];
  }
  var items = Array.prototype.slice.call(
    list.querySelectorAll("[data-fingerprint]")
  );
  var fresh = items.filter(function (item) {
    return seen.indexOf(item.getAttribute("data-fingerprint")) === -1;
  });
  fresh.forEach(function (item) {
    item.classList.add("attention--new");
  });
  var announcer = document.getElementById("te-attention-announcer");
  if (announcer && fresh.length) {
    announcer.textContent =
      fresh.length +
      " new attention item(s): " +
      fresh
        .map(function (item) {
          return item.getAttribute("data-summary");
        })
        .join("; ");
  }
  try {
    window.sessionStorage.setItem(
      key,
      JSON.stringify(
        items.map(function (item) {
          return item.getAttribute("data-fingerprint");
        })
      )
    );
  } catch (error) {
    // Storage unavailable: every item stays announced, which is the safe side.
  }
})();
