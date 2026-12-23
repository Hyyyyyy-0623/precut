(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => Array.from(document.querySelectorAll(selector));
  const state = {
    config: null,
    roots: [],
    cwd: "",
    currentInfo: null,
    projects: [],
    projectsById: new Map(),
    annotations: null,
    annotationsName: "",
    attachmentsLoading: false,
    busy: false,
    projectPollTimer: null,
  };

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function api(path, options = {}) {
    const init = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch (err) {
      throw new Error("无法连接 PreCut 项目入口。请确认终端里的 precut app 仍在运行。");
    }
    let data = null;
    try { data = await response.json(); } catch (err) { /* non-JSON */ }
    if (!response.ok || (data && data.ok === false)) {
      throw new Error((data && data.error) || `请求失败（HTTP ${response.status}）`);
    }
    return data;
  }

  let toastTimer = null;
  function toast(message, isError = false) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.toggle("is-error", isError);
    el.classList.add("is-show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("is-show"), isError ? 5000 : 3600);
  }

  function setBusy(show, title = "", note = "") {
    state.busy = show;
    const overlay = $("#busy");
    overlay.hidden = !show;
    if (show && title) $("#busyTitle").textContent = title;
    if (show && note) $("#busyNote").textContent = note;
    $("#createBtn").disabled = show;
    $$(".project-open").forEach((btn) => { btn.disabled = show; });
  }

  function showFormError(message) {
    const el = $("#formError");
    el.textContent = message;
    el.hidden = false;
  }
  function clearFormError() {
    $("#formError").hidden = true;
    $("#formError").textContent = "";
  }

  function fillSelect(selector, options, selectedValue) {
    const select = $(selector);
    select.innerHTML = options.map((opt) => `<option value="${esc(opt.value)}">${esc(opt.label)}</option>`).join("");
    if (selectedValue !== undefined) select.value = String(selectedValue);
  }

  function setupConfig(config) {
    state.config = config;
    fillSelect("#aspect", (config.aspects || []).map((item) => ({ value: item.key, label: item.label })), config.defaults?.aspect || "16:9");
    fillSelect("#fps", (config.fps_options || [30]).map((value) => ({ value, label: `${value} fps` })), config.defaults?.fps || 30);
    fillSelect("#bitrate", (config.bitrate_options || [8000]).map((value) => ({ value, label: `${value} kb/s` })), config.defaults?.bitrate || 8000);
    $("#hubProjectsDir").textContent = `项目保存在 ${config.projects_dir}`;
  }

  function updateScriptCount() {
    const count = Array.from($("#scriptText").value).length;
    $("#scriptCount").textContent = `${count.toLocaleString("zh-CN")} 字`;
  }

  function setScriptTab(tab) {
    $$(".script-tab").forEach((button) => {
      const active = button.dataset.scriptTab === tab;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
    });
    $("#scriptFileRow").hidden = tab !== "file";
  }

  function setSourceFeedback(text, kind = "") {
    const el = $("#sourceHint");
    el.textContent = text;
    el.classList.remove("is-ok", "is-error");
    if (kind) el.classList.add(`is-${kind}`);
  }

  async function validateSourcePath(path, { quiet = false } = {}) {
    const value = String(path || "").trim();
    if (!value) {
      setSourceFeedback("还没有选择文件夹。支持 mp4 / mov / mkv / m4v / webm / avi 等视频。");
      $("#sourceCountHint").textContent = "";
      return null;
    }
    try {
      const data = await api(`/api/dirs?path=${encodeURIComponent(value)}`);
      if (!data.path) throw new Error("这不是有效文件夹。");
      setSourceFeedback(
        `已选择 ${data.path}${$("#recursive").checked ? "（含子文件夹）" : "（仅当前文件夹）"} · 当前层有 ${data.direct_video_count} 个视频`,
        "ok",
      );
      $("#sourceCountHint").textContent = data.direct_video_count ? `当前文件夹直接包含 ${data.direct_video_count} 个视频` : "当前层没有视频，启用“包含子文件夹”可继续向下检索";
      if (!quiet) setSourceFeedback(
        `已选择 ${data.path}${$("#recursive").checked ? "（含子文件夹）" : "（仅当前文件夹）"} · 当前层有 ${data.direct_video_count} 个视频`,
        "ok",
      );
      return data;
    } catch (err) {
      setSourceFeedback(err.message, "error");
      $("#sourceCountHint").textContent = "";
      return null;
    }
  }

  // ── Folder picker ─────────────────────────────────────────────────
  function renderRoots(roots) {
    const rootValues = Array.isArray(roots) ? roots : state.roots;
    if (Array.isArray(roots)) state.roots = roots;
    $("#folderRoots").innerHTML = rootValues.map((root) => `<button type="button" class="root-chip" data-root-path="${esc(root.path)}" title="${esc(root.path)}">${esc(root.label)}</button>`).join("");
  }

  function showFolderError(message) {
    const el = $("#folderError");
    el.textContent = message;
    el.hidden = !message;
  }

  async function loadDir(path, { keepError = false } = {}) {
    if (!keepError) showFolderError("");
    $("#folderSummary").textContent = "正在读取文件夹…";
    $("#folderVideoCount").textContent = "";
    $("#folderList").innerHTML = '<div class="dir-empty">正在读取…</div>';
    try {
      const data = await api(`/api/dirs?path=${encodeURIComponent(path || "")}`);
      state.cwd = data.path || "";
      state.currentInfo = data;
      $("#folderPath").value = data.path || "";
      renderRoots(data.roots || []);
      $("#folderUp").disabled = !data.parent;
      $("#folderUp").dataset.parent = data.parent || "";
      if (!data.path) {
        $("#folderSummary").textContent = "从下面的快捷位置开始，或在上方粘贴文件夹路径";
        $("#folderVideoCount").textContent = "";
        $("#folderChoose").disabled = true;
      } else {
        $("#folderSummary").textContent = data.path;
        $("#folderVideoCount").textContent = `${data.direct_video_count || 0} 个视频（当前层）`;
        $("#folderChoose").disabled = false;
      }
      const dirs = data.directories || [];
      if (dirs.length) {
        $("#folderList").innerHTML = dirs.map((dir) => `<button type="button" class="dir-item" data-dir-path="${esc(dir.path)}" title="${esc(dir.path)}">
  <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 7.5a2 2 0 0 1 2-2h4l2 2.2h7a2 2 0 0 1 2 2v8.8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z"/></svg>
  <span>${esc(dir.name)}</span>
</button>`).join("");
      } else {
        $("#folderList").innerHTML = '<div class="dir-empty">这个文件夹里没有可进入的子文件夹。可以点右下角“选用此文件夹”。</div>';
      }
    } catch (err) {
      state.cwd = "";
      state.currentInfo = null;
      $("#folderChoose").disabled = true;
      $("#folderUp").disabled = true;
      $("#folderSummary").textContent = "无法读取";
      $("#folderVideoCount").textContent = "";
      $("#folderList").innerHTML = '<div class="dir-empty">选择其他位置，或在快捷位置重新开始。</div>';
      showFolderError(err.message);
    }
  }

  async function openFolderPicker() {
    const dialog = $("#folderDialog");
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    const typed = $("#sourcePath").value.trim();
    if (typed) {
      await loadDir(typed);
      if (!state.cwd) {
        showFolderError("这个路径暂时无法读取。从下面的快捷位置或文件夹列表继续选择。");
        await loadDir("");
        showFolderError("这个路径暂时无法读取。从下面的快捷位置或文件夹列表继续选择。");
      }
    } else {
      await loadDir("");
    }
    setTimeout(() => $("#folderPath").focus(), 60);
  }

  function closeFolderPicker() {
    const dialog = $("#folderDialog");
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  }

  async function chooseFolder() {
    if (!state.cwd) { showFolderError("请先进入一个素材文件夹。"); return; }
    const chosen = state.cwd;
    $("#sourcePath").value = chosen;
    closeFolderPicker();
    clearFormError();
    await validateSourcePath(chosen);
    if (!$("#projectName").value.trim()) {
      const base = chosen.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || "";
      $("#projectName").placeholder = base ? `默认使用文件夹名：${base}` : "默认使用素材文件夹名";
    }
  }

  // ── Recent projects ───────────────────────────────────────────────
  function renderProjects() {
    const list = $("#projectList");
    $("#projectCount").textContent = state.projects.length ? `${state.projects.length} 个` : "";
    if (!state.projects.length) {
      list.innerHTML = '<div class="project-empty">还没有预剪项目。<br>在左边选择素材文件夹、放上脚本，开始第一个图片分镜本。</div>';
      return;
    }
    list.innerHTML = state.projects.map((project) => {
      const building = project.build_state === "building";
      const canOpen = project.can_open !== false;
      const progress = project.build_progress || {};
      const stageClass = building ? " is-building" : (project.current_stage === 2 ? " is-stage2" : (project.current_stage === 3 ? " is-stage3" : ""));
      const thumb = project.thumbnail_url
        ? `<img src="${esc(project.thumbnail_url)}" alt="" loading="lazy" onerror="this.style.display='none'">`
        : '<div class="no-thumb">NO IMAGE</div>';
      let meta = `${project.shot_count || 0} 镜 · ${project.action_count || 0} 动作 · ${project.clip_count || 0} 素材 · ${Number(project.duration || 0).toFixed(1)}s`;
      let progressHtml = "";
      let openButton = `<button type="button" class="project-open" data-open-id="${esc(project.id)}">打开项目 →</button>`;
      if (building) {
        const done = `${progress.clips_done || 0}/${progress.clips_total || project.clip_count || 0}`;
        const actionPart = progress.actions_done ? ` · ${progress.actions_done} 动作` : "";
        meta = `${project.clip_count || 0} 素材${actionPart} · ${progress.label || "正在准备"} ${done}`;
        progressHtml = `<div class="project-progress" role="progressbar" aria-valuenow="${Number(progress.percent) || 0}" aria-valuemin="0" aria-valuemax="100"><span style="width:${Math.max(0, Math.min(100, Number(progress.percent) || 0))}%"></span></div>`;
        openButton = `<button type="button" class="project-open" disabled title="${esc(project.open_hint || "")}">正在准备…</button>`;
      } else if (!canOpen) {
        meta = `${project.clip_count || 0} 素材 · 还没有图片分镜`;
        openButton = `<button type="button" class="project-open" disabled title="${esc(project.open_hint || "")}">尚未就绪</button>`;
      }
      return `<article class="project-item" data-project-id="${esc(project.id)}">
  <div class="project-thumb">${thumb}</div>
  <div class="project-info">
    <div class="project-name" title="${esc(project.name || "")}">${esc(project.name || "未命名项目")}</div>
    <span class="project-stage${stageClass}">${esc(project.stage_label || "")}</span>
    <div class="project-meta">${esc(meta)}</div>
    ${progressHtml}
    ${openButton}
  </div>
</article>`;
    }).join("");
  }

  function scheduleProjectRefresh() {
    clearTimeout(state.projectPollTimer);
    state.projectPollTimer = null;
    if (!state.projects.some((project) => project.build_state === "building")) return;
    state.projectPollTimer = setTimeout(() => { loadProjects(); }, 2000);
  }

  async function loadProjects() {
    try {
      const data = await api("/api/projects");
      state.projects = data.projects || [];
      state.projectsById = new Map(state.projects.map((project) => [project.id, project]));
      renderProjects();
      scheduleProjectRefresh();
    } catch (err) {
      $("#projectList").innerHTML = `<div class="project-empty">读取最近项目失败：${esc(err.message)}</div>`;
    }
  }

  async function openProject(projectId) {
    if (!projectId) return;
    const project = state.projectsById.get(projectId);
    if (project && project.can_open === false) {
      toast(project.open_hint || "项目还在准备中，完成后会自动显示「打开项目」。");
      return;
    }
    setBusy(true, `正在打开 ${project?.name || "项目"}…`, "启动该项目的阶段检阅台。文件和素材仍留在本机。");
    try {
      const data = await api(`/api/projects/${encodeURIComponent(projectId)}/open`, { method: "POST", body: {} });
      window.location.href = data.url;
    } catch (err) {
      setBusy(false);
      toast(`打开项目失败：${err.message}`, true);
    }
  }

  // ── Form actions ───────────────────────────────────────────────────
  async function handleScriptFile(file) {
    if (!file) { $("#scriptFileName").textContent = "还没有选择文件"; return; }
    if (file.size > 1024 * 1024) { toast("脚本文件超过 1 MB，请精简后再导入。", true); return; }
    try {
      const text = await file.text();
      $("#scriptText").value = text;
      updateScriptCount();
      $("#scriptFileName").textContent = `已导入：${file.name}`;
      clearFormError();
      toast(`已读取 ${file.name}，内容可以继续编辑。`);
    } catch (err) {
      toast("读取脚本文件失败，请确认它是 UTF-8 的 .txt 或 .md。", true);
    }
  }

  async function handleAnnotationsFile(file) {
    if (!file) {
      state.annotations = null;
      state.annotationsName = "";
      $("#annotationsStatus").textContent = "未选择。未标注的素材按文件名快速检索；准确度有限时，匹配分与 warnings 会如实提示。";
      return;
    }
    if (file.size > 8 * 1024 * 1024) { toast("标注文件超过 8 MB，请精简后再导入。", true); return; }
    try {
      const parsed = JSON.parse(await file.text());
      if (!parsed || typeof parsed !== "object") throw new Error("不是一个 JSON 对象/数组");
      const count = Array.isArray(parsed) ? parsed.length : (Array.isArray(parsed.clips) ? parsed.clips.length : null);
      state.annotations = parsed;
      state.annotationsName = file.name;
      $("#annotationsStatus").textContent = `已读取 ${file.name}${count === null ? "" : `，共 ${count} 条素材标注`}。这些标注会用于本次阶段 1 的画面检索。`;
      toast("素材标注已载入，将用于提高本次画面检索的准确度。");
    } catch (err) {
      state.annotations = null;
      state.annotationsName = "";
      $("#annotationsStatus").textContent = `无法读取 ${file.name}：${err.message}。请提供与 annotate 相同结构的 JSON。`;
      toast("素材标注 JSON 读取失败。", true);
    }
  }

  async function submitSetup(event) {
    event.preventDefault();
    clearFormError();
    if (state.busy) return;
    const source = $("#sourcePath").value.trim();
    const script = $("#scriptText").value.trim();
    if (!source) {
      showFormError("请先选择素材文件夹：点击「浏览文件夹…」，或把完整文件夹路径粘贴到输入框。");
      $("#sourcePath").focus();
      return;
    }
    if (!script) {
      showFormError("请粘贴文字脚本，或切换到「导入 .txt / .md」导入脚本文件。");
      $("#scriptText").focus();
      return;
    }
    const body = {
      source,
      script,
      recursive: $("#recursive").checked,
      name: $("#projectName").value.trim(),
      settings: {
        aspect: $("#aspect").value,
        fps: Number($("#fps").value),
        bitrate: Number($("#bitrate").value),
      },
    };
    if (state.annotations) body.annotations = state.annotations;
    setBusy(true, "正在检索素材，生成图片分镜…", "扫描素材文件夹、抽取画面并匹配文字脚本。阶段 1 不会渲染视频或生成成片。");
    try {
      const data = await api("/api/projects", { method: "POST", body });
      setBusy(true, "图片分镜预剪本已生成", `已拆解 ${data.project?.action_count || 0} 个动作，匹配 ${data.project?.shot_count || 0} 个镜头，正在打开阶段 1 检阅台…`);
      await sleep(750);
      window.location.href = data.url;
    } catch (err) {
      setBusy(false);
      showFormError(err.message);
      toast(`创建项目失败：${err.message}`, true);
    }
  }

  function bindEvents() {
    $("#browseBtn").addEventListener("click", openFolderPicker);
    $("#closeFolder").addEventListener("click", closeFolderPicker);
    $("#folderCancel").addEventListener("click", closeFolderPicker);
    $("#folderChoose").addEventListener("click", chooseFolder);
    $("#folderDialog").addEventListener("click", (event) => { if (event.target === $("#folderDialog")) closeFolderPicker(); });
    $("#folderGo").addEventListener("click", () => loadDir($("#folderPath").value.trim()));
    $("#folderPath").addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); loadDir($("#folderPath").value.trim()); } });
    $("#folderUp").addEventListener("click", () => { const parent = $("#folderUp").dataset.parent; if (parent) loadDir(parent); });
    $("#folderRoots").addEventListener("click", (event) => {
      const rootButton = event.target.closest("[data-root-path]");
      if (rootButton) loadDir(rootButton.dataset.rootPath);
    });
    $("#folderList").addEventListener("click", (event) => {
      const dirButton = event.target.closest("[data-dir-path]");
      if (dirButton) loadDir(dirButton.dataset.dirPath);
    });
    $("#sourcePath").addEventListener("blur", () => { if ($("#sourcePath").value.trim()) validateSourcePath($("#sourcePath").value.trim()); });
    $("#sourcePath").addEventListener("input", () => {
      setSourceFeedback("输入路径后离开输入框，PreCut 会检查它是否是有效文件夹。");
      $("#sourceCountHint").textContent = "";
    });
    $("#recursive").addEventListener("change", () => { if ($("#sourcePath").value.trim()) validateSourcePath($("#sourcePath").value.trim(), { quiet: true }); });
    $$(".script-tab").forEach((button) => button.addEventListener("click", () => setScriptTab(button.dataset.scriptTab)));
    $("#scriptFile").addEventListener("change", (event) => handleScriptFile(event.target.files && event.target.files[0]));
    $("#scriptText").addEventListener("input", () => { updateScriptCount(); clearFormError(); });
    $("#clearScript").addEventListener("click", () => { $("#scriptText").value = ""; $("#scriptFileName").textContent = "还没有选择文件"; updateScriptCount(); $("#scriptText").focus(); });
    $("#annotationsFile").addEventListener("change", (event) => handleAnnotationsFile(event.target.files && event.target.files[0]));
    $("#projectList").addEventListener("click", (event) => {
      const button = event.target.closest("[data-open-id]");
      if (button) openProject(button.dataset.openId);
    });
    $("#setupForm").addEventListener("submit", submitSetup);
  }

  async function init() {
    bindEvents();
    updateScriptCount();
    try {
      const config = await api("/api/config");
      setupConfig(config);
    } catch (err) {
      showFormError(err.message);
    }
    await loadProjects();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
