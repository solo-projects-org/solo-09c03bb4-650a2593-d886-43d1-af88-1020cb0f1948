/* Redaction editor: draw/delete markers on a page and preview the effective
 * coverage the server computes (manual marker + whole overlapping word boxes,
 * expanded transitively). Coordinates sent to the API are always image
 * pixels; the overlay scales with the rendered image size.
 */
(function () {
  "use strict";

  const docId = window.DOC_ID;
  const pages = window.INITIAL_PAGES.slice().sort((a, b) => a - b);

  const el = {
    image: document.getElementById("page-image"),
    overlay: document.getElementById("overlay"),
    wrap: document.getElementById("canvas-wrap"),
    pageNo: document.getElementById("page-no"),
    prev: document.getElementById("prev-page"),
    next: document.getElementById("next-page"),
    previewSolid: document.getElementById("preview-solid"),
    showWords: document.getElementById("show-words"),
    rectList: document.getElementById("rect-list"),
    exportBtn: document.getElementById("export-btn"),
    jobList: document.getElementById("job-list"),
  };

  const state = {
    pageNo: pages[0],
    page: null,            // server page state
    drawing: false,
    start: null,           // pixel coords where the drag started
    draft: null,           // in-progress rect in pixel coords
    pollTimer: null,
  };

  const api = {
    async get(url, opts) {
      const res = await fetch(url, opts);
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.status);
      return res.json();
    },
    page(n) { return this.get(`/api/documents/${docId}/pages/${n}`); },
    addRect(n, rect) {
      return this.get(`/api/documents/${docId}/pages/${n}/rects`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(rect),
      });
    },
    deleteRect(id) {
      return this.get(`/api/documents/${docId}/rects/${id}`, { method: "DELETE" });
    },
    jobs() { return this.get(`/api/documents/${docId}/jobs`); },
    createExport() {
      return this.get(`/api/documents/${docId}/exports`, { method: "POST" });
    },
  };

  // --- coordinate mapping ------------------------------------------------
  function displayScale() {
    // naturalWidth may be 0 before load; fall back to state dimensions.
    const w = el.image.naturalWidth || (state.page && state.page.width) || 1;
    return el.image.clientWidth / w;
  }

  function eventToPixel(ev) {
    const box = el.image.getBoundingClientRect();
    const scale = displayScale();
    const x = Math.min(Math.max(ev.clientX - box.left, 0), box.width) / scale;
    const y = Math.min(Math.max(ev.clientY - box.top, 0), box.height) / scale;
    return { x, y };
  }

  function px(v) { return (v * displayScale()).toFixed(2) + "px"; }

  // --- rendering ----------------------------------------------------------
  function clearOverlay() { el.overlay.innerHTML = ""; }

  function addBox(rect, cls, title, dataId) {
    const div = document.createElement("div");
    div.className = "box " + cls;
    div.style.left = px(rect.x0);
    div.style.top = px(rect.y0);
    div.style.width = px(rect.x1 - rect.x0);
    div.style.height = px(rect.y1 - rect.y0);
    if (title) div.title = title;
    if (dataId) div.dataset.id = dataId;
    el.overlay.appendChild(div);
    return div;
  }

  function render() {
    clearOverlay();
    const page = state.page;
    if (!page) return;
    const solid = el.previewSolid.checked;

    if (el.showWords.checked) {
      const covered = new Set(page.covered_word_ids);
      for (const w of page.words) {
        addBox(
          w.rect,
          covered.has(w.id) ? "word-box covered" : "word-box",
          `${w.id}: ${w.text}`,
        );
      }
    }

    for (const entry of page.effective_rects) {
      const isManual = entry.source === "manual";
      const cls = isManual
        ? (solid ? "manual solid" : "manual")
        : (solid ? "auto solid" : "auto");
      addBox(entry.rect, cls, isManual ? "手动遮盖框" : `自动扩展：整词 ${entry.word_id}`);
    }

    if (state.draft) addBox(state.draft, "draft", "正在绘制");
    renderRectList();
  }

  function renderRectList() {
    const page = state.page;
    el.rectList.innerHTML = "";
    if (!page) return;

    const covered = new Set(page.covered_word_ids);
    const manualSection = document.createElement("div");
    manualSection.innerHTML = `<h3>手动框（${page.manual_rects.length}）</h3>`;
    if (!page.manual_rects.length) {
      manualSection.insertAdjacentHTML("beforeend", '<p class="hint">暂无，在左侧页图拖拽绘制。</p>');
    }
    for (const r of page.manual_rects) {
      const row = document.createElement("div");
      row.className = "rect-row";
      const label = `(${Math.round(r.rect.x0)}, ${Math.round(r.rect.y0)}) – ` +
        `(${Math.round(r.rect.x1)}, ${Math.round(r.rect.y1)})`;
      row.innerHTML = `<span title="${label}">▰ ${label}</span>`;
      const btn = document.createElement("button");
      btn.textContent = "删除";
      btn.addEventListener("click", () => removeRect(r.id));
      row.appendChild(btn);
      manualSection.appendChild(row);
    }
    el.rectList.appendChild(manualSection);

    const autoWords = page.words.filter((w) => covered.has(w.id));
    const autoSection = document.createElement("div");
    autoSection.innerHTML = `<h3>联动整词遮盖（${autoWords.length} / ${page.words.length} 词）</h3>`;
    for (const w of autoWords) {
      const row = document.createElement("div");
      row.className = "rect-row word";
      row.innerHTML = `<span title="${w.id}">🔒 ${escapeHtml(w.text)}</span>`;
      autoSection.appendChild(row);
    }
    el.rectList.appendChild(autoSection);
  }

  function escapeHtml(s) {
    return s.replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // --- server actions -----------------------------------------------------
  async function loadPage(n) {
    state.pageNo = n;
    el.pageNo.textContent = n;
    state.page = await api.page(n);
    el.image.src = `/api/documents/${docId}/pages/${n}/image?ts=${Date.now()}`;
    el.prev.disabled = pages.indexOf(n) === 0;
    el.next.disabled = pages.indexOf(n) === pages.length - 1;
    await new Promise((resolve) => { el.image.onload = resolve; el.image.onerror = resolve; });
    render();
  }

  async function drawRect(rect) {
    try {
      state.page = await api.addRect(state.pageNo, rect);
      render();
    } catch (e) {
      alert("画框失败：" + e.message);
    }
  }

  async function removeRect(id) {
    try {
      state.page = await api.deleteRect(id);
      render();
    } catch (e) {
      alert("删除失败：" + e.message);
    }
  }

  // --- pointer interaction ------------------------------------------------
  el.overlay.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    el.overlay.setPointerCapture(ev.pointerId);
    state.drawing = true;
    state.start = eventToPixel(ev);
    state.draft = null;
  });

  el.overlay.addEventListener("pointermove", (ev) => {
    if (!state.drawing) return;
    const p = eventToPixel(ev);
    state.draft = {
      x0: Math.min(state.start.x, p.x),
      y0: Math.min(state.start.y, p.y),
      x1: Math.max(state.start.x, p.x),
      y1: Math.max(state.start.y, p.y),
    };
    render();
  });

  el.overlay.addEventListener("pointerup", (ev) => {
    if (!state.drawing) return;
    state.drawing = false;
    el.overlay.releasePointerCapture(ev.pointerId);
    const rect = state.draft;
    state.draft = null;
    if (!rect || rect.x1 - rect.x0 < 3 || rect.y1 - rect.y0 < 3) {
      render();
      return; // ignore accidental clicks
    }
    drawRect(rect);
  });

  el.overlay.addEventListener("pointercancel", () => {
    state.drawing = false;
    state.draft = null;
    render();
  });

  // --- page switching & view toggles -------------------------------------
  el.prev.addEventListener("click", () => {
    const i = pages.indexOf(state.pageNo);
    if (i > 0) loadPage(pages[i - 1]);
  });
  el.next.addEventListener("click", () => {
    const i = pages.indexOf(state.pageNo);
    if (i < pages.length - 1) loadPage(pages[i + 1]);
  });
  el.previewSolid.addEventListener("change", render);
  el.showWords.addEventListener("change", render);
  window.addEventListener("resize", render);

  // --- exports ------------------------------------------------------------
  function jobBadge(job) {
    const map = { pending: "等待中", running: "导出中…", done: "完成", error: "失败" };
    return map[job.status] || job.status;
  }

  async function refreshJobs() {
    const data = await api.jobs();
    el.jobList.innerHTML = "";
    if (!data.jobs.length) {
      el.jobList.innerHTML = '<p class="hint">尚无导出任务。</p>';
      return;
    }
    for (const job of data.jobs) {
      const row = document.createElement("div");
      row.className = "job-row " + job.status;
      const t = new Date(job.created_at * 1000).toLocaleTimeString();
      let html = `<div><b>${jobBadge(job)}</b> <span class="hint">${t}</span></div>`;
      if (job.status === "error") html += `<div class="job-error">${escapeHtml(job.error || "")}</div>`;
      if (job.status === "done") {
        html += `<a class="button small" href="/api/documents/${docId}/jobs/${job.id}/download">下载 PDF</a>`;
      }
      if (job.snapshot_summary) {
        html += `<div class="hint">快照：${job.snapshot_summary.pages.length} 页，` +
          `${job.snapshot_summary.manual_rect_total} 个手动框，` +
          `${job.snapshot_summary.word_total} 个 OCR 词</div>`;
      }
      row.innerHTML = html;
      el.jobList.appendChild(row);
    }
    const active = data.jobs.some((j) => j.status === "pending" || j.status === "running");
    el.exportBtn.disabled = active;
    el.exportBtn.textContent = active ? "有导出任务进行中…" : "开始导出可检索 PDF";
    if (active && !state.pollTimer) {
      state.pollTimer = setInterval(async () => {
        await refreshJobs().catch(() => {});
        if (!document.querySelector(".job-row.running, .job-row.pending")) {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
        }
      }, 700);
    }
  }

  el.exportBtn.addEventListener("click", async () => {
    try {
      await api.createExport();
      await refreshJobs();
    } catch (e) {
      alert("导出启动失败：" + e.message);
    }
  });

  // --- boot ---------------------------------------------------------------
  loadPage(state.pageNo).catch((e) => alert("页面加载失败：" + e.message));
  refreshJobs().catch(() => {});
})();
