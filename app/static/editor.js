/* Redaction editor: draw/delete markers on a page and preview the effective
 * coverage the server computes (manual marker + whole overlapping word boxes,
 * expanded transitively). Coordinates sent to the API are always image
 * pixels; the overlay scales with the rendered image size.
 *
 * Version consistency
 * -------------------
 * A page is identified by its stable `page_id`, not by its current position
 * `page_no`. Opening a page fetches its state (words + markers + the volume
 * revision) and then loads the image via the page_id URL, which is immutable.
 * The image, word boxes and markers on screen therefore always belong to the
 * same version of the same physical page, even if a supplement/reorder swap
 * commits in between. Marker mutations carry the page_id and revision they
 * were made against; the server rejects stale references with 409 and the UI
 * asks the user to reopen the page rather than touching a different image.
 */
(function () {
  "use strict";

  const docId = window.DOC_ID;

  const el = {
    image: document.getElementById("page-image"),
    overlay: document.getElementById("overlay"),
    wrap: document.getElementById("canvas-wrap"),
    pageNo: document.getElementById("page-no"),
    pageTotal: document.getElementById("page-total"),
    pageKind: document.getElementById("page-kind"),
    prev: document.getElementById("prev-page"),
    next: document.getElementById("next-page"),
    previewSolid: document.getElementById("preview-solid"),
    showWords: document.getElementById("show-words"),
    rectList: document.getElementById("rect-list"),
    exportBtn: document.getElementById("export-btn"),
    jobList: document.getElementById("job-list"),
    staleBanner: document.getElementById("stale-banner"),
    reloadBtn: document.getElementById("reload-page"),
    supplementForm: document.getElementById("supplement-form"),
    supplementBtn: document.getElementById("supplement-btn"),
    supplementStatus: document.getElementById("supplement-status"),
  };

  const state = {
    pageNumbers: (window.INITIAL_PAGES || []).slice().sort((a, b) => a - b),
    volumeRevision: window.VOLUME_REVISION || 0,
    pageNo: null,          // requested position, may become stale
    page: null,            // server page state (words/markers/revision)
    pageId: null,          // stable id of the page currently rendered
    drawing: false,
    start: null,           // pixel coords where the drag started
    draft: null,           // in-progress rect in pixel coords
    pollTimer: null,
    stale: false,
  };

  const api = {
    async get(url, opts) {
      const res = await fetch(url, opts);
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        const error = new Error(body.error || `HTTP ${res.status}`);
        error.status = res.status;
        throw error;
      }
      return res.json();
    },
    page(n) { return this.get(`/api/documents/${docId}/pages/${n}`); },
    addRect(n, rect, pageId, revision) {
      return this.get(`/api/documents/${docId}/pages/${n}/rects`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.assign({}, rect, {
          page_id: pageId,
          volume_revision: revision,
        })),
      });
    },
    deleteRect(id, pageId, revision) {
      return this.get(`/api/documents/${docId}/rects/${id}`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ page_id: pageId, volume_revision: revision }),
      });
    },
    document() { return this.get(`/api/documents/${docId}`); },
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

  // --- stale handling -----------------------------------------------------
  function showStale(message) {
    state.stale = true;
    el.staleBanner.hidden = false;
    document.getElementById("stale-text").textContent =
      message || "本页已变化，请重新加载。";
  }

  function clearStale() {
    state.stale = false;
    el.staleBanner.hidden = true;
  }

  function isStaleError(e) { return e && e.status === 409; }

  // --- server actions -----------------------------------------------------
  /* Fetch page state, then load the image *by page_id*. Because the image
   * bytes are immutable per id, the rendered image, its word boxes and its
   * markers are guaranteed to describe the same version of the page. */
  async function loadPage(n) {
    state.pageNo = n;
    let page = await api.page(n);
    state.page = page;
    state.pageNo = page.page_no;
    state.pageId = page.page_id;
    state.volumeRevision = page.volume_revision;
    el.pageNo.textContent = page.page_no;
    updatePager();
    updateKind(page);
    clearStale();

    const src = `/api/documents/${docId}/page-images/${encodeURIComponent(page.page_id)}`;
    if (el.image.src !== new URL(src, window.location.origin).href) {
      el.image.src = src;
    }
    const loaded = await new Promise((resolve) => {
      if (el.image.complete) {
        resolve(el.image.naturalWidth > 0);
        return;
      }
      el.image.onload = () => resolve(true);
      el.image.onerror = () => resolve(false);
    });
    if (!loaded) {
      // The image vanished between the state read and the image read. Do not
      // paint this state's boxes over a missing/other image.
      state.page = null;
      state.pageId = null;
      updateKind(null);
      clearOverlay();
      showStale("页图已失效，请重新加载本页。");
      return;
    }
    render();
  }

  /* Load a position, and if it no longer exists (another tab swapped the
   * volume) refresh the numbering and open the nearest available page. */
  async function safeLoad(n) {
    try {
      await loadPage(n);
    } catch (e) {
      if (e.status === 404) {
        await refreshVolumeAndLoad(null);
        return;
      }
      throw e;
    }
  }

  async function refreshVolumeAndLoad(preferredNo) {
    const data = await api.document();
    applyVolume(data);
    let n = preferredNo;
    if (!n || state.pageNumbers.indexOf(n) < 0) n = state.pageNumbers[0];
    await loadPage(n);
  }

  async function reloadCurrent() {
    // Re-read the volume's numbering (a swap may have happened), keep the
    // physical page if we can, else restart at the first page.
    try {
      const data = await api.document();
      applyVolume(data);
      const pagesById = {};
      for (const key of Object.keys(data.pages)) {
        const p = data.pages[key];
        pagesById[p.page_id] = p.page_no;
      }
      const n = (state.pageId && pagesById[state.pageId]) ||
        state.pageNo || data.page_numbers[0];
      await loadPage(n);
    } catch (e) {
      alert("重新加载失败：" + e.message);
    }
  }

  async function drawRect(rect) {
    if (state.stale || !state.pageId) {
      showStale("本页未就绪或已变化，画框未提交；请重新加载本页。");
      return;
    }
    try {
      state.page = await api.addRect(
        state.pageNo, rect, state.pageId, state.volumeRevision
      );
      state.pageId = state.page.page_id;
      render();
    } catch (e) {
      if (isStaleError(e)) {
        showStale(e.message);
        return;
      }
      alert("画框失败：" + e.message);
    }
  }

  async function removeRect(id) {
    if (state.stale || !state.pageId) {
      showStale("本页未就绪或已变化，删框未提交；请重新加载本页。");
      return;
    }
    try {
      state.page = await api.deleteRect(
        id, state.pageId, state.volumeRevision
      );
      state.pageId = state.page.page_id;
      render();
    } catch (e) {
      if (isStaleError(e)) {
        showStale(e.message);
        return;
      }
      alert("删除失败：" + e.message);
    }
  }

  function updatePager() {
    const n = state.pageNo;
    const i = state.pageNumbers.indexOf(n);
    el.prev.disabled = i <= 0;
    el.next.disabled = i < 0 || i >= state.pageNumbers.length - 1;
    el.pageTotal.textContent = state.pageNumbers.length;
  }

  function updateKind(page) {
    if (!page) { el.pageKind.textContent = ""; return; }
    el.pageKind.textContent =
      page.kind === "supplement" ? "补页" : "旧页";
    el.pageKind.className = "kind-badge " + page.kind;
  }

  function applyVolume(data) {
    state.pageNumbers = data.page_numbers.slice().sort((a, b) => a - b);
    state.volumeRevision = data.volume_revision;
    updatePager();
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
    const i = state.pageNumbers.indexOf(state.pageNo);
    if (i > 0) safeLoad(state.pageNumbers[i - 1]);
  });
  el.next.addEventListener("click", () => {
    const i = state.pageNumbers.indexOf(state.pageNo);
    if (i >= 0 && i < state.pageNumbers.length - 1) safeLoad(state.pageNumbers[i + 1]);
  });
  el.reloadBtn.addEventListener("click", (ev) => {
    ev.preventDefault();
    reloadCurrent();
  });
  el.previewSolid.addEventListener("change", render);
  el.showWords.addEventListener("change", render);
  window.addEventListener("resize", render);

  // --- supplement / reorder ----------------------------------------------
  function setSupplementStatus(text, isError) {
    el.supplementStatus.textContent = text;
    el.supplementStatus.className = "hint" + (isError ? " form-error" : "");
  }

  el.supplementForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const form = new FormData(el.supplementForm);
    // The order CSV refers to the volume as the user currently sees it.
    form.set("volume_revision", String(state.volumeRevision));
    el.supplementBtn.disabled = true;
    setSupplementStatus("正在校验补页与顺序表…", false);
    try {
      const res = await fetch(`/api/documents/${docId}/volume`, {
        method: "POST",
        body: form,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setSupplementStatus(
          (res.status === 409 ? "换册未执行：" : "换册失败：") +
            (data.error || `HTTP ${res.status}`),
          true
        );
        return;
      }
      // Swap committed. Refresh the volume's numbering; the current physical
      // page keeps its markers, and we jump to its new position.
      setSupplementStatus(
        `已换册：共 ${data.page_numbers.length} 页（含补页 ${data.supplement_count} 张）。`,
        false
      );
      el.supplementForm.reset();
      const previousId = state.pageId;
      const docData = await api.document();
      applyVolume(docData);
      let target = docData.page_numbers[0];
      for (const key of Object.keys(docData.pages)) {
        if (docData.pages[key].page_id === previousId) {
          target = docData.pages[key].page_no;
        }
      }
      await loadPage(target);
    } catch (e) {
      setSupplementStatus("换册失败：" + e.message, true);
    } finally {
      el.supplementBtn.disabled = false;
    }
  });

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
  const bootNo = state.pageNumbers[0];
  safeLoad(bootNo).catch((e) => alert("页面加载失败：" + e.message));
  refreshJobs().catch(() => {});
})();
