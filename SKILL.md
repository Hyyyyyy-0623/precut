---
name: precut
description: "PreCut 预剪台：当用户提供文字脚本和视频素材文件夹，要求自己选择素材文件夹、把每个素材拆成动作并留存静帧和剪辑点、按动作做高把握图片分镜、再分阶段制作时使用。阶段 1 拆解动作→动作级匹配→仅图片分镜预剪本（不渲染视频/不成片），确认图片分镜后解锁阶段 2 动态预演，最终确认后才自动剪辑成片。内置自选文件夹的本地项目入口、动作库、素材标注、检阅台、确认门禁、FFmpeg 成片与实测验收。"
---

# PreCut 预剪台：先选文件夹 → 图片分镜本 → 动态预演 → 最终确认 → 自动成片

> **BETA 开发版（v1.2.1-beta.1）**：这是供测试和反馈的开发预览版，功能、参数、数据结构与匹配结果仍可能变化；请把它当作可复核的辅助工具，不要当作稳定生产流程或让未核对的结果直接进入成片。

PreCut 把「文字脚本」「素材文件夹」接成**三阶段**流程，默认**不跳过阶段、不直接预剪成片**：

| 阶段 | 产物 | 什么时候允许 |
|---|---|---|
| **阶段 1 · 动作拆解 + 动作级匹配 + 图片分镜预剪本** | `actions/action_bank.json/.html/.csv`、`actions/A####/{still,start,end,strip}.jpg`（每动作静帧+剪辑点）、`storyboard/storyboard.html`、`storyboard/image-storyboard.png`、CSV/MD/SRT、逐镜 `review/thumbs/S###.jpg` | `match` 后立刻可看；**只有图片和文字，不渲染 MP4、不生成动态预演或成片** |
| **阶段 2 · 动态预演（animatic）** | `review/animatic.mp4`、`review/review_manifest.json`、`review/poster.jpg` | 必须等用户明确确认阶段 1 图片分镜；由用户/Agent 单独触发 `render-preview` 或界面的「生成动态预演」 |
| **阶段 3 · 最终确认 + 自动成片** | `final/PreCut_final_*.mp4`、`verification.json`、`final_report.md`、`job_status.json` | 必须等用户审阅当前动态预演并**最终确认**；确认后由检阅台自动成片，或 CLI `approve` 后 `export-final` |

用户说「做个预剪分镜」「从文件夹检索素材，先出图片分镜本」「分阶段做，确认后再出片」等时使用本 skill。

## 0. 硬性规则

1. **只剪用户授权素材。** 不拿 `examples/`、`projects/precut-demo/` 的合成演示冒充用户素材/成片。演示只用于验证工具。
2. **阶段 1 只出图片，不是成片。** 用户只给了文件夹+文字脚本并要求「先检索素材、做分镜预剪本（仅图片）」时，到 `match` + 图片分镜本交付为止。**不要**主动运行 `render-preview`、`export-final`，也不要声称生成了视频。阶段 1 不得存在本次生成的 `review/animatic.mp4`、`review_manifest.json` 或 `final/*.mp4`。
3. **必须用户确认阶段 1 才能解锁视频。** `render-preview` / `render_preview_mp4` 在阶段 1 未确认时会直接拒绝。不能伪造 `stage1_approval.json`。只有用户看过图片分镜并明确说「图片分镜可以 / 进入下一阶段 / 确认图片分镜」，或在检阅台亲自点击阶段 1 确认，才可调用 `approve-stage1` 或点击确认按钮。确认阶段 1 **只解锁阶段 2，不自动生成任何视频**。
4. **最终成片必须最终确认。** 只有用户看过当前 `review/animatic.mp4`（或亲自在检阅台）确认当前版本，才可以 `approve` / 点「最终确认」。不能替用户伪造审阅人。`export-final` 只接受当前版本有效的 approved 回执；阶段 1、动态预演或分镜变化后旧确认自动失效。
5. **自动检索不等于看懂了画面；动作级标注是匹配质量的关键。** 先 `actions` 拆解动作 → 逐张读 `actions/A####/strip.jpg`（START/PEAK/END 对照条）与 `action_bank.html` → 写客观的逐动作 `annotations.json`（每个动作单独 `start/end/description/tags`）→ `annotate` → `actions`/`match`。未标注的自动提议边界只有亮度和运动等物理属性，不能声称按语义匹配。入口页「更多设置」可上传同样结构的动作级标注 JSON。不要凭文件名或 `materials/sheet_01.jpg` 编造人物、地点、动作、关系。
6. **时长与低把握如实报告。** 所选动作短于标的会标 `short_clip`/`shortfall`；长于标的超过 10% 会标 `long_clip`/`overage`；匹配分 <12 标 `weak_match`。新版匹配以动作 `cut_in/cut_out` 为完整切点，自动时长排序用 `rank_score` 的时长惩罚，但保留完整动作，不擅自裁短；用户可在检阅台微调或调倍速。不能悄悄把不相关画面说成高置信匹配，也不要绕过目标时长限制造假。
7. **第三方素材先核实许可。** 在线检索/下载不等于获得授权。保留 `downloads/attributions.json`，提醒用户核对来源、作者、许可、肖像/隐私限制；没有 `PEXELS_API_KEY` 不要声称 Pexels 可用。
8. **只在本机、只写工作目录。** `app` 与 `serve` 仅允许回环地址。目录选择器只服务本机回环，能读取的也只是用户本机文件夹列表；不要把端口暴露到局域网。
9. **成片只认实测。** 交付前看 `final/verification.json` 的 `ok:true` 并写实际值；不要只靠退出码或文件名。默认/init 设定的宽高、fps、码率贯穿验收。
10. **不要绕开预检或手工改哈希门禁文件。** 修改走检阅台/ `precut` 命令；`storyboard/history/` 是保存历史，不能用来回滚门禁状态。

## 1. 入口与启动

本 skill 目录记作 `$SKILL`，启动脚本是 `scripts\precut.ps1`（或 `scripts\precut.cmd`）。脚本会自动找 DSH 自带 Python、PATH Python、邻近 CutReady 的 FFmpeg；独立环境设 `PRECUT_PYTHON`、`PRECUT_FFMPEG`、`PRECUT_FFPROBE`。

```powershell
& "$SKILL\scripts\precut.ps1" doctor
```

### 用户自己选择素材文件夹的入口（首选）

当用户希望「自己选文件夹」「可视化入口」「先只做图片分镜」时，启动项目入口：

```powershell
& "$SKILL\scripts\precut.ps1" app --projects-dir "D:\PreCut Projects" --port 8765 --open
```

也可直接运行 `scripts\precut-app.cmd`（或 `.ps1`）：默认 `Documents\PreCut Projects`、端口 8765、自动打开浏览器。

- 在浏览器打开 `http://127.0.0.1:8765/`；把地址给用户。
- 入口左侧有「选择素材文件夹 → 浏览文件夹…」：这是**本机 http 文件系统浏览器**，显示主目录/文稿/桌面/下载/项目目录与盘符，可进入子文件夹或直接粘贴路径，点「选用此文件夹」。按钮 `浏览文件夹…` 是主入口；服务只绑定 `127.0.0.1`。
- 在同一页可粘贴文字脚本，或切到「导入 .txt / .md」上传脚本；可填写项目名、选择成片画幅/帧率/码率（这些设置仅用于阶段 2/3）；高级里可上传可选的**动作级视觉标注 JSON**（`annotate --file` 同结构，`segments` 中每条=一个动作和它的静帧/剪辑点描述）。
- 点「开始检索素材」= 自动创建项目 → 扫描该文件夹视频 → 抽帧/生成接触表 → **把每个素材拆成动作并留存 start/peak/end 静帧与 cut_in/cut_out** → 按脚本匹配动作 → **只生成阶段 1 图片分镜本** → 自动跳转到该项目的阶段 1 检阅台。**这一步不调用视频渲染器。**
- 入口页下方显示最近项目（阶段标签、镜头数、**动作数**、素材数、缩略图），点击「打开项目」继续。跳转后的检阅台底部有「← 项目入口」返回。
- 扫描/拆动作期间，最近项目会显示**进度条 + 「正在准备…」**（按钮禁用），每 2 秒自动刷新；完成后才出现可点击的「打开项目 →」。`build_state:"incomplete"` 的未完成项目显示「尚未就绪」而不是可点击；不要把它当成可用历史项目，也不要反复点击报错。
- 项目默认保存在用户 `Documents\PreCut Projects`（可按用户给的目录用 `--projects-dir`）；不会上传素材。只支持本机目录。`precut app` 启动后保持后台进程运行。
- 也可在 CLI 走同流程：`init` → `scan` → `annotate` → `actions` → `script` → `match` → `serve`（阶段 1 检阅），不经过入口页。

下文 `$P` 是项目目录，`$SRC` 是素材文件夹，`$S` 是脚本文件。

## 2. 标准流程（三阶段）

### 阶段 1A · 建项与素材检索

**入口方式**：用户在上面的入口页选择文件夹与脚本后，项目已经建好并到了阶段 1 检阅台；跳到阶段 1B/1C。

**CLI 方式**：

```powershell
& "$SKILL\scripts\precut.ps1" init --project $P --source $SRC --name "项目名" `
  --aspect 16:9 --fps 30 --bitrate 8000
# 或稍后：scan --project $P --source $SRC  （--no-recursive 只扫当前层）
```

`--aspect` = `16:9`(默认 1920×1080) / `9:16`(1080×1920) / `1:1`(1080×1080) / `4:5`(1080×1350) / `4:3`(1440×1080)；可 `--width/--height` 覆盖（≥160 的偶数）。init 之后不要私自改规格。扫描产物：`library.json`、`materials/M###/thumb.jpg`、`materials/M###/sheet_01.jpg`（6 帧带时间码）、原始帧 JPG。

#### 本地素材检索与标注

```powershell
& "$SKILL\scripts\precut.ps1" search --project $P --query "雨夜 霓虹 雨伞" --target-duration 2.5
```

先产出动作库（未标注时只是自动提议边界，见下节）：

```powershell
& "$SKILL\scripts\precut.ps1" actions --project $P
```

逐张读 `actions/A####/strip.jpg`（START/PEAK/END 对照条）和 `actions/action_bank.html`，把客观可见的动作/画面写成**逐动作** `annotations.json`：

```json
{
  "clips": [
    {
      "filename": "rain_corner.mp4",
      "title": "雨夜街角",
      "description": "雨夜街口，霓虹与雨伞倒影，行人走过。",
      "tags": ["雨夜", "霓虹", "雨伞", "倒影"],
      "segments": [
        {"start": 0.0, "end": 2.5, "description": "雨伞走过霓虹橱窗，积水倒影", "tags": ["雨夜", "雨伞", "霓虹", "倒影"]},
        {"start": 2.5, "end": 6.0, "description": "黄伞走近，雨滴在水洼泛起涟漪", "tags": ["雨伞移动", "涟漪"]}
      ]
    }
  ]
}
```

```powershell
& "$SKILL\scripts\precut.ps1" annotate --project $P --file "$P\annotations.json"
& "$SKILL\scripts\precut.ps1" actions --project $P
& "$SKILL\scripts\precut.ps1" search --project $P --query "黄伞走近 涟漪" --target-duration 3.0
```

`segments` 每条就是一个动作，可直接用原来的 `start/end` 字段（无需改名）：必须 `0≤start<end≤素材时长`、同素材不重叠；可选 `keyframe_time`（动作内）指定 still 时刻；`description/tags` 写这个动作的具体可见内容。已标注的边界会精确成为 `cut_in/cut_out`；未标注片段的边界不会被采用为标注边界。可只标关键动作，不要求整条全覆盖；可另用素材级 `title/tags/description` 作弱上下文，但**逐动作注释**才是选对动作的关键。入口页上传标注会在建项时先合并再拆动作。**不要跳过看图编造视觉标签；如果没读图/没标注，不要声称语义匹配准确。**

拆解后的每条动作（`A####`）有 `cut_in/cut_out`、`keyframe_time`、`actions/A####/still.jpg`（阶段 1 用的峰值静帧）、`start.jpg`/`end.jpg`/`strip.jpg`（三帧对照条，start/end 抽帧失败会回退 still）、`annotation_tags`+`auto_tags`、`motion`（mean/peak/level/relative）、`visual`（brightness/warmth/saturation/dominant_colors）和 `label_status`。`cut_source:"annotated_boundaries"` 是标注边界；`"auto_motion_scene"` 是自动提议（镜头硬切 + 显著运动谷值 + 切点前后静帧视觉差异校验，默认 `min_action` 1.5s / `max_action` 10s / `analysis_fps` 8 / `min_visual_diff` 0.10，相邻静帧过近的自动动作会合并，细小动作变化不切分），`"fallback_whole_clip"` 是分析失败时整条待确认动作。自动提议**不懂动作语义**，`auto_tags` 只有亮度/色温/主色/运动；需逐张 `strip.jpg` 读图补标注。入口页或 `actions` 不会调用视频渲染器；阶段 1 无 animatic/无成片。

#### 在线检索（可选，用户允许联网时）

```powershell
& "$SKILL\scripts\precut.ps1" search-online --project $P --query "ocean waves" --provider archive --limit 5
& "$SKILL\scripts\precut.ps1" search-online --project $P --from-script --provider archive --limit 3 --download 1
& "$SKILL\scripts\precut.ps1" add-url --project $P --url "https://example.com/clip.mp4" --title "素材标题" --description "画面描述" --tags "城市,清晨" --page-url "https://..." --license-name "CC BY 4.0"
```

`archive` / `wikimedia` 无需 key；`pexels` 需 `PEXELS_API_KEY`。只支持 http/https 视频直链（不支持登录/DRM/流媒体抓取）。网络或第三方接口可能失败，要如实报错，不假装下载完成；下载文件在 `downloads/`，来源/作者/许可写入 `downloads/attributions.json`，交付时提醒核对。

### 阶段 1B · 脚本拆镜 → 图片分镜预剪本（仅图片）

```powershell
& "$SKILL\scripts\precut.ps1" script --project $P --file $S
# 或 --text "……"；没有显式镜头时可 --default-duration 4 / --split-mode paragraph|sentence|line
& "$SKILL\scripts\precut.ps1" match --project $P
```

脚本支持：
- 结构化：`## S01 | 场景标题 | 3.0s | 关键词：城市, 日出`（`|`/`｜` 均可；`## 镜头1 ...`、`镜头1：正文`、`S01 正文`、`01 | 标题` 也行）；正文为该镜内容；
- 有分镜号时**自动去重**：同一分镜号重复出现会合并正文、不同分镜号正文重复会丢弃，不会产出内容重复的镜头；正文首行重复的分镜号或标题回显也会剥离；
- 无标题普通文字：auto 按段落/行/句末标点充分拆镜（多行段落不再被合并成一镜），一行一句按行；`--split-mode` 强制；正文里 `[3s]`/`（约3秒）`/`时长：3s`/`00:00–00:03` 可作显式时长；
- 未写时长时用 `--default-duration` 或按可见字数/4.2 字每秒估算（2–8s）；关键词未写时用视觉词表+词段自动提取。

`match` 完成：**只写** `storyboard.json`、`review/thumbs/S###.jpg` 和 `write_storyboard_documents` 的 `storyboard.html`/`image-storyboard.png`/CSV/MD/SRT；**绝不**调用 `render-preview` 或任何 FFmpeg 成片链。匹配以**动作库里的动作单元 `A####`** 为候选（`ensure_action_bank` 会自动确保最新；旧 `rank_candidates` 只留兼容）：`score` 来自动作标签/描述/素材标签/标题的显式关键词、文案词段覆盖、动作描述、双语主题词群（`QUERY_GROUPS`，13 组）与画面属性（亮度、暖度、饱和度、主色、运动）匹配；排序 `rank_score` 另扣时长偏差与已用动作/素材复用惩罚。每个镜头记住 `action_id`、`source_in=cut_in`、`source_out=cut_out`；`extract_shot_thumbs` 使用动作 `still.jpg`（手动改切点后才重抽帧）。低把握 `weak_match`、短片 `short_clip/shortfall`、长于标的 `long_clip/overage` 都如实进 `flags`/`summary`/`warnings`（`summary.long_count`）。每镜默认保存最多 **24 个** 备选动作（`match.alternatives`），动作库少于镜头数时自适应降低复用惩罚以优先语义相关；`match` 会输出每镜 `action_id`、源入出点、分数、reasons；详细分解见候选的 `score_details`。**不要为了拿高分而虚构标注/改门禁。**

**阶段 1 的唯一交付就是图片分镜本**：
- `storyboard/image-storyboard.png` — 一页图片分镜总览（镜头图、标题、文案、源时间、匹配分），无视频/音频/成片；
- `storyboard/storyboard.html` — 可读可打印的图文分镜本；
- `storyboard/storyboard.json` / CSV / MD / SRT 供继续编辑/交换；`review/thumbs/S###.jpg` 为逐镜单帧。
- **动作库**（阶段 1 同样交付）：`actions/action_bank.html`、`action_bank.json`、`action_bank.csv`、`actions/A####/{still,start,end,strip}.jpg`；每条动作的 `cut_in/cut_out` 就是备用剪辑点。`storyboard.html/image-storyboard.png/CSV/MD` 带动作号。
- 此时不存在 `review/animatic.mp4`、`review_manifest.json` 或 `final/*.mp4`（现有目录可能为空）。如果用户只要阶段 1，就在这里停止并交付，不要继续。

### 阶段 1C · 可编辑检阅台（仅图片视图）

```powershell
& "$SKILL\scripts\precut.ps1" serve --project $P --port 8765
# 或从 precut app 入口的最近项目/自动跳转进入
```

检阅台顶部有三阶段步骤条。**当前在阶段 1 时**：
- 主面板是「图片分镜预剪本」：大图、当前镜标题、文案、动作号/源素材/入出点/倍速/匹配分、上一镜/下一镜、图片分镜本 HTML / PNG 打开链接；**没有视频播放器、没有生成视频按钮**；
- 下方「动作库」区显示每个 `A####` 的静帧、`cut_in–cut_out`、时长、描述/标签、关键帧与边界来源；可搜索；点「三帧对照 ↗」看 START/PEAK/END；点「**用此动作**」把选中镜头替换为此动作的完整剪辑点（`action_id`、`source_in/out` 同步，缩略图回该动作 still）；Inspector 显示「来源动作 A#### · cut_in–cut_out · 关键帧」，手动微调过切点时可点「恢复动作切点」。
- 可改标题/文案/关键词/目标时长、选素材下拉（若该素材有动作，会默认使用它的首个动作切点）、源入点/出点、0.5×–2× 倍速、crop/`blur_pad` 构图、焦点 X/Y、逐段原声；增删、复制、上下移、素材库「＋新镜头」（默认用该素材首个动作）、按当前文案重新匹配（`/api/rematch` 传 `used_action_ids`/`used_clip_ids`，一次返回最多 100 个候选）、候选一键换用；
- **更换镜头**：Inspector 候选区有「换一个 ↻」循环切换下一候选、「显示更多候选」逐步展开，候选条目按钮为「更换」；分镜卡片右上 `↻` 可直接更换该镜；动作库「用此动作」也可随时指定动作；
- 「保存修改」写 `storyboard.json`、递增 revision、更新缩略图/分镜本/PNG；如之前已确认过阶段 1，则确认自动失效（`stage1_approval.json` 哈希不匹配 → `stale`），阶段 2 重新锁定；
- 素材库搜索/标签筛选、查看接触表；顶部「最终确认」按钮在阶段 1 实为「确认图片分镜 →」。

### 阶段 1D · 用户确认图片分镜（解锁阶段 2，仍不生成视频）

**用户必须在检阅台看过当前图片分镜后**：
- 用户在检阅台点「确认图片分镜 →」（或页面横幅里同名按钮）→ 弹窗要求填确认人、勾选确认框 → 写 `stage1_approval.json`；**不渲染任何东西**。随后进入阶段 2 的「待生成动态预演」视图。
- 或用户在对话里明确说「图片分镜确认/通过」→ 运行：

```powershell
& "$SKILL\scripts\precut.ps1" approve-stage1 --project $P --reviewer "用户称呼" --note "用户确认范围"
```

阶段 1 未确认时，`serve` 的阶段 2/3 按钮被锁定；`render-preview` 会报错；`export-final` 也被最终确认门禁拒绝。`stage1_approval.json` 记录 `stage/image_storyboard/decision/reviewer/note/decided_at/storyboard_sha256/storyboard_revision/output_kind:"images_only"`；任何 `storyboard.json` 变更会让它 stale，必须重新确认图片分镜。

### 阶段 2 · 动态预演（animatic）

**仅在用户确认阶段 1 之后**，且由用户/Agent 明确触发：

```powershell
& "$SKILL\scripts\precut.ps1" render-preview --project $P
# 或用户点检阅台阶段 2 的「生成动态预演」
```

- 生成 `review/animatic.mp4`（低码率、侧长 960、保持成片画幅/fps）、`review/poster.jpg`、`review/review_manifest.json`（包含 `storyboard_sha256`、`stage1_sha256`、`preview_sha256` 等）。这是「动态预演」，**仍不是最终成片**；`final/` 仍为空。
- 阶段 2 检阅台显示视频预览与三阶段步骤条；**编辑仍可用，但任何保存会使阶段 1 失效并自动退回阶段 1 视图**，需要重新确认图片分镜、再次生成动态预演。阶段 2 步骤条当前为「动态预演 · 审阅节奏」；在有效预演且未最终确认前，右上按钮是「最终确认」，视频下方/横幅提示「最终确认后才会自动剪辑成片」。
- 各阶段 `dirty` 语义：阶段 2 有预演且指纹一致才是 `dirty:false`；只有阶段 1 已确认、预演还没生成时是「待生成动态预演」而不是「已过期」。

### 阶段 3 · 最终确认 → 自动剪辑成片

**只有用户看过当前动态预演并明确最终确认**才继续：
1. 用户在检阅台点「最终确认」→ 填确认人/备注/勾选「我已审阅当前版本的动态预演，确认按此分镜生成最终成片」→ `/api/confirm` 写 `approval.json`（绑定 `storyboard_sha256`、`preview_sha256`、`manifest_sha256`、`stage1_sha256`）并**自动在后台渲染成片**；页面轮询并定位到成片，显示 16 项验收。
2. 或对话里用户明确说「最终确认/可以出片」：

```powershell
& "$SKILL\scripts\precut.ps1" approve --project $P --reviewer "用户指定审阅人" --note "用户原话/范围"
& "$SKILL\scripts\precut.ps1" export-final --project $P
& "$SKILL\scripts\precut.ps1" verify-final --project $P
& "$SKILL\scripts\precut.ps1" status --project $P
```

产物：
- `final/PreCut_final_<W>x<H>_<fps>fps_<bitrate>k.mp4` — H.264 High / yuv420p / 设定 fps CFR / 目标码率 CBR（实测允许 ±8%）/ AAC 48kHz 双声道 / MP4 faststart；硬切、逐段原声或静音替代；
- `final/verification.json`（16 项 checks；`ok:true` 才算通过）、`final_report.md`、`job_status.json`、`logs/render_final.log`、`logs/final_filter.txt`。
- 阶段 3 检阅台隐藏预剪卡，展示成片、实测统计、逐项验收、确认人、SHA-256；步骤条 03 高亮为已验收。仍可点步骤 1/2 回看（不重新渲染）。
- 用户想退回：`reject --project $P --reviewer ... --note "意见"`（或检阅台退回）；修改后再由阶段 1 重新确认/阶段 2 生成/最终确认。任何变更都会让旧确认过期。
- 导出失败：查 `logs/render_final.log` 与 `final/verification.json`；批准在 EDL 未变时仍有效，可重跑 `export-final`。不要把预览/验证失败的成片称已通过。

## 3. 项目文件速查

| 文件 | 说明 |
|---|---|
| `project.json` | 名称、素材源、输出 settings、revision |
| `library.json` | 素材元数据、`materials/…/thumb.jpg`/`sheet_01.jpg`、tags、segments、contact_sheet |
| `script_original.md` / `script.json` | 脚本原文 / 逐镜解析 |
| `actions/action_bank.json/.html/.csv` | 动作库：每条动作的剪辑点 `cut_in/cut_out`、关键帧时刻、描述/标签、运动/亮度/色温/主色、静帧路径 |
| `actions/A####/{still,start,end,strip}.jpg` | 每动作峰值/起点/终点静帧与 START/PEAK/END 三帧对照条（阶段 1 用 still 作镜头图） |
| `storyboard/storyboard.json` | 唯一可编辑分镜（镜头、`action_id/action_still`、入出点、倍速、构图、match、summary、long_count） |
| `storyboard/storyboard.html` | 可打印的图文分镜本（阶段 1 交付；带 action_id） |
| `storyboard/image-storyboard.png` | 仅图片的分镜预剪本总览（阶段 1 交付） |
| `storyboard/storyboard.csv/.md/.srt` | 表格/文本/字幕导出 |
| `storyboard/history/storyboard-rNNNN.json` | 手动保存前版本（≤40 份） |
| `review/thumbs/S###.jpg` | 每镜缩略图：未改切点时=该动作 `still.jpg`；手动改切点后重抽帧 |
| `stage1_approval.json`、`review/stage1_decision.json` | 阶段 1 图片分镜确认回执（只解锁阶段 2） |
| `review/animatic.mp4`, `poster.jpg` | 阶段 2 动态预演及其封面（阶段 1 确认后才存在） |
| `review/review_manifest.json` | 阶段 2 清单：storyboard/stage1/preview 哈希、预览规格 |
| `approval.json`、`review/decision.json` | 阶段 2 最终确认回执（只对当前版本与 stage1 生效） |
| `final/…mp4`, `verification.json`, `final_report.md`, `job_status.json` | 阶段 3 成片与实测验收 |
| `logs/render_preview.log`, `render_final.log`, `preview_filter.txt`, `final_filter.txt` | 渲染排错 |
| `downloads/attributions.json` | 在线素材来源/许可（如有） |

字段细节见 `docs/SCHEMAS.md`；`precut status --project $P` 输出机器可读摘要（含 `stage1`、`current_stage`）。`storyboard` 中 `revision` 每次手动保存+1；`storyboard_sha256` 变了，阶段 1 确认、动态预演、最终确认全部按顺序失效。

## 4. 常见问题与边界

- **用户要的是图片分镜不是成片**：停在阶段 1。确认阶段 1 也仍只是解锁，不要顺手 `render-preview`；必须等用户再要求/点击「生成动态预演」。用户说「进入下一阶段」才算阶段 1 确认；不要把 stage 1 确认翻成最终成片确认。
- **找不到 FFmpeg/脚本入口**：先 `precut doctor`；独立环境设 `PRECUT_PYTHON`/`PRECUT_FFMPEG`/`PRECUT_FFPROBE`。
- **入口页端口占用**：换 `--port`；把实际地址给用户。服务只绑定本机回环；不能设局域网 host。浏览器文件选择器只能浏览本机文件系统。
- **历史项目打不开 / 报「尚未生成分镜，请先运行 precut match」**：先刷新入口看该项目是否仍「正在准备…」（大量 4K 素材的扫描/拆动作可能需要几分钟）；等进度完成、按钮出现「打开项目 →」再点。若显示「准备未完成 · 暂无图片分镜」则是构建被中断：保持入口运行，重新 `precut match --project <项目>`（缺脚本先补 `precut script`）或重新从入口建项；不要手工写空 storyboard 来绕过。`summary.can_open` 只在 `storyboard/storyboard.json` 存在时为 true。
- **`render-preview` 报阶段 1 未确认**：这是门禁，不是 bug。先让用户看图片分镜确认，或 `approve-stage1 --project ... --reviewer ...`。若显示 stage1 `stale`，说明图片分镜保存后有修改，需要重新确认。
- **匹配很低 / warnings**：先看是不是 `label_status:"unlabeled"`。读该动作的 `actions/A####/strip.jpg` 补**逐动作** `description/tags`（不是只写素材标题），`annotate` 后重建/`match`；或在入口页上传动作级标注 JSON。还可调脚本关键词/目标时长，或检阅台用「用此动作」直接选完整切点。不要用文件名猜图。`weak_match` 是 score<12；`short_clip`/`long_clip` 是相对标的的长度提示，不等于动作不能用。
- **动作拆分太粗/太碎**：自动提议是镜头硬切+显著运动谷值，且切点必须通过 `min_visual_diff` 视觉差异校验（默认 `min_action` 1.5s / `max_action` 10s / 分析 8fps / `min_visual_diff` 0.10，越大切得越少）。用 `actions --min-action ... --max-action ... --analysis-fps ... --min-visual-diff ...` 调灵敏度，或直接给该素材写精确 `segments` 边界（标注边界始终保留、不合并）；动作库 UI 可按需用「恢复动作切点」。无标注时 `auto_tags` 只有物理属性，不是语义。
- **候选太少/想换镜头**：自动匹配每镜保留最多 24 个备选，Inspector「换一个 ↻」/「更换」与分镜卡片 `↻` 可一键换用；「按当前文案重新匹配素材」最多返回 100 个候选，动作库「用此动作」可指定任意动作。
- **动态预演放不出/页面状态异常**：看 `logs/render_preview.log`、`preview_filter.txt` 与 `review/review_manifest.json`；若修改后网页回到阶段 1，是预期。
- **最终确认按钮不可用**：`status --project` 看 `stage1.status`、`dirty`、`approval.status`。阶段 1 未确认→先确认；阶段 2 未生成→先生成动态预演；已改动→重新确认阶段 1；`rejected`→按意见改。
- **成片码率验收失败**：看 `verification.json` 的 actual/required；不要伪造报告。调输出设置需重建项目或与用户确认新规格，然后重新走三阶段。
- **在线检索失败**：网络/第三方不可控时如实说；改用 `add-url`（合法直链）或本地素材。`wikimedia` 检索可能返回 0；`archive` 可能网络失败；`pexels` 无 Key 会报错。
- **不做的事**：图片/纯音频/流媒体/DRM 抓取，转场特效、花字、烧录字幕、TTS、BGM 混音、口型同步、AI 视频生成。只导出 SRT 字幕。图像素材本身（静图）也不是本版输入类型；素材是视频。
- **`tempfile` 在 Windows 沙箱被拒**：宿主沙箱 ACL 问题；项目写到工作区正常目录。测试用 `tests/helpers.py:local_tempdir()` 避开系统临时目录。
- **入口页/检阅台 job 状态**：`final/job_status.json` 的 `status=rendering/done/failed`；检阅台后台成片任务已做序列化回归，不会把 `_thread` 写进 JSON。若进程中途死掉，查日志后按当前有效门禁重试。
- **当前演示**：`projects/precut-demo/hub/` 是经入口创建的阶段 1 合成演示（8 镜 / 24 动作 / 21.05s；未确认图片分镜，只有图片/动作静帧）；`projects/precut-hub-e2e-v12-final/` 是 v1.2 浏览器自动验证副本（内部审阅人，不代表用户）。真实任务不要拿演示素材充当用户素材。

## 5. 验证与演示（勿混作用户成片）

- 合成源生成器 `examples/generate_demo_media.py`，manifest `examples/demo_media_manifest.json`，脚本 `examples/demo_script.md`；所有源片有 `SYNTHETIC DEMO` 字样。
- 阶段 1 演示由 `precut app` 同款流程创建：8 个镜头 / **24 个动作** / 21.05s，全部 24 个动作都来自逐动作标注（8 素材 × 3）；24 个 `still.jpg` + 24 个 `strip.jpg`；仅生成动作库、图片分镜本/静帧，没有 `review/animatic.mp4` 或成片。合成评测动作级 Top-1 8/8，首选/次选均分差 8.67（最小 2.55）；仅合成回归。
- 浏览器端到端测试覆盖：入口 → 浏览文件夹（含错误路径/快捷入口）→ 导入脚本/24 动作标注 → 提交 → 阶段 1 动作库 24 卡/24 still+strip 与**仅图片校验**（UI 不显示视频、文件系统无 mp4/manifest/render log）→ 动作库搜索 → 确认图片分镜（仍无视频）→ 生成阶段 2 animatic（无 final）→ 最终确认 → 后台自动成片 → 16 项验收 → 回看阶段与回入口看到阶段 3（入口卡片显示 `8 镜 · 24 动作 · 8 素材 · 21.1s`）。内部审阅人只用于自动验证。v1.2 自动验证副本：`projects/precut-hub-e2e-v12-final/`；最终成片实测 21.0667s/632帧/1920×1080/30fps/8004.7 kb/s，16 项 ok。
- 运行 `precut doctor` 后从 `$SKILL` 运行 `python -m unittest discover -s tests -t . -v` 可复跑测试；数量与详细结果见 `README.md`。
