// Job Radar dashboard behaviour: theme switch, long-text expanders, client-side table filters, the jobs status
// menu, keyboard shortcut.
// Server rendering and HTMX do everything else.

// ------------------------------------------------------------------ theme: system | light | dark
(() => {
  const KEY = "jr-theme", root = document.documentElement, mq = matchMedia("(prefers-color-scheme: dark)");
  const pref = () => localStorage.getItem(KEY) || "system";

  function apply(p, animate) {
    const theme = p === "dark" || (p === "system" && mq.matches) ? "dark" : "light";
    const changed = root.dataset.theme !== theme;
    if (changed && animate) {
      root.classList.add("theme-anim");
      setTimeout(() => root.classList.remove("theme-anim"), 300);
    }
    root.dataset.theme = theme;
    document.querySelectorAll("[data-theme-set]").forEach(b =>
      b.setAttribute("aria-pressed", String(b.dataset.themeSet === p)));
    if (changed) document.dispatchEvent(new CustomEvent("themechange", { detail: theme }));
  }

  document.addEventListener("click", e => {
    const b = e.target.closest("[data-theme-set]");
    if (!b) return;
    localStorage.setItem(KEY, b.dataset.themeSet);
    apply(b.dataset.themeSet, true);
  });
  mq.addEventListener("change", () => apply(pref(), true));
  apply(pref(), false);
})();

// ------------------------------------------------------------------ expanders for long text
function initCollapsibles(scope = document) {
  scope.querySelectorAll("[data-collapsible]").forEach(el => {
    const btn = document.querySelector(`[data-expand="${el.id}"]`);
    if (el.scrollHeight <= el.clientHeight + 60) {  // short enough: show it whole
      el.classList.add("open");
      btn?.remove();
    }
  });
}
document.addEventListener("click", e => {
  const t = e.target.closest("[data-expand]");
  if (!t) return;
  const el = document.getElementById(t.dataset.expand);
  const open = el.classList.toggle("open");
  t.querySelector("span").textContent = open ? t.dataset.less : t.dataset.more;
  if (!open) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
});

// ------------------------------------------------------------------ client-side table filters
// <input data-filter="#t">, facet groups <div data-facet="kind" data-for="#t"> with <button data-value>, and rows
// <tr data-text="…" data-kind="…">. A `data-count="#t"` element shows how many rows are visible.
function filterTable(sel) {
  const table = document.querySelector(sel);
  if (!table) return;
  const q = (document.querySelector(`[data-filter="${sel}"]`)?.value || "").trim().toLowerCase();
  const facets = [...document.querySelectorAll(`[data-facet][data-for="${sel}"]`)].map(g =>
    [g.dataset.facet, g.querySelector('[aria-pressed="true"]')?.dataset.value || ""]);
  let shown = 0;
  table.querySelectorAll("tbody tr[data-text]").forEach(r => {
    const ok = (!q || r.dataset.text.includes(q)) && facets.every(([k, v]) => !v || (r.dataset[k] || "").split(" ").includes(v));
    r.hidden = !ok;
    if (ok) shown++;
  });
  document.querySelectorAll(`[data-count="${sel}"]`).forEach(c => (c.textContent = shown.toLocaleString("en")));
  const none = table.querySelector("tr.no-rows");
  if (none) none.hidden = shown > 0;
}
document.addEventListener("input", e => {
  const sel = e.target.dataset?.filter;
  if (sel) filterTable(sel);
});
document.addEventListener("click", e => {
  const b = e.target.closest("[data-facet] > [data-value]");
  if (!b) return;
  const group = b.parentElement;
  const unpress = group.hasAttribute("data-toggle") && b.getAttribute("aria-pressed") === "true";
  group.querySelectorAll("[data-value]").forEach(x => x.setAttribute("aria-pressed", "false"));
  if (unpress) group.querySelector('[data-value=""]')?.setAttribute("aria-pressed", "true");
  else b.setAttribute("aria-pressed", "true");
  // groups that filter the same table on the same key stay in step (stat tiles + segmented control)
  const value = unpress ? "" : b.dataset.value;
  document.querySelectorAll(`[data-facet="${group.dataset.facet}"][data-for="${group.dataset.for}"]`).forEach(g => {
    if (g === group) return;
    g.querySelectorAll("[data-value]").forEach(x => x.setAttribute("aria-pressed", String(x.dataset.value === value)));
  });
  filterTable(group.dataset.for);
});

// ------------------------------------------------------------------ multi-choice dropdown (the jobs status filter)
// <details data-multi> holds a hidden input (what the form sends: a bundle key or a comma list), bundle buttons
// <button data-preset="key" data-label data-statuses="a,b">, and unnamed checkboxes. A change updates the hidden
// input and fires `change` on it; the filter form ignores the checkboxes themselves (they have no name).
const capital = s => s.charAt(0).toUpperCase() + s.slice(1);
const sameSet = (a, b) => a.length === b.length && a.every(x => b.includes(x));

function renderMulti(dd) {
  const picked = [...dd.querySelectorAll("input[type=checkbox]:checked")].map(b => b.value);
  const preset = [...dd.querySelectorAll("[data-preset]")].find(p => sameSet(p.dataset.statuses.split(","), picked));
  dd.querySelectorAll("[data-preset]").forEach(p => p.setAttribute("aria-pressed", String(p === preset)));
  dd.querySelector("[data-multi-label]").textContent = preset ? preset.dataset.label
    : picked.length <= 2 ? picked.map(capital).join(" or ") : `${picked.length} statuses`;
  dd.querySelector("[data-multi-dots]").innerHTML = picked.map(s => `<i class="sdot" data-status="${s}"></i>`).join("");
  return preset ? preset.dataset.preset : picked.join(",");
}

function commitMulti(dd) {
  dd.querySelectorAll("input[type=checkbox]").forEach(b => (b.defaultChecked = b.checked));  // survives history snapshots
  const input = dd.querySelector("input[type=hidden]"), value = renderMulti(dd);
  if (input.value === value) return;
  input.value = value;
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

function setMulti(dd, statuses) {
  dd.querySelectorAll("input[type=checkbox]").forEach(b => (b.checked = statuses.includes(b.value)));
}

// the checkboxes follow the hidden input (page load, back/forward)
function syncMulti(dd) {
  const v = dd.querySelector("input[type=hidden]").value;
  const preset = dd.querySelector(`[data-preset="${CSS.escape(v)}"]`);
  setMulti(dd, preset ? preset.dataset.statuses.split(",") : v.split(","));
  dd.querySelectorAll("input[type=checkbox]").forEach(b => (b.defaultChecked = b.checked));
  renderMulti(dd);
}

function closeMulti(dd, focus) {
  dd.open = false;
  if (focus) dd.querySelector("summary").focus();
}

document.addEventListener("click", e => {
  const dd = e.target.closest("[data-multi]");
  document.querySelectorAll("details[data-multi][open]").forEach(d => d !== dd && closeMulti(d));
  const pick = dd && e.target.closest("[data-preset], [data-only]");
  if (!pick) return;
  e.preventDefault();
  setMulti(dd, pick.dataset.only ? [pick.dataset.only] : pick.dataset.statuses.split(","));
  commitMulti(dd);
  closeMulti(dd, true);
});
document.addEventListener("change", e => {
  const dd = e.target.type === "checkbox" && e.target.closest("[data-multi]");
  if (!dd) return;
  if (!dd.querySelector("input[type=checkbox]:checked")) e.target.checked = true;  // keep at least one status
  commitMulti(dd);
});
document.addEventListener("keydown", e => {
  const dd = e.key === "Escape" && document.querySelector("details[data-multi][open]");
  if (dd) closeMulti(dd, true);
});
// a menu that would run off the right edge opens leftwards
document.addEventListener("toggle", e => {
  if (!e.target.matches?.("details[data-multi]") || !e.target.open) return;
  const menu = e.target.querySelector(".menu");
  menu.classList.remove("flip");
  if (menu.getBoundingClientRect().right > document.documentElement.clientWidth - 8) menu.classList.add("flip");
}, true);

// the menu's counts follow the other filters: the results carry them
document.addEventListener("htmx:afterSwap", () => {
  const raw = document.querySelector("[data-status-counts]")?.dataset.statusCounts;
  if (!raw) return;
  const counts = JSON.parse(raw), fmt = n => n.toLocaleString("en");
  document.querySelectorAll("[data-status-count]").forEach(n => (n.textContent = fmt(counts[n.dataset.statusCount] || 0)));
  document.querySelectorAll("[data-preset]").forEach(p => {
    const n = p.querySelector("[data-preset-count]");
    if (n) n.textContent = fmt(p.dataset.statuses.split(",").reduce((t, s) => t + (counts[s] || 0), 0));
  });
});

// Back/forward restores the page from htmx's cache, filter form included: set the filters from the URL again.
document.addEventListener("htmx:historyRestore", () => {
  document.querySelectorAll("form[data-defaults]").forEach(form => {
    const params = new URLSearchParams(location.search), defaults = JSON.parse(form.dataset.defaults);
    for (const el of form.elements) {
      if (!el.name) continue;
      if (el.type === "checkbox") el.checked = params.get(el.name) === el.value;
      else el.value = params.get(el.name) ?? defaults[el.name] ?? "";
    }
    form.querySelectorAll("[data-multi]").forEach(syncMulti);
  });
});

// ------------------------------------------------------------------ "/" focuses the page's search box
document.addEventListener("keydown", e => {
  if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || document.activeElement?.isContentEditable) return;
  const box = document.querySelector("[data-search]");
  if (box) { e.preventDefault(); box.focus(); box.select(); }
});

document.addEventListener("DOMContentLoaded", () => {
  initCollapsibles();
  document.querySelectorAll("[data-filter]").forEach(i => filterTable(i.dataset.filter));
  document.querySelectorAll("[data-multi]").forEach(syncMulti);
});
document.addEventListener("htmx:afterSwap", e => initCollapsibles(e.target));

// <a data-set="field" data-value="v"> inside a filter form: set that field and submit the form, so the request comes
// from the form (with whatever is typed in its search box). A link sending its own request breaks when the response
// replaces the link itself (hx-select-oob): htmx then finds no hx-select above the detached link and pastes the whole
// page into the target. Modified clicks still open the href in a new tab.
document.addEventListener("click", e => {
  const a = e.target.closest("a[data-set]");
  if (!a || !window.htmx || e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  const form = a.closest("form");
  const field = form?.elements[a.dataset.set];
  if (!field) return;
  e.preventDefault();
  field.value = a.dataset.value;
  form.requestSubmit();
});

// Filter forms leave their default values out of the URL (/jobs?q=python rather than ?q=python&min=0&verdict=…).
document.addEventListener("htmx:configRequest", e => {
  const defaults = e.detail.elt.dataset?.defaults;
  if (!defaults || e.detail.verb !== "get") return;
  for (const [k, v] of Object.entries(JSON.parse(defaults))) {
    if (k in e.detail.parameters && String(e.detail.parameters[k]) === v) delete e.detail.parameters[k];
  }
});

// Leaving the page must beat a filter request still in flight: its history push would cancel the navigation
// (type in the search box, click a job, and nothing happens).
window.addEventListener("beforeunload", () => {
  if (window.htmx) document.querySelectorAll("[hx-get]").forEach(el => htmx.trigger(el, "htmx:abort"));
});
