// INFRA-560 dashboard theme, ported from the approved north-star mockup's
// ``theme.js`` (recovery-notes/dashboard-north-star-2026-09-15/mockup): a
// System/Light/Dark preference persisted in localStorage and applied before
// first paint. Changing appearance never rebuilds the graph or its editors;
// an OS change only re-applies when the preference is "system".
(() => {
  "use strict";
  const key = "jo-dashboard-theme";
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const MODES = ["system", "light", "dark"];
  // Every preference -- stored or picked -- passes this one check, so an
  // edited <option> value or a tampered localStorage entry never becomes
  // a data-mode.
  function valid(value) { return MODES.indexOf(value) === -1 ? "system" : value; }
  let preference = "system";
  try { preference = valid(window.localStorage.getItem(key)); } catch (error) { preference = "system"; }

  function apply() {
    const mode = preference === "system" ? (system.matches ? "dark" : "light") : preference;
    const root = document.documentElement;
    root.dataset.theme = "jo";
    root.dataset.mode = mode;
    root.classList.toggle("dark", mode === "dark");
    root.dataset.themePreference = preference;
    const picker = document.getElementById("themePreference");
    if (picker) picker.value = preference;
  }

  apply();
  system.addEventListener("change", () => { if (preference === "system") apply(); });
  document.addEventListener("DOMContentLoaded", () => {
    apply();
    const picker = document.getElementById("themePreference");
    if (!picker) return;
    picker.addEventListener("change", (event) => {
      preference = valid(event.target.value);
      try { window.localStorage.setItem(key, preference); } catch (error) { /* per-viewer only */ }
      apply();
    });
  });
})();
