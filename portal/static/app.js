/* Gujarat Gazette search portal — front-end controller */
(() => {
  "use strict";

  const state = {
    q: "",
    year: "",
    type: "",
    part: "",
    press: "",
    department: "",
    date_from: "",
    date_to: "",
    has_pdf: false,
    page: 1,
    pages: 0,
    sort: "date_desc",
  };

  const els = {};
  let meta = null;
  let inflight = null;
  let searchTimer = null;

  const NUMBER = new Intl.NumberFormat("en-GB");
  const fmt = (n) => NUMBER.format(Number(n) || 0);

  const $ = (id) => document.getElementById(id);

  function cacheEls() {
    els.q = $("q");
    els.searchForm = $("search-form");
    els.filters = $("filters");
    els.filterForm = $("filters-form");
    els.filtersToggle = $("filters-toggle");
    els.clear = $("clear-filters");
    els.year = $("filter-year");
    els.type = $("filter-type");
    els.part = $("filter-part");
    els.press = $("filter-press");
    els.department = $("filter-department");
    els.dateFrom = $("filter-date-from");
    els.dateTo = $("filter-date-to");
    els.hasPdf = $("filter-has-pdf");
    els.sort = $("sort");
    els.resultCount = $("result-count");
    els.resultList = $("result-list");
    els.pagination = $("pagination");
    els.results = $("results");
    els.statTotal = $("stat-total");
    els.statPdfs = $("stat-pdfs");
    els.statText = $("stat-text");
    els.statRange = $("stat-range");
    els.footerBuilt = $("footer-built");
  }

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function readUrl() {
    const p = new URLSearchParams(window.location.search);
    const iso = (v) => (/^\d{4}-\d{2}-\d{2}$/.test(v || "") ? v : "");
    state.q = (p.get("q") || "").slice(0, 200);
    state.year = p.get("year") || "";
    state.type = p.get("type") || "";
    state.part = p.get("part") || "";
    state.press = p.get("press") || "";
    state.department = p.get("department") || "";
    state.date_from = iso(p.get("date_from"));
    state.date_to = iso(p.get("date_to"));
    state.has_pdf = ["1", "true"].includes(p.get("has_pdf") || "");
    state.page = Math.max(1, parseInt(p.get("page") || "1", 10) || 1);
    const sort = p.get("sort") || "date_desc";
    state.sort = ["date_desc", "date_asc", "relevance"].includes(sort) ? sort : "date_desc";
  }

  function writeUrl() {
    const p = new URLSearchParams();
    if (state.q) p.set("q", state.q);
    if (state.year) p.set("year", state.year);
    if (state.type) p.set("type", state.type);
    if (state.part) p.set("part", state.part);
    if (state.press) p.set("press", state.press);
    if (state.department) p.set("department", state.department);
    if (state.date_from) p.set("date_from", state.date_from);
    if (state.date_to) p.set("date_to", state.date_to);
    if (state.has_pdf) p.set("has_pdf", "1");
    if (state.page > 1) p.set("page", String(state.page));
    if (state.sort !== "date_desc") p.set("sort", state.sort);
    const qs = p.toString();
    window.history.replaceState(null, "", qs ? `?${qs}` : window.location.pathname);
  }

  function buildQuery() {
    const p = new URLSearchParams();
    if (state.q) p.set("q", state.q);
    if (state.year) p.set("year", state.year);
    if (state.type) p.set("type", state.type);
    if (state.part) p.set("part", state.part);
    if (state.press) p.set("press", state.press);
    if (state.department) p.set("department", state.department);
    if (state.date_from) p.set("date_from", state.date_from);
    if (state.date_to) p.set("date_to", state.date_to);
    if (state.has_pdf) p.set("has_pdf", "1");
    p.set("page", String(state.page));
    p.set("page_size", "20");
    p.set("sort", state.sort);
    return p.toString();
  }

  async function fetchJson(url) {
    const res = await fetch(url, { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  function populateSelect(select, items, placeholder) {
    const current = select.value;
    const html = [`<option value="">${esc(placeholder)}</option>`].concat(
      items.map((item) => `<option value="${esc(item.value)}">${esc(item.label)}</option>`)
    );
    select.innerHTML = html.join("");
    if ([...select.options].some((option) => option.value === current)) {
      select.value = current;
    }
  }

  function shortDept(value) {
    return /^This Gazette may contain multiple/i.test(value)
      ? "Multiple departments / offices"
      : value;
  }

  function rangeLabel(min, max) {
    if (!min || !max) return "—";
    const a = new Date(`${min}T00:00:00`);
    const b = new Date(`${max}T00:00:00`);
    const month = (d) => d.toLocaleString("en-GB", { month: "short" });
    if (a.getFullYear() !== b.getFullYear()) {
      return `${month(a)} ${a.getFullYear()} – ${month(b)} ${b.getFullYear()}`;
    }
    if (a.getMonth() === b.getMonth()) {
      return `${month(a)} ${a.getFullYear()}`;
    }
    return `${month(a)}–${month(b)} ${b.getFullYear()}`;
  }

  function applyMeta(payload) {
    meta = payload;
    els.statTotal.textContent = fmt(meta.total);
    els.statPdfs.textContent = fmt(meta.with_pdf);
    els.statText.textContent = fmt(meta.with_text ?? 0);
    els.statRange.textContent = rangeLabel(meta.date_min, meta.date_max);

    populateSelect(
      els.year,
      meta.years.map((y) => ({ value: String(y.year), label: `${y.year} (${fmt(y.count)})` })),
      "All years"
    );
    populateSelect(
      els.type,
      meta.types.map((t) => ({ value: t.value, label: `${t.value} (${fmt(t.count)})` })),
      "All types"
    );
    populateSelect(
      els.part,
      meta.parts.map((p) => ({ value: p.value, label: `${p.value} (${fmt(p.count)})` })),
      "All parts"
    );
    populateSelect(
      els.press,
      meta.presses.map((p) => ({ value: p.value, label: `${p.value} (${fmt(p.count)})` })),
      "All presses"
    );
    populateSelect(
      els.department,
      meta.departments.map((d) => ({ value: d.value, label: `${shortDept(d.value)} (${fmt(d.count)})` })),
      "All departments"
    );

    // Drop URL values that no longer exist in the index.
    if (state.year && !meta.years.some((y) => String(y.year) === state.year)) state.year = "";
    if (state.type && !meta.types.some((t) => t.value === state.type)) state.type = "";
    if (state.part && !meta.parts.some((p) => p.value === state.part)) state.part = "";
    if (state.press && !meta.presses.some((p) => p.value === state.press)) state.press = "";
    if (state.department && !meta.departments.some((d) => d.value === state.department)) {
      state.department = "";
    }

    if (meta.built_at) {
      const built = new Date(meta.built_at);
      els.footerBuilt.textContent = `Snapshot ${built.toLocaleDateString("en-GB", {
        day: "numeric", month: "short", year: "numeric",
      })}`;
    }
  }

  function syncForm() {
    els.q.value = state.q;
    els.year.value = state.year;
    els.type.value = state.type;
    els.part.value = state.part;
    els.press.value = state.press;
    els.department.value = state.department;
    els.dateFrom.value = state.date_from;
    els.dateTo.value = state.date_to;
    els.hasPdf.checked = state.has_pdf;
    els.sort.value = state.sort;
  }

  function skeleton() {
    const row = `
      <div class="skeleton" aria-hidden="true">
        <div class="sk sk--date"></div>
        <div>
          <div class="sk sk--line" style="width:28%"></div>
          <div class="sk sk--line"></div>
          <div class="sk sk--line sk--line-sm"></div>
        </div>
      </div>`;
    els.resultList.innerHTML = row.repeat(4);
  }

  function snippetHtml(text) {
    return esc(text)
      .replace(/\[\[/g, "<mark>")
      .replace(/\]\]/g, "</mark>");
  }

  function resultItem(item, index) {
    const parsed = item.date ? new Date(`${item.date}T00:00:00`) : null;
    const valid = parsed && !Number.isNaN(parsed.getTime());
    const day = valid ? String(parsed.getDate()).padStart(2, "0") : "—";
    const month = valid ? parsed.toLocaleString("en-GB", { month: "short" }).toUpperCase() : "";
    const year = valid ? parsed.getFullYear() : "";

    const dept = item.department || "Department not listed";
    const multi = /^This Gazette may contain multiple/i.test(dept);
    const title = multi ? "Multiple departments / offices" : dept;

    const badges = [];
    if (item.type) {
      const cls = item.type.toLowerCase() === "extraordinary" ? "badge--extraordinary" : "badge--ordinary";
      badges.push(`<span class="badge ${cls}">${esc(item.type)}</span>`);
    }
    if (item.part) badges.push(`<span class="badge badge--part">${esc(item.part)}</span>`);
    if (!item.has_pdf) badges.push(`<span class="badge badge--index">Index only</span>`);
    const issue = item.issue_no
      ? `<span class="result__issue">Issue ${esc(item.issue_no)}</span>`
      : "";
    const snippet = item.snippet
      ? `<p class="result__snippet">${snippetHtml(item.snippet)}</p>`
      : "";

    let actions;
    if (item.has_pdf && item.pdf_url) {
      actions = `
        <a class="btn-pdf" href="${esc(item.pdf_url)}" target="_blank" rel="noopener">View PDF <span aria-hidden="true">↗</span></a>
        <a class="result__download" href="${esc(item.download_url)}">Download</a>`;
    } else {
      actions = `<span class="badge badge--index">No PDF</span>`;
    }

    return `
      <article class="result" style="--i:${Math.min(index, 12)}">
        <div class="result__date"${valid ? ` aria-label="${esc(parsed.toDateString())}"` : ""}>
          <span class="result__day">${day}</span>
          <span class="result__month">${month}</span>
          <span class="result__year">${year}</span>
        </div>
        <div class="result__body">
          <div class="result__badges">${badges.join("")}${issue}</div>
          <h3 class="result__title${multi ? " result__title--muted" : ""}">${esc(title)}</h3>
          ${snippet}
          <p class="result__press">${esc(item.press || "")}</p>
        </div>
        <div class="result__actions">${actions}</div>
      </article>`;
  }

  function pageWindow(current, total) {
    if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
    const wanted = new Set([1, total, current, current - 1, current + 1]);
    if (current <= 3) [2, 3, 4].forEach((p) => wanted.add(p));
    if (current >= total - 2) [total - 1, total - 2, total - 3].forEach((p) => wanted.add(p));
    const sorted = [...wanted].filter((p) => p >= 1 && p <= total).sort((a, b) => a - b);
    const out = [];
    let previous = 0;
    for (const p of sorted) {
      if (p - previous > 1) out.push("…");
      out.push(p);
      previous = p;
    }
    return out;
  }

  function renderPagination(page, pages) {
    state.pages = pages;
    if (pages <= 1) {
      els.pagination.replaceChildren();
      return;
    }
    const parts = [
      `<button class="page-btn" type="button" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""} aria-label="Previous page">←</button>`,
    ];
    for (const value of pageWindow(page, pages)) {
      if (value === "…") {
        parts.push('<span class="page-ellipsis" aria-hidden="true">…</span>');
      } else {
        const active = value === page;
        parts.push(
          `<button class="page-btn${active ? " is-active" : ""}" type="button" data-page="${value}"${active ? ' aria-current="page"' : ""}>${value}</button>`
        );
      }
    }
    parts.push(
      `<button class="page-btn" type="button" data-page="${page + 1}" ${page >= pages ? "disabled" : ""} aria-label="Next page">→</button>`
    );
    els.pagination.innerHTML = parts.join("");
  }

  function showEmpty() {
    els.pagination.replaceChildren();
    els.resultList.innerHTML = `
      <div class="empty">
        <div class="empty__seal" aria-hidden="true">§</div>
        <h3>No gazettes match those filters.</h3>
        <p>Try a broader keyword, remove a filter, or search by department name.</p>
        <button type="button" data-clear>Clear filters</button>
      </div>`;
  }

  function showError(error) {
    els.pagination.replaceChildren();
    els.resultList.innerHTML = `
      <div class="empty">
        <div class="empty__seal" aria-hidden="true">!</div>
        <h3>The archive could not be reached.</h3>
        <p>${esc(error.message || "Unknown error")}</p>
        <button type="button" data-retry>Try again</button>
      </div>`;
  }

  function render(data) {
    const start = data.total ? (data.page - 1) * data.page_size + 1 : 0;
    const end = Math.min(data.page * data.page_size, data.total);
    const forQuery = state.q ? ` for “${esc(state.q)}”` : "";
    els.resultCount.innerHTML = data.total
      ? `Showing <strong>${fmt(start)}–${fmt(end)}</strong> of <strong>${fmt(data.total)}</strong> ${data.total === 1 ? "record" : "records"}${forQuery}`
      : `No records${forQuery}`;

    if (!data.items.length) {
      showEmpty();
      return;
    }
    els.resultList.innerHTML = data.items.map(resultItem).join("");
    renderPagination(data.page, data.pages);
  }

  async function loadResults() {
    if (inflight) inflight.abort();
    inflight = new AbortController();
    els.resultList.setAttribute("aria-busy", "true");
    els.resultCount.textContent = "Searching the archive…";
    els.pagination.replaceChildren();
    skeleton();

    try {
      const res = await fetch(`/api/gazettes?${buildQuery()}`, {
        signal: inflight.signal,
        headers: { Accept: "application/json" },
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      render(await res.json());
    } catch (error) {
      if (error.name !== "AbortError") showError(error);
    } finally {
      els.resultList.setAttribute("aria-busy", "false");
    }
  }

  function revealResults(always) {
    if (always || window.matchMedia("(max-width: 980px)").matches) {
      els.results.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  function applyFilters() {
    state.year = els.year.value;
    state.type = els.type.value;
    state.part = els.part.value;
    state.press = els.press.value;
    state.department = els.department.value;
    state.date_from = els.dateFrom.value;
    state.date_to = els.dateTo.value;
    state.has_pdf = els.hasPdf.checked;

    if (state.date_from && state.date_to && state.date_from > state.date_to) {
      state.date_to = state.date_from;
      els.dateTo.value = state.date_from;
    }

    state.page = 1;
    writeUrl();
    loadResults();
    revealResults(false);
  }

  function clearAll() {
    state.q = "";
    state.year = "";
    state.type = "";
    state.part = "";
    state.press = "";
    state.department = "";
    state.date_from = "";
    state.date_to = "";
    state.has_pdf = false;
    state.sort = "date_desc";
    state.page = 1;

    els.q.value = "";
    els.filterForm.reset();
    els.hasPdf.checked = false;
    els.sort.value = "date_desc";
    writeUrl();
    loadResults();
  }

  function bindEvents() {
    els.searchForm.addEventListener("submit", (event) => {
      event.preventDefault();
      clearTimeout(searchTimer);
      state.q = els.q.value.trim();
      state.page = 1;
      writeUrl();
      loadResults();
      revealResults(true);
    });

    els.q.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.q = els.q.value.trim();
        state.page = 1;
        writeUrl();
        loadResults();
      }, 500);
    });

    els.filterForm.addEventListener("change", applyFilters);
    els.sort.addEventListener("change", () => {
      state.sort = els.sort.value;
      state.page = 1;
      writeUrl();
      loadResults();
    });

    els.clear.addEventListener("click", clearAll);

    els.filtersToggle.addEventListener("click", () => {
      const open = els.filters.classList.toggle("is-open");
      els.filtersToggle.setAttribute("aria-expanded", String(open));
    });

    els.pagination.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-page]");
      if (!button || button.disabled) return;
      const page = Number(button.dataset.page);
      if (!page || page === state.page || page > state.pages) return;
      state.page = page;
      writeUrl();
      loadResults();
      els.results.scrollIntoView({ behavior: "smooth", block: "start" });
    });

    els.resultList.addEventListener("click", (event) => {
      if (event.target.closest("[data-clear]")) clearAll();
      if (event.target.closest("[data-retry]")) loadResults();
    });

    document.addEventListener("keydown", (event) => {
      if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) return;
      const tag = document.activeElement?.tagName;
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
      event.preventDefault();
      els.q.focus();
    });

    window.addEventListener("popstate", () => {
      readUrl();
      syncForm();
      loadResults();
    });
  }

  async function init() {
    cacheEls();
    readUrl();
    bindEvents();
    try {
      applyMeta(await fetchJson("/api/meta"));
      syncForm();
      writeUrl();
      loadResults();
    } catch (error) {
      els.statRange.textContent = "Unavailable";
      showError(error);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
