(() => {
  "use strict";

  const WEAK_THRESHOLD = 12;
  const PALETTE = ["#e6b49f", "#c3d3c0", "#ecd18d", "#b6ccda", "#d7c1dc", "#c8d9c8", "#e9a894", "#c9c8df", "#d8c4a6", "#b9d4cd"];
  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => Array.from(document.querySelectorAll(selector));

  const state = {
    data: null,
    shots: [],
    selectedId: null,
    localDirty: false,
    localSummary: null,
    localWarnings: [],
    rematch: {},
    currentCandidates: [],
    candidateLimit: 12,
    libQuery: "",
    libTag: null,
    actionQuery: "",
    busy: false,
    pollingTimer: null,
    bannerAction: null,
    lastTime: 0,
    viewStage: null,
  };

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }
  function clone(value) { return JSON.parse(JSON.stringify(value)); }
  function num(value, fallback = 0) {
    const n = Number(value);
    return Number.isFinite(n) ? n : fallback;
  }
  function round6(value) { return Math.round(num(value) * 1e6) / 1e6; }
  function pad(n, width) { return String(n).padStart(width, "0"); }
  function fmtTime(seconds) {
    const s = Math.max(0, num(seconds));
    const m = Math.floor(s / 60);
    const rest = s - m * 60;
    return `${pad(m, 2)}:${rest.toFixed(1).padStart(4, "0")}`;
  }
  function fmtDuration(seconds) { return `${num(seconds).toFixed(1)}s`; }
  function fmtBytes(bytes) {
    let n = num(bytes);
    for (const unit of ["B", "KB", "MB", "GB"]) {
      if (n < 1024 || unit === "GB") return unit === "B" ? `${Math.round(n)} ${unit}` : `${n.toFixed(1)} ${unit}`;
      n /= 1024;
    }
    return `${n.toFixed(1)} GB`;
  }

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
      throw new Error("无法连接本机 PreCut 检阅台。请确认执行 precut serve 的终端仍在运行。");
    }
    let data = null;
    try { data = await response.json(); } catch (err) { /* non-JSON response */ }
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
    toastTimer = setTimeout(() => el.classList.remove("is-show"), isError ? 5200 : 3600);
  }

  function setBusy(show, title = "正在处理…", note = "请稍候，不要关闭本页") {
    state.busy = show;
    const overlay = $("#busy");
    overlay.hidden = !show;
    if (show) {
      $("#busyTitle").textContent = title;
      $("#busyNote").textContent = note;
    }
    renderChrome();
  }

  function libraryMap() {
    return new Map(((state.data && state.data.library && state.data.library.clips) || []).map((clip) => [clip.id, clip]));
  }
  function actionMap() {
    return new Map(((state.data && state.data.actions && state.data.actions.actions) || []).map((action) => [action.id, action]));
  }
  function selectedShot() { return state.shots.find((shot) => shot.id === state.selectedId) || null; }
  function selectedIndex() { return state.shots.findIndex((shot) => shot.id === state.selectedId); }
  function approvalStatus() { return (state.data && state.data.approval && state.data.approval.status) || "pending"; }
  function isApprovedCurrent() {
    const approval = state.data && state.data.approval;
    return !!(approval && approval.status === "approved" && approval.effective && !state.localDirty);
  }
  function isRenderingJob() {
    return !!(state.data && state.data.final_status && state.data.final_status.status === "rendering");
  }
  function isCurrentFinal() {
    return !!(state.data && state.data.final && state.data.final.ok && state.data.storyboard &&
      state.data.final.storyboard_revision === state.data.storyboard.revision && isApprovedCurrent());
  }
  function stage1State() { return (state.data && state.data.stage1) || { status: "pending", effective: false }; }
  function stage1Effective() { return !!(stage1State().effective && !state.localDirty); }
  function previewIsValid() {
    return !!(state.data && stage1Effective() && state.data.dirty === false &&
      state.data.outputs && state.data.outputs.preview_url && state.data.manifest);
  }
  function autoStage() {
    if (!state.data || !state.data.storyboard) return 0;
    if (isCurrentFinal() || isApprovedCurrent()) return 3;
    if (!stage1Effective()) return 1;
    return 2;
  }
  function shownStage() {
    const auto = autoStage();
    const v = state.viewStage;
    if (v && v >= 1 && v <= auto) return v;
    return auto;
  }

  // ── State transitions ────────────────────────────────────────────────
  function adoptState(data, { keepSelection = true } = {}) {
    state.data = data;
    state.shots = clone((data.storyboard && data.storyboard.shots) || []);
    state.localDirty = false;
    state.rematch = {};
    state.candidateLimit = 12;
    state.viewStage = null;
    recalcLocal();
    const exists = keepSelection && state.shots.some((shot) => shot.id === state.selectedId);
    if (!exists) state.selectedId = state.shots.length ? state.shots[0].id : null;
    document.title = `PreCut 预剪台 · ${(data.storyboard && data.storyboard.title) || data.project.name || "项目"}`;
  }

  function recalcLocal() {
    const clips = libraryMap();
    let cursor = 0;
    const usage = {};
    let weak = 0;
    let short = 0;
    let long = 0;
    state.shots.forEach((shot, index) => {
      shot.order = index + 1;
      const clip = clips.get(shot.source_id);
      const sourceIn = num(shot.source_in, 0);
      const sourceOut = num(shot.source_out, 0);
      const speed = Math.max(0.01, num(shot.speed, 1));
      const srcDuration = Math.max(0, sourceOut - sourceIn);
      const duration = round6(srcDuration / speed);
      shot.source_duration = round6(srcDuration);
      shot.duration = duration;
      shot.timeline_in = round6(cursor);
      shot.timeline_out = round6(cursor + duration);
      cursor = shot.timeline_out;
      shot.source_title = (clip && clip.title) || shot.source_title || shot.source_id;
      shot.source_filename = (clip && clip.filename) || "";
      shot.clip_duration = clip ? num(clip.duration) : num(shot.clip_duration, 0);
      shot.clip_has_audio = !!(clip && clip.has_audio);
      if (!shot.thumb_url && clip) shot.thumb_url = `/media/thumb/${shot.source_id}`;
      const score = num(shot.match && shot.match.score, 0);
      const flags = [];
      if (score < WEAK_THRESHOLD) { flags.push("weak_match"); weak += 1; }
      const target = num(shot.target_duration, 3);
      if (duration + 0.051 < target) { flags.push("short_clip"); shot.shortfall = round6(target - duration); short += 1; }
      else shot.shortfall = 0;
      const overage = Math.max(0, duration - target);
      if (overage > Math.max(0.2, target * 0.1)) { flags.push("long_clip"); shot.overage = round6(overage); long += 1; }
      else shot.overage = 0;
      shot.flags = flags;
      shot.status = flags.length ? "needs_review" : "ready";
      if (!usage[shot.source_id]) usage[shot.source_id] = [];
      usage[shot.source_id].push(shot.id);
    });
    const reused = Object.keys(usage).filter((id) => usage[id].length > 1);
    const warnings = [];
    if (weak) warnings.push(`${weak} 个镜头的素材匹配得分偏低，请核对文案与画面，必要时手动替换素材。`);
    if (short) warnings.push(`${short} 个镜头所选素材短于目标时长，可换更长素材或调整目标时长/倍速。`);
    if (long) warnings.push(`${long} 个镜头所选动作长于目标时长，可调高倍速、换更短动作或调整目标时长。`);
    if (reused.length) warnings.push(`有素材被多个镜头复用：${reused.map((id) => `${id}（${usage[id].join("、")}）`).join("、")}。若无复用意图，可手动替换。`);
    const baseSettings = (state.data && state.data.project && state.data.project.settings) || {};
    state.localSummary = {
      shot_count: state.shots.length,
      total_duration: round6(cursor),
      target_duration_sum: round6(state.shots.reduce((sum, shot) => sum + num(shot.target_duration, 0), 0)),
      weak_count: weak,
      short_count: short,
      long_count: long,
      unique_clip_count: Object.keys(usage).length,
      reused_clip_count: reused.length,
      reused_clips: reused,
      clip_usage: usage,
      script_char_count: state.shots.reduce((sum, shot) => sum + String(shot.text || "").length, 0),
      output: {
        width: baseSettings.width,
        height: baseSettings.height,
        fps: baseSettings.fps,
        aspect_ratio: baseSettings.aspect_ratio,
        video_bitrate_kbps: baseSettings.video_bitrate_kbps,
      },
    };
    state.localWarnings = warnings;
  }

  function localStoryboard() {
    if (!state.data || !state.data.storyboard) return null;
    return { ...clone(state.data.storyboard), shots: clone(state.shots) };
  }

  function beginEdit() {
    if (isRenderingJob()) {
      toast("最终成片正在自动剪辑，请等待完成后再修改分镜。", true);
      return false;
    }
    if (state.busy) return false;
    return true;
  }

  function afterEdit({ rerenderInspector = false, recalc = true } = {}) {
    state.localDirty = true;
    if (recalc) recalcLocal();
    renderChrome();
    renderPreview();
    renderTimeline();
    renderShotList();
    renderStage1Board();
    renderFinal();
    if (rerenderInspector) renderInspector();
    else if (selectedShot()) updateInspectorDerived();
  }

  function nextShotId() {
    const used = new Set(state.shots.map((shot) => shot.id));
    let max = 0;
    state.shots.forEach((shot) => {
      const match = /^S(\d+)$/.exec(shot.id);
      if (match) max = Math.max(max, Number(match[1]));
    });
    let n = max + 1;
    while (used.has(`S${pad(n, 3)}`)) n += 1;
    return `S${pad(n, 3)}`;
  }

  function newShotFromClip(clip, overrides = {}) {
    const settings = state.data.project.settings;
    const actions = (state.data.actions && state.data.actions.actions) || [];
    const action = overrides.action_id
      ? actions.find((item) => item.id === overrides.action_id)
      : actions.find((item) => item.source_id === clip.id);
    const target = overrides.target_duration ?? (action ? round6(action.duration) : 3.0);
    const duration = num(clip.duration, 1);
    const sourceIn = action ? num(action.cut_in, 0) : 0;
    const sourceOut = action ? Math.min(duration, num(action.cut_out, Math.min(target, duration))) : Math.min(target, Math.max(0.05, duration));
    const reason = action ? `手动选用动作 ${action.id} · ${num(action.cut_in).toFixed(2)}–${num(action.cut_out).toFixed(2)}s` : "手动从素材库添加";
    return {
      id: nextShotId(),
      order: 0,
      heading: overrides.heading ?? clip.title ?? "新镜头",
      text: overrides.text ?? "新镜头 · 请填写这个画面要讲的内容",
      narration: overrides.narration ?? overrides.text ?? "新镜头 · 请填写这个画面要讲的内容",
      keywords: overrides.keywords ?? (clip.tags || []).slice(0, 4),
      target_duration: target,
      source_id: clip.id,
      action_id: action ? action.id : null,
      action_still: action ? action.still : null,
      action_still_url: action ? (action.still_url || `/actions/still/${action.id}`) : null,
      source_in: sourceIn,
      source_out: Math.max(sourceIn + 0.05, sourceOut),
      speed: 1.0,
      audio: !!settings.keep_audio,
      framing: { mode: "crop", focus_x: 0.5, focus_y: 0.5 },
      match: { score: 0, reasons: [reason], origin: "manual", action_id: action ? action.id : null, alternatives: [] },
      thumb_url: action ? (action.still_url || `/actions/still/${action.id}`) : `/media/thumb/${clip.id}`,
    };
  }

  function addShotFromClip(clipId) {
    if (!beginEdit()) return;
    const clip = libraryMap().get(clipId);
    if (!clip) { toast("找不到这条素材。", true); return; }
    const shot = newShotFromClip(clip);
    const idx = selectedIndex();
    const insertAt = idx >= 0 ? idx + 1 : state.shots.length;
    state.shots.splice(insertAt, 0, shot);
    state.selectedId = shot.id;
    delete state.rematch[shot.id];
    afterEdit({ rerenderInspector: true });
    toast(`已用 ${shot.action_id ? `动作 ${shot.action_id}（${clip.id}）` : clip.id} 新增镜头 ${shot.id}，记得保存修改。`);
  }

  function addBlankShot() {
    if (!beginEdit()) return;
    const clips = (state.data.library && state.data.library.clips) || [];
    if (!clips.length) { toast("素材库为空，请先扫描或添加素材。", true); return; }
    const used = new Set(state.shots.map((shot) => shot.source_id));
    const clip = clips.find((item) => !used.has(item.id)) || clips[0];
    const shot = newShotFromClip(clip, { heading: "新镜头", text: "新镜头 · 请填写这个画面要讲的内容", keywords: [] });
    const idx = selectedIndex();
    state.shots.splice(idx >= 0 ? idx + 1 : state.shots.length, 0, shot);
    state.selectedId = shot.id;
    afterEdit({ rerenderInspector: true });
    toast(`已添加镜头 ${shot.id}；请在右侧修改文案和素材。`);
  }

  function duplicateSelected() {
    if (!beginEdit()) return;
    const shot = selectedShot();
    if (!shot) return;
    const copy = clone(shot);
    copy.id = nextShotId();
    copy.heading = `${shot.heading} · 副本`;
    copy.match = { ...(copy.match || {}), score: 0, reasons: ["复制自 " + shot.id + "，请重新匹配或手动确认"], origin: "manual", alternatives: [] };
    const idx = selectedIndex();
    state.shots.splice(idx + 1, 0, copy);
    state.selectedId = copy.id;
    afterEdit({ rerenderInspector: true });
    toast(`已复制为 ${copy.id}。`);
  }

  function deleteSelected() {
    if (!beginEdit()) return;
    const shot = selectedShot();
    if (!shot) return;
    if (state.shots.length <= 1) { toast("分镜至少需要保留 1 个镜头。", true); return; }
    if (!window.confirm(`确定删除镜头 ${shot.id}「${shot.heading || "未命名"}」吗？`)) return;
    const idx = selectedIndex();
    state.shots.splice(idx, 1);
    state.selectedId = (state.shots[idx] || state.shots[idx - 1] || state.shots[0]).id;
    afterEdit({ rerenderInspector: true });
    toast(`已删除 ${shot.id}。`);
  }

  function moveSelected(delta) {
    const idx = selectedIndex();
    if (idx < 0) return;
    moveShot(state.shots[idx].id, delta);
  }

  function moveShot(id, delta) {
    if (!beginEdit()) return;
    const idx = state.shots.findIndex((shot) => shot.id === id);
    const target = idx + delta;
    if (idx < 0 || target < 0 || target >= state.shots.length) return;
    const [shot] = state.shots.splice(idx, 1);
    state.shots.splice(target, 0, shot);
    state.selectedId = id;
    afterEdit({ rerenderInspector: true });
  }

  function selectShot(id, { seek = false, scroll = false } = {}) {
    const shot = state.shots.find((item) => item.id === id);
    if (!shot) return;
    state.selectedId = id;
    renderTimeline();
    renderShotList();
    renderStage1Board();
    renderInspector();
    if (seek && shownStage() === 2) seekToShot(shot);
    if (scroll) syncPlayhead(shot.timeline_in + Math.min(0.03, shot.duration / 4));
    if (window.matchMedia("(max-width: 1100px)").matches && scroll) {
      const inspector = $("#inspector");
      if (inspector) inspector.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  // ── Render: chrome / hero / banner ──────────────────────────────────
  function renderChrome() {
    if (!state.data) return;
    const project = state.data.project || {};
    const settings = project.settings || {};
    const storyboard = state.data.storyboard;
    const stage = shownStage();
    const auto = autoStage();
    const s1 = stage1State();
    const validPreview = previewIsValid();
    const rendering = isRenderingJob();
    $("#projectName").textContent = project.name || "未命名项目";
    $("#pageTitle").textContent = (storyboard && storyboard.title) || (state.data.script && state.data.script.title) || "把文字，变成可确认的镜头。";
    const ledeByStage = {
      0: "请先创建一个项目，生成图片分镜预剪本。",
      1: "阶段 1 · 先把素材逐动作拆解（留存起始 / 峰值 / 结束静帧与剪辑点），再用动作匹配图片分镜本；逐镜核对，此阶段不渲染视频。",
      2: "阶段 2 · 图片分镜已确认。生成动态预演，核对节奏、镜头衔接与文案；只有最终确认后，才会自动剪辑成片。",
      3: "阶段 3 · 已通过最终确认，PreCut 正在或已经按时间线自动剪辑，并完成 FFprobe 实测验收。",
    };
    $("#pageLede").textContent = ledeByStage[stage] || ledeByStage[1];
    const summary = state.localSummary || { shot_count: 0, total_duration: 0 };
    $("#metricShots").textContent = String(summary.shot_count || 0).padStart(2, "0");
    const issueBits = [];
    if (summary.weak_count) issueBits.push(`${summary.weak_count} 个低把握`);
    if (summary.short_count) issueBits.push(`${summary.short_count} 个时长不足`);
    if (summary.long_count) issueBits.push(`${summary.long_count} 个动作长于标的`);
    $("#metricShotsSub").textContent = issueBits.length ? issueBits.join(" · ") : (summary.shot_count ? "全部镜头匹配完整" : "尚无镜头");
    $("#metricDuration").textContent = fmtDuration(summary.total_duration || 0);
    $("#metricDurationSub").textContent = `目标合计 ${fmtDuration(summary.target_duration_sum || 0)} · ${settings.fps || 30}fps`;
    $("#metricClips").textContent = String(summary.unique_clip_count || 0).padStart(2, "0");
    $("#metricClipsSub").textContent = summary.reused_clip_count ? `有 ${summary.reused_clip_count} 条素材被复用` : `素材库共 ${(state.data.library && state.data.library.clips.length) || 0} 条`;
    $("#metricSpec").textContent = `${settings.width || "—"}×${settings.height || "—"}`;
    $("#metricSpecSub").textContent = `${settings.aspect_ratio || ""} · ${settings.fps || ""}fps · ${settings.video_bitrate_kbps || ""} kb/s`;
    $("#ratioTag").textContent = settings.aspect_ratio || "";
    $("#totalTime").textContent = fmtTime(summary.total_duration || 0);
    $("#shotCountLabel").textContent = `${summary.shot_count || 0} SHOTS`;

    const warnings = state.localWarnings || [];
    const warningBox = $("#heroWarnings");
    if (warnings.length) {
      warningBox.hidden = false;
      warningBox.innerHTML = warnings.slice(0, 3).map((text) => `<div>↳ ${esc(text)}</div>`).join("");
    } else warningBox.hidden = true;

    const status = computeStatus();
    const pill = $("#statusPill");
    pill.textContent = status.label;
    pill.className = `status-pill ${status.cls}`;

    // Stage rail: stage 1 = images, stage 2 = animatic, stage 3 = final.
    const stageSubs = {
      1: s1.status === "approved" ? "图片分镜已确认" : (s1.status === "stale" ? "有修改 · 需重新确认" : "仅图片 · 不渲染视频"),
      2: auto < 2 ? "先确认阶段 1 图片分镜" : (validPreview ? "预演已生成 · 待最终确认" : "待生成动态预演"),
      3: auto < 3 ? "最终确认后才解锁" : (isCurrentFinal() ? "成片已生成并通过验收" : (rendering ? "正在自动剪辑…" : "已最终确认")),
    };
    $$("#stageRail .stage-step").forEach((button) => {
      const i = Number(button.dataset.stage);
      const done = i === 1 ? stage1Effective() : (i === 2 ? validPreview : isCurrentFinal());
      button.classList.toggle("is-current", i === stage);
      button.classList.toggle("is-done", done && i !== stage);
      button.classList.toggle("is-locked", i > auto);
      button.setAttribute("aria-current", i === stage ? "step" : "false");
      const sub = button.querySelector("small");
      if (sub) sub.textContent = stageSubs[i];
    });

    $("#saveBtn").disabled = !state.localDirty || state.busy || rendering;
    $("#saveBtn").innerHTML = state.localDirty ? `保存修改 <kbd>Ctrl S</kbd>` : `已保存 <kbd>Ctrl S</kbd>`;
    const previewButton = $("#previewBtn");
    previewButton.hidden = stage !== 2 || isApprovedCurrent();
    previewButton.disabled = state.busy || rendering || !storyboard || stage !== 2;
    previewButton.textContent = validPreview ? "重新生成动态预演" : "生成动态预演";
    $("#previewInlineBtn").disabled = state.busy || rendering;
    const confirmBtn = $("#confirmBtn");
    confirmBtn.hidden = stage === 0 || (stage === 2 && !validPreview);
    confirmBtn.disabled = state.busy || !storyboard || rendering || state.localDirty;
    if (stage === 1) confirmBtn.textContent = auto >= 2 ? "进入阶段 2 →" : "确认图片分镜 →";
    else if (isCurrentFinal()) confirmBtn.textContent = "查看成片";
    else if (stage === 2) confirmBtn.textContent = "最终确认";
    else if (isApprovedCurrent()) confirmBtn.textContent = rendering ? "正在自动剪辑…" : ((state.data.final_status || {}).status === "failed" ? "重试自动剪辑" : "开始自动剪辑");
    else confirmBtn.textContent = "最终确认";
    const stage1Button = $("#stage1InlineConfirmBtn");
    if (stage1Button) {
      stage1Button.disabled = state.busy || rendering || state.localDirty;
      stage1Button.textContent = auto >= 2 ? "进入阶段 2 动态预演 →" : "确认图片分镜，进入动态预演 →";
    }
    $("#docLink").href = `/storyboard.html?r=${(storyboard && storyboard.revision) || 0}`;
    $("#docLink").textContent = stage === 1 ? "图片分镜本 ↗" : "分镜本 ↗";
    $("#footerPath").textContent = `仅本机 127.0.0.1 · 素材不上传 · 项目 r${(storyboard && storyboard.revision) || "—"}`;
    document.body.classList.toggle("is-rendering", rendering);
    renderBanner();
  }

  function computeStatus() {
    if (!state.data.storyboard) return { label: "尚无分镜", cls: "is-warn" };
    if (state.localDirty) return { label: "有未保存修改", cls: "is-warn" };
    if (isRenderingJob()) return { label: "正在自动剪辑…", cls: "is-busy" };
    const approval = state.data.approval || {};
    const final = state.data.final;
    const finalStatus = state.data.final_status || {};
    const auto = autoStage();
    if (auto === 3) {
      if (finalStatus.status === "failed") return { label: "已确认 · 自动剪辑失败", cls: "is-danger" };
      if (isCurrentFinal()) return { label: "成片已通过验收", cls: "is-ok" };
      if (final && final.ok) return { label: "已确认 · 有上一版成片", cls: "is-ok" };
      return { label: "已最终确认 · 等待自动剪辑", cls: "is-ok" };
    }
    if (approval.status === "rejected") return { label: "已退回修改", cls: "is-danger" };
    if (auto === 2) {
      const hasPreview = !!(state.data.outputs && state.data.outputs.preview_url);
      if (!hasPreview) return { label: "阶段 2 · 待生成动态预演", cls: "is-warn" };
      if (state.data.dirty) return { label: "阶段 2 · 动态预演已过期", cls: "is-warn" };
      if (previewIsValid()) return { label: "阶段 2 · 动态预演待最终确认", cls: "is-warn" };
      return { label: "阶段 2 · 待生成动态预演", cls: "is-warn" };
    }
    if (stage1State().status === "stale") return { label: "阶段 1 · 图片分镜需重新确认", cls: "is-warn" };
    return { label: "阶段 1 · 图片分镜待确认", cls: "is-warn" };
  }

  function setBanner(visible, kind, icon, title, text, actionLabel, action) {
    const banner = $("#banner");
    banner.hidden = !visible;
    if (!visible) { state.bannerAction = null; return; }
    banner.className = `banner ${kind || ""}`.trim();
    $("#bannerIcon").textContent = icon || "!";
    $("#bannerTitle").textContent = title || "";
    $("#bannerText").textContent = text || "";
    const button = $("#bannerAction");
    button.hidden = !actionLabel;
    button.textContent = actionLabel || "";
    state.bannerAction = action || null;
  }

  function goViewStage(target) {
    if (!state.data || !state.data.storyboard) return;
    const auto = autoStage();
    if (target > auto) {
      toast(
        target === 2
          ? "请先在阶段 1 确认当前图片分镜，阶段 2 动态预演才会解锁。"
          : "请先完成阶段 2 动态预演并最终确认，阶段 3 自动成片才会解锁。",
        true,
      );
      return;
    }
    state.viewStage = target >= auto ? null : target;
    renderAll();
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function renderBanner() {
    const data = state.data;
    if (!data || !data.storyboard) {
      setBanner(true, "is-info", "i", "还没有生成分镜", "请从项目入口新建，或在终端运行 precut script 与 precut match，再刷新本页。", null, null);
      return;
    }
    const approval = data.approval || {};
    const finalStatus = data.final_status || {};
    const final = data.final;
    const auto = autoStage();
    const stage = shownStage();
    const s1 = stage1State();
    if (state.localDirty) {
      setBanner(
        true,
        "is-warn",
        "✎",
        "有手动修改还没保存",
        auto >= 2
          ? "保存后，旧的阶段 1 确认与动态预演会失效；需要重新确认图片分镜，再生成动态预演。"
          : "保存后会更新图片分镜本，并让旧的阶段 1 确认失效；请重新确认图片分镜。",
        "保存修改",
        () => saveEdits(true),
      );
      return;
    }
    if (isRenderingJob()) {
      setBanner(true, "is-info", "…", "正在自动剪辑最终成片", "已完成最终确认，PreCut 正在按时间线编码并做 FFprobe 实测验收，可留在本页等待。", null, null);
      return;
    }
    if (auto >= 3) {
      if (final && final.ok && final.storyboard_revision === data.storyboard.revision) {
        setBanner(
          true,
          "is-ok",
          "✓",
          "阶段 3 · 最终成片已通过实测验收",
          `确认人：${approval.record?.reviewer || "—"} · ${final.duration?.toFixed(3) || "—"}s · ${final.video?.width}×${final.video?.height} · ${final.video?.bit_rate_kbps} kb/s`,
          "查看成片 ↓",
          () => goViewStage(3),
        );
      } else if (finalStatus.status === "failed") {
        setBanner(true, "is-danger", "×", "自动剪辑没有完成", finalStatus.error || "请查看渲染日志后重试。", "重新确认并重试", openConfirmDialog);
      } else if (!final || !final.ok) {
        setBanner(
          true,
          "is-ok",
          "✓",
          "阶段 2 已最终确认 · 等待自动剪辑",
          "分镜与动态预演的指纹已绑定到 approval.json。点击「开始自动剪辑」输出最终成片；这一步才会生成 MP4 成片。",
          "开始自动剪辑",
          openConfirmDialog,
        );
      } else {
        setBanner(true, "is-ok", "✓", "已确认 · 有上一版成片", "当前版本的最终确认有效，可查看当前成片。", "查看成片 ↓", () => goViewStage(3));
      }
      return;
    }
    if (stage === 1) {
      if (auto >= 2) {
        setBanner(
          true,
          "is-ok",
          "✓",
          "阶段 1 图片分镜已确认 · 阶段 2 已解锁",
          "当前仍只生成图片。需要核对节奏时，进入阶段 2 后手动点击「生成动态预演」；不会自动渲染或直接成片。",
          "进入阶段 2 →",
          () => goViewStage(2),
        );
      } else if (s1.status === "stale") {
        setBanner(
          true,
          "is-warn",
          "!",
          "图片分镜有修改，需要重新确认阶段 1",
          s1.reason || "旧的图片分镜确认与动态预演已失效。请核对最新图片分镜本，再次确认阶段 1。",
          "确认图片分镜 →",
          openStage1Dialog,
        );
      } else {
        setBanner(
          true,
          "is-warn",
          "!",
        "阶段 1 · 动作拆解 → 图片分镜本",
          "每个素材已拆成动作，并留存静帧与剪辑点；匹配以 A#### 动作单元为候选，而不是整条素材。逐镜核对图片与文案，确认图片分镜后才解锁阶段 2 动态预演；此阶段不会生成任何视频。",
          "确认图片分镜 →",
          openStage1Dialog,
        );
      }
      return;
    }
    if (stage === 2) {
      if (approval.status === "rejected") {
        setBanner(true, "is-danger", "×", "这版动态预演已退回修改", (approval.record && approval.record.note) || "按你的意见修改图片分镜后，需要重新确认阶段 1，再生成动态预演。", null, null);
        return;
      }
      if (!previewIsValid()) {
        setBanner(
          true,
          "is-info",
          "▶",
          "图片分镜已确认 · 阶段 2 已解锁",
          "点击「生成动态预演」按当前图片分镜渲染低码率视频，核对节奏与镜头衔接。这一步仍不会生成最终成片。",
          "生成动态预演",
          generatePreview,
        );
        return;
      }
      setBanner(
        true,
        "is-warn",
        "!",
        "阶段 2 · 动态预演等待你最终确认",
        "逐镜检查节奏、镜头衔接与文案。点击「最终确认」后才会自动剪辑成片；确认前不会生成成片。若再修改并保存，会自动退回阶段 1。",
        "去最终确认",
        openConfirmDialog,
      );
      return;
    }
    setBanner(false, "", "", "", "", null, null);
  }

  // ── Render: preview & timeline ──────────────────────────────────────
  function renderPreview() {
    const data = state.data;
    if (!data) return;
    const card = $("#previewCard");
    const stageNumber = shownStage();
    const stage1Mode = stageNumber === 1;
    const s1 = stage1State();
    const stage1Board = $("#stage1Board");
    const previewStage = $("#previewStage");
    const video = $("#animatic");
    const transport = $("#transport");
    const badge = $("#previewBadge");
    const stale = $("#previewStale");
    $("#previewHeading").textContent = stage1Mode ? "图片分镜预剪本" : "动态预演";
    $("#previewSubLabel").textContent = stage1Mode ? "STAGE 1 · IMAGES ONLY" : "STAGE 2 · ANIMATIC";
    $("#previewSectionNo").textContent = stage1Mode ? "01" : "02";
    card.hidden = stageNumber === 3 || stageNumber === 0;
    card.classList.toggle("is-stage1", stage1Mode);
    stage1Board.hidden = !stage1Mode;
    previewStage.hidden = stage1Mode;
    transport.hidden = stage1Mode || stageNumber !== 2;
    $("#ratioTag").textContent = (data.project && data.project.settings && data.project.settings.aspect_ratio) || "";
    if (stage1Mode) {
      badge.textContent = s1.status === "approved" ? "图片分镜已确认 · 仅图片" : "仅图片 · 待确认";
      badge.className = `badge ${s1.status === "approved" ? "is-ok" : "is-warn"}`;
      previewStage.classList.remove("has-video", "is-stale");
      stale.hidden = true;
      if (video.getAttribute("src")) { video.pause(); video.removeAttribute("src"); video.load(); }
      renderStage1Board();
      return;
    }
    if (stageNumber === 3 || stageNumber === 0) {
      if (video.getAttribute("src")) video.pause();
      return;
    }
    // Stage 2: the animatic preview.
    const outputs = data.outputs || {};
    const hasPreview = !!outputs.preview_url;
    const localChanged = state.localDirty || data.dirty;
    const valid = previewIsValid() && !localChanged;
    const approval = data.approval || {};
    if (!hasPreview) {
      previewStage.classList.remove("has-video", "is-stale");
      stale.hidden = true;
      badge.textContent = "尚未生成动态预演";
      badge.className = "badge";
      if (video.getAttribute("src")) { video.removeAttribute("src"); video.load(); }
      return;
    }
    previewStage.classList.add("has-video");
    previewStage.classList.toggle("is-stale", !valid);
    stale.hidden = valid;
    if (video.getAttribute("src") !== outputs.preview_url) {
      video.setAttribute("src", outputs.preview_url);
      video.load();
    }
    if (!valid) {
      badge.textContent = "动态预演已过期";
      badge.className = "badge is-danger";
    } else if (approval.status === "approved" && approval.effective) {
      badge.textContent = "当前版本 · 已确认";
      badge.className = "badge is-ok";
    } else if (approval.status === "rejected") {
      badge.textContent = "当前版本 · 已退回";
      badge.className = "badge is-danger";
    } else {
      badge.textContent = "当前版本 · 待最终确认";
      badge.className = "badge is-warn";
    }
  }

  function renderStage1Board() {
    const board = $("#stage1Board");
    if (!board || board.hidden) return;
    const shot = selectedShot();
    if (!shot) return;
    const index = selectedIndex();
    const total = state.shots.length;
    const image = $("#stage1Image");
    const frame = shot.thumb_url || `/media/thumb/${shot.source_id}`;
    image.onerror = () => { image.onerror = null; image.src = `/media/thumb/${shot.source_id}`; };
    image.src = frame;
    image.alt = `${shot.heading || "镜头"}的画面分镜`;
    $("#stage1ShotLabel").textContent = `${shot.id} · SHOT ${pad(index + 1, 2)} / ${pad(total, 2)}`;
    $("#stage1Duration").textContent = `${num(shot.timeline_in).toFixed(2)}s → ${num(shot.timeline_out).toFixed(2)}s`;
    $("#stage1Heading").textContent = shot.heading || "未命名镜头";
    $("#stage1Text").textContent = shot.text || "（未填写文案）";
    const score = num(shot.match && shot.match.score, 0);
    const flags = shot.flags || [];
    const reason = ((shot.match && shot.match.reasons) || []).slice(0, 2).join("；") || "手动选择素材";
    $("#stage1Meta").innerHTML = `
      ${shot.action_id ? `<span class="chip chip-action"><b>${esc(shot.action_id)}</b> 动作剪辑点</span>` : ""}
      <span class="chip"><b>${esc(shot.source_id)}</b>${esc(shot.source_title || "")}</span>
      <span class="chip">${num(shot.source_in).toFixed(2)}–${num(shot.source_out).toFixed(2)}s</span>
      <span class="chip">${num(shot.duration).toFixed(2)}s</span>
      <span class="chip">×${num(shot.speed, 1).toFixed(2)}</span>
      <span class="chip ${score < WEAK_THRESHOLD ? "chip-warn" : "chip-ok"}">图片匹配 ${Math.round(score)}</span>
      ${flags.includes("short_clip") ? `<span class="chip chip-warn">素材短 ${Math.max(0, num(shot.shortfall)).toFixed(1)}s</span>` : ""}
      ${flags.includes("long_clip") ? `<span class="chip chip-warn">动作长 ${Math.max(0, num(shot.overage)).toFixed(1)}s</span>` : ""}
      <span class="chip chip-soft" title="${esc(reason)}">${esc(reason)}</span>`;
    const rev = (state.data.storyboard && state.data.storyboard.revision) || 0;
    $("#stage1SheetLink").href = `/storyboard.html?r=${rev}`;
    $("#stage1ImageLink").href = `/storyboard-image.png?r=${rev}`;
    $("#stage1PrevBtn").disabled = index <= 0;
    $("#stage1NextBtn").disabled = index < 0 || index >= total - 1;
    const auto = autoStage();
    const button = $("#stage1InlineConfirmBtn");
    button.disabled = state.busy || isRenderingJob() || state.localDirty;
    button.textContent = auto >= 2 ? "进入阶段 2 动态预演 →" : "确认图片分镜，进入动态预演 →";
  }

  function renderTimeline() {
    const timeline = $("#timeline");
    const shots = state.shots;
    if (!shots.length) {
      timeline.innerHTML = "";
      timeline.style.gridTemplateColumns = "1fr";
      return;
    }
    timeline.style.gridTemplateColumns = shots.map((shot) => `${Math.max(0.2, num(shot.duration, 0.1))}fr`).join(" ");
    timeline.innerHTML = shots.map((shot, index) => {
      const selected = shot.id === state.selectedId ? " is-active" : "";
      const title = `${shot.id} · ${shot.heading || "未命名"} · ${shot.duration.toFixed(2)}s`;
      return `<button type="button" class="tl-block${selected}" data-id="${esc(shot.id)}" style="--c:${PALETTE[index % PALETTE.length]}" title="${esc(title)}"><b>${pad(index + 1, 2)} · ${esc(shot.heading || "未命名")}</b><span>${fmtTime(shot.timeline_in)} · ${num(shot.duration).toFixed(1)}s</span></button>`;
    }).join("");
    syncPlayhead(state.lastTime);
  }

  function seekToShot(shot) {
    const video = $("#animatic");
    if (!video.getAttribute("src")) return;
    try {
      const t = Math.min(num(shot.timeline_in) + 0.02, Math.max(0, num(shot.timeline_out) - 0.02));
      if (num(video.duration)) video.currentTime = Math.max(0, Math.min(t, video.duration - 0.01));
      else video.currentTime = t;
      state.lastTime = t;
      syncPlayhead(t);
    } catch (err) { /* seeking is best-effort */ }
  }

  function syncPlayhead(seconds) {
    const t = Math.max(0, num(seconds));
    state.lastTime = t;
    $("#currentTime").textContent = fmtTime(t);
    const shots = state.shots;
    let idx = -1;
    for (let i = 0; i < shots.length; i += 1) {
      if (t >= num(shots[i].timeline_in) - 1e-3 && t < num(shots[i].timeline_out) - 1e-3) { idx = i; break; }
    }
    if (idx < 0 && shots.length && t >= num(shots[shots.length - 1].timeline_in) - 0.05) idx = shots.length - 1;
    $$(".tl-block").forEach((el, i) => el.classList.toggle("is-playing", i === idx));
    if (idx >= 0) {
      $("#nowShotLabel").textContent = `${pad(idx + 1, 2)} / ${shots[idx].id}`;
      $("#nowShotText").textContent = shots[idx].heading || shots[idx].text || "";
    } else {
      $("#nowShotLabel").textContent = "选择镜头查看";
      $("#nowShotText").textContent = "";
    }
  }

  // ── Render: shot list ───────────────────────────────────────────────
  function framingLabel(mode) { return mode === "blur_pad" ? "完整画面" : "主体裁切"; }

  function renderShotList() {
    const list = $("#shotList");
    const empty = $("#shotListEmpty");
    const shots = state.shots;
    if (!shots.length) {
      list.innerHTML = "";
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    const usage = (state.localSummary && state.localSummary.clip_usage) || {};
    const html = shots.map((shot, index) => {
      const selected = shot.id === state.selectedId ? " is-selected" : "";
      const warning = shot.flags && shot.flags.length ? " has-warning" : "";
      const score = num(shot.match && shot.match.score, 0);
      const scoreClass = score >= 40 ? "chip-ok" : (score >= WEAK_THRESHOLD ? "chip-warn" : "chip-danger");
      const flags = [];
      if (shot.flags && shot.flags.includes("short_clip")) flags.push(`<span class="chip chip-warn">素材短 ${Math.max(0, num(shot.shortfall)).toFixed(1)}s</span>`);
      if (shot.flags && shot.flags.includes("long_clip")) flags.push(`<span class="chip chip-warn">动作长 ${Math.max(0, num(shot.overage)).toFixed(1)}s</span>`);
      if ((usage[shot.source_id] || []).length > 1) flags.push(`<span class="chip chip-warn">素材复用</span>`);
      const reasons = (shot.match && shot.match.reasons) || [];
      const reasonText = reasons.slice(0, 2).join(" · ") || "手动选择素材";
      const thumb = shot.thumb_url || `/media/thumb/${shot.source_id}`;
      const fallback = `/media/thumb/${shot.source_id}`;
      const title = shot.heading || "未命名镜头";
      return `<article class="shot-card${selected}${warning}" data-id="${esc(shot.id)}" tabindex="0" role="button" aria-current="${shot.id === state.selectedId ? "true" : "false"}" aria-label="镜头 ${esc(shot.id)} ${esc(title)}">
  <div class="shot-num"><b>${pad(index + 1, 2)}</b><small>${esc(shot.id)}</small></div>
  <div class="shot-thumb"><img src="${esc(thumb)}" alt="${esc(title)}" loading="lazy" onerror="this.onerror=null;this.src='${esc(fallback)}'"><span class="play-hint">PRE-CUT</span><span class="tc-chip">${fmtTime(shot.timeline_in)}</span></div>
  <div class="shot-content">
    <div class="shot-topline"><h3 class="shot-heading">${esc(title)}</h3><span class="chip ${scoreClass}">匹配 ${Math.round(score)}</span>${flags.join("")}</div>
    <p class="shot-text">${esc(shot.text || "（未填写文案）")}</p>
    <div class="shot-meta">
      ${shot.action_id ? `<span class="chip chip-action" title="匹配/选用的动作单元"><b>${esc(shot.action_id)}</b> 动作</span>` : ""}
      <span class="chip"><b>${esc(shot.source_id)}</b>${esc(shot.source_title || "")}</span>
      <span class="chip">${num(shot.source_in).toFixed(2)}–${num(shot.source_out).toFixed(2)}s</span>
      <span class="chip">×${num(shot.speed, 1).toFixed(2)}</span>
      <span class="chip">${num(shot.duration).toFixed(2)}s / 标的 ${num(shot.target_duration).toFixed(1)}s</span>
      <span class="chip chip-soft">${framingLabel(shot.framing && shot.framing.mode)}</span>
    </div>
    <div class="shot-matchline"><b>检索依据</b> ${esc(reasonText)}</div>
  </div>
  <div class="shot-controls" aria-label="调整顺序与更换">
    <button type="button" class="icon-btn" data-action="swap" data-id="${esc(shot.id)}" title="更换为下一个候选动作" aria-label="更换镜头">↻</button>
    <button type="button" class="icon-btn" data-action="move-up" data-id="${esc(shot.id)}" title="上移镜头" aria-label="上移镜头" ${index === 0 ? "disabled" : ""}>↑</button>
    <button type="button" class="icon-btn" data-action="move-down" data-id="${esc(shot.id)}" title="下移镜头" aria-label="下移镜头" ${index === shots.length - 1 ? "disabled" : ""}>↓</button>
  </div>
</article>`;
    }).join("");
    list.innerHTML = html;
  }

  // ── Render: inspector ───────────────────────────────────────────────
  function splitKeywords(value) {
    const seen = new Set();
    return String(value || "").split(/[,，、;；/|｜\n]+/).map((x) => x.trim().toLowerCase()).filter((x) => {
      if (!x || seen.has(x)) return false;
      seen.add(x);
      return true;
    }).slice(0, 16);
  }

  function renderInspector() {
    const shot = selectedShot();
    const fields = $("#inspectorFields");
    const empty = $("#inspectorEmpty");
    const title = $("#inspectorTitle");
    if (!shot) {
      fields.hidden = true;
      empty.hidden = false;
      title.textContent = "镜头编辑";
      return;
    }
    fields.hidden = false;
    empty.hidden = true;
    title.textContent = `镜头 ${shot.id}`;
    $("#editHeading").value = shot.heading || "";
    $("#editText").value = shot.text || "";
    $("#editKeywords").value = (shot.keywords || []).join(", ");
    $("#editTarget").value = num(shot.target_duration, 3);
    $("#editSpeed").value = num(shot.speed, 1);
    $("#editIn").value = num(shot.source_in).toFixed(2);
    $("#editOut").value = num(shot.source_out).toFixed(2);
    $("#editIn").max = num(shot.clip_duration || shot.source_out).toFixed(2);
    $("#editOut").max = num(shot.clip_duration || shot.source_out).toFixed(2);
    const select = $("#editSource");
    select.innerHTML = ((state.data.library && state.data.library.clips) || []).map((clip) => `<option value="${esc(clip.id)}">${esc(clip.id)} · ${esc(clip.title)} · ${num(clip.duration).toFixed(1)}s</option>`).join("");
    select.value = shot.source_id;
    const action = shot.action_id ? actionMap().get(shot.action_id) : null;
    const origin = $("#actionOrigin");
    if (action) {
      const exact = action.source_id === shot.source_id
        && Math.abs(num(action.cut_in) - num(shot.source_in)) <= 0.005
        && Math.abs(num(action.cut_out) - num(shot.source_out)) <= 0.005;
      origin.hidden = false;
      origin.innerHTML = `<span>来源动作 <b>${esc(action.id)}</b> · ${num(action.cut_in).toFixed(2)}–${num(action.cut_out).toFixed(2)}s · 关键帧 ${num(action.keyframe_time).toFixed(2)}s</span>${exact
        ? '<span class="action-origin-state">剪辑点已锁定为动作切点</span>'
        : `<button type="button" class="text-btn" data-restore-action="${esc(action.id)}">恢复动作切点</button>`}`;
    } else {
      origin.hidden = true;
      origin.innerHTML = "";
    }
    const framing = shot.framing || { mode: "crop", focus_x: 0.5, focus_y: 0.5 };
    $("#editFraming").value = framing.mode || "crop";
    $("#editAudio").checked = !!shot.audio;
    $("#editFx").value = Math.round(num(framing.focus_x, 0.5) * 100);
    $("#editFy").value = Math.round(num(framing.focus_y, 0.5) * 100);
    updateInspectorDerived();
  }

  function updateInspectorDerived() {
    const shot = selectedShot();
    if (!shot) return;
    const idx = selectedIndex();
    const framing = shot.framing || {};
    const duration = round6(Math.max(0, num(shot.source_out) - num(shot.source_in)) / Math.max(0.01, num(shot.speed, 1)));
    $("#actualDuration").textContent = `${duration.toFixed(2)} s`;
    $("#sourceDuration").textContent = `${num(shot.clip_duration, 0).toFixed(2)} s`;
    $("#sourceRange").textContent = `${num(shot.source_in).toFixed(2)}–${num(shot.source_out).toFixed(2)}s`;
    $("#textCount").textContent = `${String(shot.text || "").length} 字`;
    $("#editIn").max = num(shot.clip_duration || shot.source_out).toFixed(2);
    $("#editOut").max = num(shot.clip_duration || shot.source_out).toFixed(2);
    $("#fxValue").textContent = `${Math.round(num(framing.focus_x, 0.5) * 100)}%`;
    $("#fyValue").textContent = `${Math.round(num(framing.focus_y, 0.5) * 100)}%`;
    const focusBlock = $("#focusBlock");
    focusBlock.classList.toggle("is-disabled", (framing.mode || "crop") !== "crop");
    $("#moveUpBtn").disabled = idx <= 0;
    $("#moveDownBtn").disabled = idx < 0 || idx >= state.shots.length - 1;
    $("#deleteBtn").disabled = state.shots.length <= 1;
    $("#duplicateBtn").disabled = state.shots.length >= 500;
    const score = num(shot.match && shot.match.score, 0);
    const badge = $("#scoreNow");
    badge.textContent = score > 0 ? `匹配 ${Math.round(score)}` : "手动选择";
    badge.className = "score-badge" + (score <= 0 ? " is-zero" : (score < WEAK_THRESHOLD ? " is-low" : ""));
    const reasons = [].concat((shot.match && shot.match.reasons) || []);
    if (!reasons.length) reasons.push("手动选择素材");
    const chips = reasons.map((r) => `<span class="reason-chip${score < WEAK_THRESHOLD ? " is-low" : ""}">${esc(r)}</span>`);
    if (score < WEAK_THRESHOLD) chips.push(`<span class="reason-chip is-low">低把握 · 请人工核对画面</span>`);
    $("#matchReasons").innerHTML = chips.join("");
    renderCandidates();
  }

  function candidateThumb(clipId, actionId) {
    return actionId ? `/actions/still/${actionId}` : `/media/thumb/${clipId}`;
  }
  function sameActionCandidate(a, b) {
    if (a.action_id && b.action_id) return a.action_id === b.action_id;
    return a.clip_id === b.clip_id
      && Math.abs(num(a.source_in) - num(b.source_in)) < 0.02
      && Math.abs(num(a.source_out) - num(b.source_out)) < 0.02;
  }

  function renderCandidates() {
    const shot = selectedShot();
    const container = $("#candidateList");
    const moreBox = $("#candidateMore");
    if (!shot) { container.innerHTML = ""; moreBox.hidden = true; return; }
    let candidates = state.rematch[shot.id];
    if (!candidates) {
      const match = shot.match || {};
      const current = {
        clip_id: shot.source_id, clip_title: shot.source_title || shot.source_id,
        filename: shot.source_filename || "", action_id: shot.action_id || match.action_id || null,
        action_label: match.action_label || null, action_still: shot.action_still || null,
        source_in: shot.source_in, source_out: shot.source_out,
        source_duration: num(shot.source_out) - num(shot.source_in), speed: num(shot.speed, 1),
        duration: shot.duration, target_duration: shot.target_duration, shortfall: shot.shortfall,
        score: num(match.score, 0), reasons: match.reasons || [], note: match.note || "",
      };
      const alts = Array.isArray(match.alternatives) ? match.alternatives.filter((c) => c && c.clip_id) : [];
      candidates = [current, ...alts.filter((c) => !sameActionCandidate(c, current))];
    }
    state.currentCandidates = candidates;
    if (!candidates.length) {
      container.innerHTML = `<div class="candidate-empty">暂无候选。修改文案后点「按当前文案重新匹配素材」。</div>`;
      moreBox.hidden = true;
      return;
    }
    const shown = candidates.slice(0, state.candidateLimit);
    container.innerHTML = shown.map((cand, index) => {
      const score = num(cand.score, 0);
      const isCurrent = sameActionCandidate(cand, {
        action_id: shot.action_id || (shot.match && shot.match.action_id) || null,
        clip_id: shot.source_id, source_in: shot.source_in, source_out: shot.source_out,
      });
      const scoreClass = score < WEAK_THRESHOLD ? " is-low" : "";
      const actionPrefix = cand.action_id ? `${cand.action_id} · ` : "";
      return `<div class="candidate${isCurrent ? " is-current" : ""}">
  <img src="${esc(candidateThumb(cand.clip_id, cand.action_id))}" alt="${esc(cand.clip_title || cand.clip_id)}" loading="lazy" onerror="this.onerror=null;this.src='/media/thumb/${esc(cand.clip_id)}'">
  <div class="candidate-info">
    <span class="candidate-title">${esc(cand.action_label || cand.clip_title || cand.clip_id)}</span>
    <span class="candidate-meta" title="${esc((cand.reasons || []).join("；"))}">${esc(actionPrefix + cand.clip_id)} · ${num(cand.source_in).toFixed(2)}–${num(cand.source_out).toFixed(2)}s · ${num(cand.duration).toFixed(1)}s${num(cand.shortfall) > 0.05 ? " · ⚠ 动作短于标的" : ""}</span>
  </div>
  <span class="candidate-score${scoreClass}">${score > 0 ? Math.round(score) : "—"}</span>
  <button type="button" class="candidate-use" data-candidate-index="${index}" ${isCurrent ? "disabled" : ""}>${isCurrent ? "当前" : "更换"}</button>
</div>`;
    }).join("");
    const hasMore = candidates.length > shown.length;
    moreBox.hidden = !hasMore;
    if (hasMore) {
      $("#moreCandidatesBtn").textContent = `显示更多候选（已显示 ${shown.length} / ${candidates.length}）`;
    }
  }

  function swapCandidate() {
    const shot = selectedShot();
    if (!shot) { toast("请先选中一个镜头，再点击更换。", true); return; }
    if (!beginEdit()) return;
    const candidates = state.currentCandidates || [];
    if (candidates.length < 2) {
      toast("当前候选不足 2 个，请先点「按当前文案重新匹配素材」。", true);
      return;
    }
    const current = {
      action_id: shot.action_id || (shot.match && shot.match.action_id) || null,
      clip_id: shot.source_id, source_in: shot.source_in, source_out: shot.source_out,
    };
    let index = candidates.findIndex((c) => sameActionCandidate(c, current));
    if (index < 0) index = 0;
    for (let tries = 0; tries < candidates.length; tries++) {
      index = (index + 1) % candidates.length;
      const cand = candidates[index];
      if (!sameActionCandidate(cand, current)) {
        applyCandidate(cand);
        toast(`已更换为第 ${index + 1}/${candidates.length} 个候选：${cand.action_id || cand.clip_id} · ${cand.clip_title || ""}`);
        return;
      }
    }
    toast("没有可更换的其他候选。", true);
  }

  function currentClip(shot) { return libraryMap().get(shot.source_id); }

  function applyCandidate(cand) {
    const shot = selectedShot();
    if (!shot) return;
    if (!beginEdit()) return;
    const candidates = state.currentCandidates || [];
    shot.source_id = cand.clip_id;
    shot.source_in = round6(Math.max(0, num(cand.source_in)));
    shot.source_out = round6(Math.max(num(cand.source_in) + 0.05, num(cand.source_out)));
    shot.speed = Math.max(0.5, Math.min(2, num(cand.speed, 1)));
    shot.action_id = cand.action_id || null;
    shot.action_still = cand.action_still || null;
    const remaining = candidates.filter((c) => !sameActionCandidate(c, cand));
    shot.match = {
      score: num(cand.score, 0), reasons: cand.reasons || ["手动采用候选素材"], origin: "auto",
      action_id: cand.action_id || null, action_label: cand.action_label || null,
      segment_id: cand.segment_id || cand.action_id || null, shortfall: num(cand.shortfall, 0), note: cand.note || "",
      alternatives: remaining.slice(0, 30).map((c) => clone(c)),
    };
    shot.thumb_url = cand.action_id ? `/actions/still/${cand.action_id}` : `/media/thumb/${cand.clip_id}`;
    // Keep the full candidate pool for one-click swapping without re-querying.
    state.rematch[shot.id] = candidates;
    afterEdit({ rerenderInspector: true });
    toast(`已采用${cand.action_id ? ` 动作 ${cand.action_id}（${cand.clip_id}）` : ` ${cand.clip_id}`} · ${cand.clip_title || ""}，可点「换一个」继续更换`);
  }

  // ── Render: final result ────────────────────────────────────────────
  function renderFinal() {
    const data = state.data;
    const section = $("#finalShowcase");
    if (!data || shownStage() !== 3 || !data.final || !data.outputs || !data.outputs.final_url) {
      section.hidden = true;
      return;
    }
    const final = data.final;
    section.hidden = false;
    const current = isCurrentFinal();
    $("#finalTitle").textContent = current ? "最终成片 · 已通过验收" : "上一版最终成片";
    const video = $("#finalVideo");
    if (video.getAttribute("src") !== data.outputs.final_url) {
      video.setAttribute("src", data.outputs.final_url);
      video.load();
    }
    $("#finalVideoLink").href = data.outputs.final_url;
    $("#finalReportLink").href = "/download/final_report.md";
    $("#finalDownloadLink").href = "/download/verification.json";
    const v = final.video || {};
    const a = final.audio || {};
    const approval = data.approval || {};
    const reviewer = approval.effective && approval.record ? approval.record.reviewer : "—";
    const friendly = {
      codec_h264: "H.264 视频", pixel_format_yuv420p: "yuv420p", width: `${v.width}px 宽`, height: `${v.height}px 高`,
      display_aspect: "画面比例", fps_avg: "恒定帧率", video_bitrate: "实测码流", duration: "时长一致",
      audio_codec_aac: "AAC 音频", audio_sample_rate: "48kHz 音频", audio_stereo: "立体声", faststart: "Faststart", container_mp4: "MP4 容器",
    };
    const checkItems = Object.entries(final.checks || {}).filter(([key]) => friendly[key]).map(([key, item]) => {
      const label = friendly[key];
      const detail = key === "video_bitrate" ? `${item.actual} kb/s` : (key === "fps_avg" ? `${item.actual} fps` : (key === "duration" ? `${Number(item.actual && typeof item.actual === "object" ? item.actual.seconds : item.actual).toFixed(3)}s` : ""));
      return `<div class="check-item ${item.ok ? "is-ok" : "is-fail"}" title="${esc(`${item.actual} / ${item.required}`)}"><span>${esc(label)}${detail ? ` · ${esc(detail)}` : ""}</span></div>`;
    }).join("");
    $("#finalInfo").innerHTML = `
      <div class="final-stats">
        <div><b>${num(final.duration).toFixed(2)}s</b><small>实测时长</small></div>
        <div><b>${v.width}×${v.height}</b><small>${esc(final.audio && final.audio.channels === 2 ? "双声道 AAC" : "成片画幅")}</small></div>
        <div><b>${num(v.bit_rate_kbps).toFixed(0)} kb/s</b><small>实测视频码流</small></div>
        <div><b>${esc(fmtBytes(final.size_bytes))}</b><small>${esc((final.video && final.video.avg_frame_rate) || "")} fps</small></div>
      </div>
      <div class="flex-chips" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:9px">
        <span class="chip ${final.ok ? "chip-ok" : "chip-danger"}">${final.ok ? "✓ FFprobe 验收通过" : "× 验收未通过"}</span>
        <span class="chip">${current ? "当前版本" : "旧版本成片 · 当前分镜已变更"}</span>
        ${final.storyboard_revision ? `<span class="chip">r${esc(final.storyboard_revision)}</span>` : ""}
        ${reviewer && reviewer !== "—" ? `<span class="chip">确认人 · ${esc(reviewer)}</span>` : ""}
      </div>
      <div class="check-grid">${checkItems}</div>
      <p class="final-file">${esc(final.file || "")}<br>SHA-256 · ${esc(final.sha256 || "")}</p>
      <p class="final-note">${current ? "这份成片由阶段 2 的最终确认自动触发剪辑；任何对分镜的新修改都会让确认失效，原成片会保留为上一版。" : "当前分镜已经不是生成这份成片时的版本；请重新确认阶段 1、生成动态预演并最终确认。"}</p>`;
  }

  // ── Render: library ────────────────────────────────────────────────
  function renderActionBank() {
    const bank = (state.data && state.data.actions) || { total_actions: 0, actions: [] };
    const section = $("#actionBankSection");
    const actions = bank.actions || [];
    if (!actions.length) { section.hidden = true; return; }
    section.hidden = false;
    $("#actionBankCount").textContent = `${actions.length} ACTIONS · ${bank.labeled_action_count || 0} ANNOTATED`;
    $("#actionBankIntro").textContent = `已从 ${(bank.clips || []).length} 条素材拆出 ${actions.length} 个动作，其中 ${bank.labeled_action_count || 0} 个有逐动作语义标注。每条动作都留存了起始 / 峰值 / 结束静帧与剪辑点；匹配使用动作 A#### 而非整条素材。点「用此动作」会替换当前选中的镜头。`;
    const q = state.actionQuery.trim().toLowerCase();
    const filtered = actions.filter((action) => {
      if (!q) return true;
      return [action.id, action.source_id, action.clip_title, action.filename, action.description, (action.tags || []).join(" "), (action.auto_tags || []).join(" ")].join(" ").toLowerCase().includes(q);
    });
    $("#actionCountShowing").textContent = `显示 ${filtered.length} / ${actions.length}`;
    const grid = $("#actionBankGrid");
    const empty = $("#actionBankEmpty");
    if (!filtered.length) {
      grid.innerHTML = "";
      empty.hidden = false;
      empty.innerHTML = `<strong>没有找到匹配的动作</strong><p>试试别的关键词或清空搜索框。</p>`;
      return;
    }
    empty.hidden = true;
    grid.innerHTML = filtered.map((action) => {
      const tags = (action.annotation_tags && action.annotation_tags.length ? action.annotation_tags : (action.auto_tags || [])).slice(0, 6);
      const tagsHtml = tags.map((tag) => `<span class="action-tag">${esc(tag)}</span>`).join("");
      const description = action.description || "尚未逐动作语义标注 · 点开三帧对照条核对动作后写回标注";
      const imageUrl = action.still_url || (action.id ? `/actions/still/${action.id}` : `/media/thumb/${action.source_id}`);
      const stripUrl = action.strip_url || imageUrl;
      const boundary = action.cut_source === "annotated_boundaries" ? "标注边界" : "自动边界提议";
      return `<article class="action-card" data-action-id="${esc(action.id)}">
  <a class="action-card-still" href="${esc(stripUrl)}" target="_blank" rel="noopener" title="打开起始 / 峰值 / 结束三帧对照条">
    <img src="${esc(imageUrl)}" alt="${esc(action.id)} · ${esc(action.clip_title || "")}" loading="lazy" onerror="this.style.opacity='.25'">
    <span class="action-id-chip">${esc(action.id)}</span><span class="action-cut-chip">${num(action.cut_in).toFixed(2)}–${num(action.cut_out).toFixed(2)}s</span>
  </a>
  <div class="action-card-body">
    <div class="action-card-top"><b>${esc(action.clip_title || action.source_id)} · #${esc(action.index_in_clip || 1)}</b><span>${num(action.duration).toFixed(2)}s</span></div>
    <p class="action-card-desc">${esc(description)}</p>
    <div class="action-tags">${tagsHtml}</div>
    <div class="action-card-meta"><span>${esc(action.id)} · ${esc(action.source_id)} · 关键帧 ${num(action.keyframe_time).toFixed(2)}s · ${boundary}</span></div>
    <div class="action-card-actions"><a class="text-link" href="${esc(stripUrl)}" target="_blank" rel="noopener">三帧对照 ↗</a><button type="button" class="btn btn-ink btn-sm" data-use-action="${esc(action.id)}">用此动作</button></div>
  </div>
</article>`;
    }).join("");
  }

  function useAction(actionId) {
    const action = actionMap().get(actionId);
    const shot = selectedShot();
    if (!action) { toast("找不到这个动作，请刷新页面。", true); return; }
    if (!shot) { toast("请先选中一个镜头，再用动作库替换。", true); return; }
    if (!beginEdit()) return;
    const clip = libraryMap().get(action.source_id);
    if (!clip) { toast("这个动作的来源素材不存在。", true); return; }
    shot.source_id = action.source_id;
    shot.action_id = action.id;
    shot.action_still = action.still;
    shot.source_in = num(action.cut_in, 0);
    shot.source_out = num(action.cut_out, shot.source_in + 0.05);
    shot.match = {
      score: 0,
      reasons: [`手动选用动作 ${action.id} · ${num(action.cut_in).toFixed(2)}–${num(action.cut_out).toFixed(2)}s`],
      origin: "manual", action_id: action.id, alternatives: [],
    };
    shot.thumb_url = action.still_url || `/actions/still/${action.id}`;
    delete state.rematch[shot.id];
    afterEdit({ rerenderInspector: true });
    toast(`已用动作 ${action.id} 替换镜头 ${shot.id}；剪辑点是 ${num(action.cut_in).toFixed(2)}–${num(action.cut_out).toFixed(2)}s，记得保存。`);
  }

  function restoreActionCut(actionId) {
    const action = actionMap().get(actionId);
    const shot = selectedShot();
    if (!action || !shot) return;
    if (!beginEdit()) return;
    shot.source_in = num(action.cut_in);
    shot.source_out = num(action.cut_out);
    shot.action_id = action.id;
    shot.action_still = action.still;
    shot.thumb_url = action.still_url || `/actions/still/${action.id}`;
    afterEdit({ rerenderInspector: true });
    toast(`已恢复动作 ${action.id} 的剪辑点 ${num(action.cut_in).toFixed(2)}–${num(action.cut_out).toFixed(2)}s。`);
  }

  // ── Render: library ────────────────────────────────────────────────
  function renderLibrary() {
    const clips = (state.data && state.data.library && state.data.library.clips) || [];
    $("#libraryCount").textContent = `${clips.length} CLIPS`;
    const tagCount = new Map();
    clips.forEach((clip) => (clip.tags || []).forEach((tag) => tagCount.set(tag, (tagCount.get(tag) || 0) + 1)));
    const tags = [...tagCount.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).slice(0, 14).map(([tag]) => tag);
    $("#libraryTags").innerHTML = clips.length
      ? [`<button type="button" class="tag-filter${state.libTag === null ? " is-active" : ""}" data-tag="">全部素材</button>`, ...tags.map((tag) => `<button type="button" class="tag-filter${state.libTag === tag ? " is-active" : ""}" data-tag="${esc(tag)}">${esc(tag)}</button>`)].join("")
      : "";
    const q = state.libQuery.trim().toLowerCase();
    const filtered = clips.filter((clip) => {
      if (state.libTag && !(clip.tags || []).includes(state.libTag)) return false;
      if (!q) return true;
      return [clip.id, clip.title, clip.filename, clip.description, (clip.tags || []).join(" ")].join(" ").toLowerCase().includes(q);
    });
    $("#libraryCountShowing").textContent = clips.length ? `显示 ${filtered.length} / ${clips.length}` : "";
    const grid = $("#libraryGrid");
    const empty = $("#libraryEmpty");
    if (!clips.length) {
      grid.innerHTML = "";
      empty.hidden = false;
      return;
    }
    if (!filtered.length) {
      grid.innerHTML = "";
      empty.hidden = false;
      empty.innerHTML = `<strong>没有找到匹配的素材</strong><p>试试别的关键词，或清除搜索与标签筛选。</p>`;
      return;
    }
    empty.hidden = true;
    grid.innerHTML = filtered.map((clip) => {
      const tagsHtml = (clip.tags || []).slice(0, 4).map((tag) => `<span class="clip-tag">${esc(tag)}</span>`).join("");
      const description = clip.description || (clip.annotation_status === "filename_only" ? "仅按文件名索引。补充视觉标注可提升自动匹配准确度。" : "暂无描述");
      const aspect = clip.aspect_ratio || "16:9";
      return `<article class="clip-card" data-clip-id="${esc(clip.id)}">
  <a class="clip-visual" href="/media/sheet/${esc(clip.id)}" target="_blank" rel="noopener" title="打开接触表">
    <img src="${esc(clip.thumb_url || `/media/thumb/${clip.id}`)}" alt="${esc(clip.title)}" loading="lazy" onerror="this.style.opacity='.25'">
    <span class="clip-id">${esc(clip.id)}</span><span class="clip-duration">${fmtDuration(clip.duration)} · ${esc(aspect)}</span>
  </a>
  <div class="clip-body">
    <div class="clip-title">${esc(clip.title)}</div>
    <div class="clip-desc">${esc(description)}</div>
    <div class="clip-tags">${tagsHtml}</div>
    <div class="clip-actions">
      <button type="button" class="btn btn-ink btn-sm" data-add-clip="${esc(clip.id)}">＋ 新镜头</button>
      <a class="btn btn-ghost btn-sm" href="/media/sheet/${esc(clip.id)}" target="_blank" rel="noopener">接触表 ↗</a>
    </div>
  </div>
</article>`;
    }).join("");
  }

  function renderAll() {
    if (!state.data) return;
    recalcLocal();
    if (!state.shots.some((shot) => shot.id === state.selectedId)) state.selectedId = state.shots.length ? state.shots[0].id : null;
    renderChrome();
    renderPreview();
    renderTimeline();
    renderShotList();
    renderStage1Board();
    renderInspector();
    renderFinal();
    renderActionBank();
    renderLibrary();
  }

  // ── Server actions ──────────────────────────────────────────────────
  async function saveEdits(showMessage = true) {
    if (!state.localDirty) return true;
    if (isRenderingJob()) { toast("最终成片正在自动剪辑，暂时不能保存分镜修改。", true); return false; }
    if (state.busy) return false;
    setBusy(true, "正在保存手动修改…", "写入分镜修订版本并生成本镜缩略图与分镜本文档");
    try {
      const data = await api("/api/save", {
        method: "POST",
        body: { expected_revision: state.data.storyboard.revision, storyboard: localStoryboard() },
      });
      const selected = state.selectedId;
      adoptState(data.state);
      state.selectedId = state.shots.some((shot) => shot.id === selected) ? selected : (state.shots[0] && state.shots[0].id) || null;
      setBusy(false, "", "");
      renderAll();
      if (showMessage) toast(`已保存为 r${data.state.storyboard.revision}。图片分镜本已更新；请核对后确认阶段 1，阶段 2 动态预演才会解锁。`);
      return true;
    } catch (err) {
      setBusy(false, "", "");
      toast(`保存失败：${err.message}`, true);
      return false;
    }
  }

  async function generatePreview() {
    if (!state.data || !state.data.storyboard) return;
    if (state.busy) return;
    if (isRenderingJob()) { toast("最终成片正在自动剪辑，请等待完成。", true); return; }
    if (state.localDirty) {
      const saved = await saveEdits(false);
      if (!saved) return;
    }
    if (autoStage() < 2 || !stage1Effective()) {
      toast("修改已经保存。请先确认当前图片分镜，阶段 2 动态预演才会解锁。", true);
      return;
    }
    setBusy(true, "正在生成阶段 2 动态预演…", "按当前图片分镜渲染低码率 animatic；此步骤仍不会生成最终成片");
    try {
      const data = await api("/api/preview", { method: "POST", body: {} });
      const selected = state.selectedId;
      adoptState(data.state);
      state.selectedId = state.shots.some((shot) => shot.id === selected) ? selected : (state.shots[0] && state.shots[0].id) || null;
      setBusy(false, "", "");
      renderAll();
      toast("阶段 2 动态预演已生成。请核对节奏与衔接，满意后点击「最终确认」；确认前不会生成成片。");
      const video = $("#animatic");
      try { video.currentTime = 0; } catch (err) {}
    } catch (err) {
      setBusy(false, "", "");
      toast(`动态预演生成失败：${err.message}`, true);
    }
  }

  async function rematchSelected() {
    const shot = selectedShot();
    if (!shot || !beginEdit()) return;
    if (state.busy) return;
    const keywords = splitKeywords($("#editKeywords").value);
    setBusy(true, "正在按动作重新匹配…", "对动作库中的每个动作单元重新打分，兼顾描述、标签、时长与画面属性");
    try {
      const otherUsed = [...new Set(state.shots.filter((item) => item.id !== shot.id).map((item) => item.source_id))];
      const otherUsedActions = [...new Set(state.shots.filter((item) => item.id !== shot.id && item.action_id).map((item) => item.action_id))];
      const data = await api("/api/rematch", {
        method: "POST",
        body: {
          text: shot.text || "",
          keywords,
          target_duration: num(shot.target_duration, 3),
          used_clip_ids: otherUsed,
          used_action_ids: otherUsedActions,
          limit: 100,
        },
      });
      setBusy(false, "", "");
      const candidates = data.candidates || [];
      if (!candidates.length) { toast("没有检索到候选素材，请补充素材库或修改文案。", true); return; }
      state.candidateLimit = 12;
      state.rematch[shot.id] = candidates;
      renderCandidates();
      state.currentCandidates = candidates;
      const chosen = candidates[0];
      applyCandidate(chosen);
      toast(`已匹配到动作 ${chosen.action_id || "—"} · ${chosen.clip_title}（匹配 ${Math.round(num(chosen.score))}），共 ${candidates.length} 个候选可一键更换，记得保存。`);
    } catch (err) {
      setBusy(false, "", "");
      toast(`重新匹配失败：${err.message}`, true);
    }
  }

  // ── Stage 1 image-storyboard confirmation ──────────────────────────
  function openStage1Dialog() {
    const data = state.data;
    if (!data || !data.storyboard) return;
    if (state.localDirty) { toast("有未保存修改。请先点「保存修改」，再确认图片分镜。", true); return; }
    if (isRenderingJob()) { toast("最终成片正在自动剪辑，请等待完成。"); return; }
    if (autoStage() >= 2) { goViewStage(2); return; }
    const summary = state.localSummary || data.storyboard.summary || {};
    $("#stage1Summary").innerHTML = `
      <div><span>镜头数</span><strong>${summary.shot_count || 0} 个</strong></div>
      <div><span>图片分镜时长标的</span><strong>${num(summary.total_duration).toFixed(2)} s</strong></div>
      <div><span>阶段 1 产物</span><strong>仅图片 · 无视频</strong></div>`;
    const warnings = (state.localWarnings || []).concat(data.storyboard.warnings || []).filter((w, i, arr) => arr.indexOf(w) === i);
    const warningsBox = $("#stage1Warnings");
    if (warnings.length) warningsBox.innerHTML = `<b>请留意当前共有 ${warnings.length} 条提示</b><ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
    else warningsBox.innerHTML = "";
    try {
      $("#stage1Reviewer").value = localStorage.getItem("precut.stage1Reviewer") || localStorage.getItem("precut.reviewer") || "";
    } catch (err) { /* ignore */ }
    $("#stage1Note").value = "";
    $("#stage1Check").checked = false;
    if (typeof $("#stage1Dialog").showModal === "function") $("#stage1Dialog").showModal();
    else $("#stage1Dialog").setAttribute("open", "");
    setTimeout(() => $("#stage1Reviewer").focus(), 80);
  }

  function closeStage1Dialog() {
    const dialog = $("#stage1Dialog");
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  }

  async function submitStage1Confirm() {
    const reviewer = $("#stage1Reviewer").value.trim();
    if (!reviewer) { toast("请填写图片分镜确认人。", true); $("#stage1Reviewer").focus(); return; }
    if (!$("#stage1Check").checked) { toast("请先勾选「我已逐镜核对当前图片分镜本…」。", true); return; }
    if (state.localDirty) { toast("有未保存修改，请先保存修改，再确认图片分镜。", true); return; }
    const button = $("#submitStage1");
    if (button.disabled) return;
    button.disabled = true;
    try {
      const data = await api("/api/stage1/confirm", {
        method: "POST",
        body: { reviewer, note: $("#stage1Note").value.trim(), confirmed: true },
      });
      try { localStorage.setItem("precut.stage1Reviewer", reviewer); } catch (err) { /* ignore */ }
      closeStage1Dialog();
      adoptState(data.state);
      renderAll();
      toast("阶段 1 图片分镜已确认，阶段 2 已解锁。现在可以手动点击「生成动态预演」；此时仍没有生成任何视频。");
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (err) {
      toast(`图片分镜确认失败：${err.message}`, true);
    } finally {
      button.disabled = false;
    }
  }

  // ── Final confirmation & polling ───────────────────────────────────
  function openConfirmDialog() {
    const data = state.data;
    if (!data || !data.storyboard) return;
    if (state.localDirty) { toast("有未保存修改。请先保存并从阶段 1 重新确认，再生成动态预演。", true); return; }
    if (!stage1Effective()) { toast("请先确认当前图片分镜（阶段 1），阶段 2 才会解锁。", true); return; }
    if (!previewIsValid()) { toast("请先在阶段 2 生成动态预演，再进行最终确认。", true); return; }
    if (isRenderingJob()) { toast("最终成片正在自动剪辑，请等待完成。"); return; }
    const summary = state.localSummary || data.storyboard.summary || {};
    const settings = data.project.settings;
    $("#confirmSummary").innerHTML = `
      <div><span>镜头数</span><strong>${summary.shot_count || 0} 个</strong></div>
      <div><span>成片预计时长</span><strong>${num(summary.total_duration).toFixed(2)} s</strong></div>
      <div><span>输出规格</span><strong>${settings.width}×${settings.height} · ${settings.fps}fps</strong></div>`;
    const warnings = (state.localWarnings || []).concat((data.storyboard && data.storyboard.warnings) || []).filter((w, i, arr) => arr.indexOf(w) === i);
    const warningsBox = $("#confirmWarnings");
    if (warnings.length) warningsBox.innerHTML = `<b>请留意当前共有 ${warnings.length} 条提示</b><ul>${warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>`;
    else warningsBox.innerHTML = "";
    try { $("#reviewerInput").value = localStorage.getItem("precut.reviewer") || ""; } catch (err) {}
    const approval = data.approval || {};
    if (approval.effective && approval.record && approval.record.reviewer && !$("#reviewerInput").value) $("#reviewerInput").value = approval.record.reviewer;
    $("#confirmNote").value = "";
    $("#confirmCheck").checked = false;
    if (typeof $("#confirmDialog").showModal === "function") $("#confirmDialog").showModal();
    else $("#confirmDialog").setAttribute("open", "");
    setTimeout(() => $("#reviewerInput").focus(), 80);
  }

  function closeConfirmDialog() {
    const dialog = $("#confirmDialog");
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  }

  async function submitConfirm() {
    const reviewer = $("#reviewerInput").value.trim();
    if (!reviewer) { toast("请填写确认人，再确认最终成片。", true); $("#reviewerInput").focus(); return; }
    if (!$("#confirmCheck").checked) { toast("请先勾选「我已审阅当前版本的动态预演…」。", true); return; }
    if (state.localDirty || !previewIsValid()) {
      toast("分镜、阶段 1 确认或动态预演已变化，不能确认旧版本。请重新生成阶段 2 动态预演。", true);
      closeConfirmDialog();
      return;
    }
    const button = $("#submitConfirm");
    if (button.disabled) return;
    button.disabled = true;
    try {
      const data = await api("/api/confirm", {
        method: "POST",
        body: { reviewer, note: $("#confirmNote").value.trim(), confirmed: true },
      });
      try { localStorage.setItem("precut.reviewer", reviewer); } catch (err) {}
      closeConfirmDialog();
      state.data.approval = data.approval;
      state.data.final_status = { status: "rendering", job_id: data.job && data.job.job_id, started_at: data.job && data.job.started_at };
      state.viewStage = null;
      renderAll();
      toast("最终确认已记录，PreCut 正在自动剪辑最终成片…");
      startPolling();
    } catch (err) {
      toast(`最终确认失败：${err.message}`, true);
    } finally {
      button.disabled = false;
    }
  }

  function stopPolling() {
    if (state.pollingTimer) { clearTimeout(state.pollingTimer); state.pollingTimer = null; }
  }

  function startPolling() {
    stopPolling();
    const tick = async () => {
      try {
        const poll = await api("/api/poll");
        if (state.data) {
          state.data.approval = poll.approval;
          state.data.final_status = poll.final_status;
          state.data.final = poll.final;
          state.data.outputs = poll.outputs;
          state.data.dirty = poll.dirty;
          state.data.latest_revision = poll.latest_revision;
          if (poll.stage1) state.data.stage1 = poll.stage1;
          if (poll.current_stage !== undefined) state.data.current_stage = poll.current_stage;
          if (poll.dirty_reason !== undefined) state.data.dirty_reason = poll.dirty_reason;
        }
        if (poll.final_status && poll.final_status.status === "rendering") {
          renderChrome();
          state.pollingTimer = setTimeout(tick, 1500);
        } else {
          const data = await api("/api/state");
          const wasDone = poll.final_status && poll.final_status.status === "done";
          const wasFailed = poll.final_status && poll.final_status.status === "failed";
          adoptState(data);
          renderAll();
          if (wasDone && data.final && data.final.ok) {
            toast("最终成片已生成并通过 FFprobe 实测验收。已定位到成片。");
            setTimeout(() => $("#finalShowcase").scrollIntoView({ behavior: "smooth", block: "start" }), 180);
          } else if (wasFailed) {
            toast(`自动剪辑失败：${(poll.final_status && poll.final_status.error) || "请查看成片验收与渲染日志。"}`, true);
          }
        }
      } catch (err) {
        if (state.data && state.data.final_status && state.data.final_status.status === "rendering") {
          state.pollingTimer = setTimeout(tick, 2500);
        }
      }
    };
    state.pollingTimer = setTimeout(tick, 900);
  }

  async function refreshStateFromServer() {
    try {
      const data = await api("/api/state");
      adoptState(data);
      renderAll();
      if (data.final_status && data.final_status.status === "rendering") startPolling();
    } catch (err) {
      toast(`刷新状态失败：${err.message}`, true);
    }
  }

  // ── Event wiring ────────────────────────────────────────────────────
  function bindEvents() {
    $("#saveBtn").addEventListener("click", () => saveEdits(true));
    $("#previewBtn").addEventListener("click", generatePreview);
    $("#previewInlineBtn").addEventListener("click", generatePreview);
    $("#confirmBtn").addEventListener("click", () => {
      const stage = shownStage();
      const auto = autoStage();
      if (isCurrentFinal()) {
        goViewStage(3);
        return;
      }
      if (stage === 1) {
        if (auto >= 2) { goViewStage(2); return; }
        if (state.localDirty) { toast("有未保存修改。请先点「保存修改」，再确认图片分镜。", true); return; }
        openStage1Dialog();
        return;
      }
      if (state.localDirty) { toast("有未保存修改。请先保存并从阶段 1 重新确认。", true); return; }
      if (stage === 2 && !previewIsValid()) {
        toast("请先在阶段 2 生成动态预演，再进行最终确认。", true);
        return;
      }
      if (isApprovedCurrent()) {
        if (isRenderingJob()) { toast("最终成片正在自动剪辑，请等待完成。"); return; }
        openConfirmDialog();
        return;
      }
      openConfirmDialog();
    });
    $("#stageRail").addEventListener("click", (event) => {
      const step = event.target.closest(".stage-step");
      if (step) goViewStage(Number(step.dataset.stage));
    });
    $("#stage1InlineConfirmBtn").addEventListener("click", () => {
      if (autoStage() >= 2) { goViewStage(2); return; }
      openStage1Dialog();
    });
    $("#stage1PrevBtn").addEventListener("click", () => {
      const index = selectedIndex();
      if (index > 0) selectShot(state.shots[index - 1].id, { scroll: false });
    });
    $("#stage1NextBtn").addEventListener("click", () => {
      const index = selectedIndex();
      if (index >= 0 && index < state.shots.length - 1) selectShot(state.shots[index + 1].id, { scroll: false });
    });
    $("#bannerAction").addEventListener("click", () => { if (typeof state.bannerAction === "function") state.bannerAction(); });
    $("#animatic").addEventListener("timeupdate", (event) => syncPlayhead(event.currentTarget.currentTime));
    $("#animatic").addEventListener("seeked", (event) => syncPlayhead(event.currentTarget.currentTime));
    $("#animatic").addEventListener("loadedmetadata", () => syncPlayhead($("#animatic").currentTime || 0));
    $("#addShotBtn").addEventListener("click", addBlankShot);
    $("#moveUpBtn").addEventListener("click", () => moveSelected(-1));
    $("#moveDownBtn").addEventListener("click", () => moveSelected(1));
    $("#duplicateBtn").addEventListener("click", duplicateSelected);
    $("#deleteBtn").addEventListener("click", deleteSelected);
    $("#rematchBtn").addEventListener("click", rematchSelected);
    $("#swapCandidateBtn").addEventListener("click", swapCandidate);
    $("#moreCandidatesBtn").addEventListener("click", () => {
      state.candidateLimit = (state.candidateLimit || 12) + 12;
      renderCandidates();
    });
    $("#focusResetBtn").addEventListener("click", () => {
      const shot = selectedShot();
      if (!shot || !beginEdit()) return;
      shot.framing = { ...(shot.framing || {}), mode: "crop", focus_x: 0.5, focus_y: 0.5 };
      afterEdit({ rerenderInspector: true });
    });
    $("#closeConfirm").addEventListener("click", closeConfirmDialog);
    $("#cancelConfirm").addEventListener("click", closeConfirmDialog);
    $("#submitConfirm").addEventListener("click", submitConfirm);
    $("#confirmDialog").addEventListener("click", (event) => { if (event.target === $("#confirmDialog")) closeConfirmDialog(); });
    $("#reviewerInput").addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); $("#confirmNote").focus(); } });
    $("#closeStage1").addEventListener("click", closeStage1Dialog);
    $("#cancelStage1").addEventListener("click", closeStage1Dialog);
    $("#submitStage1").addEventListener("click", submitStage1Confirm);
    $("#stage1Dialog").addEventListener("click", (event) => { if (event.target === $("#stage1Dialog")) closeStage1Dialog(); });
    $("#stage1Reviewer").addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); $("#stage1Note").focus(); } });

    $("#shotList").addEventListener("click", (event) => {
      const actionBtn = event.target.closest("[data-action]");
      if (actionBtn) {
        event.stopPropagation();
        const action = actionBtn.dataset.action;
        if (action === "swap") {
          selectShot(actionBtn.dataset.id, { seek: true, scroll: true });
          swapCandidate();
          return;
        }
        moveShot(actionBtn.dataset.id, action === "move-up" ? -1 : 1);
        return;
      }
      const card = event.target.closest(".shot-card");
      if (card) selectShot(card.dataset.id, { seek: true, scroll: true });
    });
    $("#shotList").addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      if (event.target.closest("button")) return;
      const card = event.target.closest(".shot-card");
      if (card) { event.preventDefault(); selectShot(card.dataset.id, { seek: true, scroll: true }); }
    });
    $("#timeline").addEventListener("click", (event) => {
      const block = event.target.closest(".tl-block");
      if (block) selectShot(block.dataset.id, { seek: true });
    });

    // Editing fields
    $("#editHeading").addEventListener("input", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) { event.target.value = shot.heading || ""; return; }
      shot.heading = event.target.value;
      afterEdit();
    });
    $("#editText").addEventListener("input", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) { event.target.value = shot.text || ""; return; }
      const previous = shot.text || "";
      shot.text = event.target.value;
      if (!shot.narration || shot.narration === previous) shot.narration = shot.text;
      delete state.rematch[shot.id];
      afterEdit();
    });
    $("#editKeywords").addEventListener("input", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) { event.target.value = (shot.keywords || []).join(", "); return; }
      shot.keywords = splitKeywords(event.target.value);
      delete state.rematch[shot.id];
      afterEdit();
    });
    $("#editTarget").addEventListener("input", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) return;
      const value = Number(event.target.value);
      if (!Number.isFinite(value) || value <= 0) return;
      shot.target_duration = Math.max(0.2, Math.min(300, value));
      delete state.rematch[shot.id];
      afterEdit();
    });
    $("#editTarget").addEventListener("change", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      const value = Math.max(0.2, Math.min(300, num(event.target.value, 3)));
      shot.target_duration = value;
      event.target.value = value;
      if (state.localDirty) afterEdit();
    });
    $("#editSpeed").addEventListener("input", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) return;
      const value = Number(event.target.value);
      if (!Number.isFinite(value) || value <= 0) return;
      shot.speed = Math.max(0.5, Math.min(2, value));
      afterEdit();
    });
    $("#editSpeed").addEventListener("change", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      const value = Math.max(0.5, Math.min(2, num(event.target.value, 1)));
      shot.speed = value;
      event.target.value = value;
      if (state.localDirty) afterEdit();
    });
    $("#editSource").addEventListener("change", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) { event.target.value = shot.source_id; return; }
      const clip = libraryMap().get(event.target.value);
      if (!clip) { toast("找不到所选素材。", true); event.target.value = shot.source_id; return; }
      const action = ((state.data.actions && state.data.actions.actions) || []).find((item) => item.source_id === clip.id);
      shot.source_id = clip.id;
      if (action) {
        shot.action_id = action.id;
        shot.action_still = action.still;
        shot.source_in = num(action.cut_in, 0);
        shot.source_out = num(action.cut_out, shot.source_in + 0.05);
        shot.match = { score: 0, reasons: [`手动更换素材 · 使用动作 ${action.id} 的剪辑点`], origin: "manual", action_id: action.id, alternatives: [] };
        shot.thumb_url = action.still_url || `/actions/still/${action.id}`;
      } else {
        const target = Math.min(num(shot.target_duration, 3) * num(shot.speed, 1), num(clip.duration));
        shot.action_id = null;
        shot.action_still = null;
        shot.source_in = 0;
        shot.source_out = Math.max(0.05, round6(target));
        shot.match = { score: 0, reasons: ["手动更换素材，请核对画面"], origin: "manual", alternatives: [] };
        shot.thumb_url = `/media/thumb/${clip.id}`;
      }
      delete state.rematch[shot.id];
      afterEdit({ rerenderInspector: true });
    });
    const onRangeChange = () => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) return;
      const duration = num(shot.clip_duration, 0) || num(shot.source_out, 1);
      let sourceIn = num($("#editIn").value, shot.source_in);
      let sourceOut = num($("#editOut").value, shot.source_out);
      sourceIn = Math.max(0, Math.min(sourceIn, Math.max(0, duration - 0.05)));
      sourceOut = Math.max(0.05, Math.min(sourceOut, duration));
      if (sourceOut <= sourceIn) {
        if (sourceIn >= duration - 0.05) sourceIn = Math.max(0, duration - 0.05);
        sourceOut = Math.min(duration, sourceIn + 0.05);
      }
      shot.source_in = round6(sourceIn);
      shot.source_out = round6(sourceOut);
      afterEdit({ rerenderInspector: true });
    };
    $("#editIn").addEventListener("change", onRangeChange);
    $("#editOut").addEventListener("change", onRangeChange);
    $("#editFraming").addEventListener("change", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) return;
      shot.framing = { ...(shot.framing || { focus_x: 0.5, focus_y: 0.5 }), mode: event.target.value };
      afterEdit();
    });
    $("#editAudio").addEventListener("change", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) { event.target.checked = !!shot.audio; return; }
      shot.audio = !!event.target.checked;
      afterEdit();
    });
    $("#editFx").addEventListener("input", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) return;
      shot.framing = { ...(shot.framing || { mode: "crop" }), focus_x: num(event.target.value, 50) / 100 };
      afterEdit();
      $("#fxValue").textContent = `${event.target.value}%`;
    });
    $("#editFy").addEventListener("input", (event) => {
      const shot = selectedShot();
      if (!shot) return;
      if (!beginEdit()) return;
      shot.framing = { ...(shot.framing || { mode: "crop" }), focus_y: num(event.target.value, 50) / 100 };
      afterEdit();
      $("#fyValue").textContent = `${event.target.value}%`;
    });
    $("#candidateList").addEventListener("click", (event) => {
      const button = event.target.closest("[data-candidate-index]");
      if (!button) return;
      const index = Number(button.dataset.candidateIndex);
      const cand = state.currentCandidates[index];
      if (cand) applyCandidate(cand);
    });
    $("#actionOrigin").addEventListener("click", (event) => {
      const button = event.target.closest("[data-restore-action]");
      if (button) restoreActionCut(button.dataset.restoreAction);
    });

    // Action bank
    $("#actionSearch").addEventListener("input", (event) => { state.actionQuery = event.target.value; renderActionBank(); });
    $("#actionBankGrid").addEventListener("click", (event) => {
      const button = event.target.closest("[data-use-action]");
      if (button) useAction(button.dataset.useAction);
    });

    // Library
    $("#librarySearch").addEventListener("input", (event) => { state.libQuery = event.target.value; renderLibrary(); });
    $("#libraryTags").addEventListener("click", (event) => {
      const button = event.target.closest("[data-tag]");
      if (!button) return;
      state.libTag = button.dataset.tag || null;
      renderLibrary();
    });
    $("#libraryGrid").addEventListener("click", (event) => {
      const button = event.target.closest("[data-add-clip]");
      if (button) addShotFromClip(button.dataset.addClip);
    });

    // Keyboard shortcuts
    window.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        saveEdits(true);
      }
    });
    window.addEventListener("beforeunload", (event) => {
      if (state.localDirty) { event.preventDefault(); event.returnValue = ""; }
    });
  }

  async function init() {
    bindEvents();
    try {
      const hub = new URLSearchParams(window.location.search).get("hub");
      if (hub && /^http:\/\/(127\.0\.0\.1|localhost):\d+\/?$/.test(hub)) {
        const link = $("#hubLink");
        link.href = hub;
        link.hidden = false;
      }
    } catch (err) { /* ignore malformed query */ }
    try {
      const data = await api("/api/state");
      adoptState(data);
      renderAll();
      if (data.final_status && data.final_status.status === "rendering") startPolling();
    } catch (err) {
      document.body.insertAdjacentHTML("afterbegin", `<div style="padding:18px 24px;background:#702b20;color:#ffece2;font-size:13px">PreCut 检阅台初始化失败：${esc(err.message)}</div>`);
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
