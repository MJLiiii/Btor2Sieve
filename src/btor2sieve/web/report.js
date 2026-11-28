/* Enhance the already-readable report; no requests or duplicated JSON payload. */
(() => {
  "use strict";
  const form = document.getElementById("filters");
  if (!form) return;

  const search = document.getElementById("search");
  const visible = document.getElementById("visible");
  const empty = document.getElementById("no-matches");
  const selects = [...form.querySelectorAll("select[data-filter]")];
  // Read the DOM once. Hidden disclosure contents are included in textContent.
  const items = [...document.querySelectorAll(form.dataset.items)].map(element => ({
    element,
    text: element.textContent.toLowerCase(),
    values: { ...element.dataset },
  }));
  const noun = form.dataset.noun;
  let frame = 0;
  let announcement = 0;

  function apply() {
    frame = 0;
    const query = search.value.toLowerCase();
    const filters = selects
      .filter(select => select.value !== "")
      .map(select => [select.dataset.filter, select.value]);
    let count = 0;
    // Batch writes without layout reads; don't rewrite unchanged visibility.
    for (const item of items) {
      const matches = item.text.includes(query)
        && filters.every(([key, value]) => item.values[key] === value);
      if (item.element.hidden === matches) item.element.hidden = !matches;
      if (matches) count++;
    }
    empty.hidden = count !== 0 || items.length === 0;
    const message = `${count.toLocaleString()} of ${items.length.toLocaleString()} ${noun} shown`;
    announcement = window.setTimeout(() => {
      if (visible.textContent !== message) visible.textContent = message;
    }, 200);
  }

  function schedule() {
    window.cancelAnimationFrame(frame);
    window.clearTimeout(announcement);
    frame = window.requestAnimationFrame(apply);
  }

  form.addEventListener("input", schedule);
  form.addEventListener("change", schedule);
  // Form controls return to their defaults after the reset event, before this frame.
  form.addEventListener("reset", schedule);
  form.addEventListener("submit", event => event.preventDefault());
  window.addEventListener("pageshow", schedule);
  form.hidden = false;
  schedule();
})();
