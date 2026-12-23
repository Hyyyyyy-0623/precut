# PreCut 数据契约速查 · v1.2（动作库 + 三阶段）

所有 JSON 为 UTF-8。门禁文件由 CLI/检阅台写入，不要手工修改哈希绑定文件。

## 阶段与回执总览

1. **阶段 1 · 动作库 + 图片分镜**：扫描 → 拆动作（静帧/剪辑点）→ 动作级匹配 → `storyboard.json` + 图片分镜本。用户确认 → `stage1_approval.json`（`output_kind:"images_only"`）。确认前/后都不生成视频；只解锁阶段 2。
2. **阶段 2 · 动态预演**：阶段 1 有效后，`render-preview` 才可写 `review/animatic.mp4` + `review_manifest.json`（含 `stage1_sha256`）。
3. **阶段 3 · 最终成片**：用户对当前动态预演最终确认 → `approval.json`（含 `stage1_sha256` 等）→ `export-final` 或检阅台后台 job → `final/`。

任何 `storyboard.json` 变更都会让阶段 1 回执 stale，进而使动态预演 `dirty`、最终确认 stale；必须从阶段 1 重新确认。

## `actions/action_bank.json`（v1.2 动作库，阶段 1 新核心）

```json
{
  "schema_version": 1, "tool": "PreCut", "generated_at": "ISO-8601",
  "input_signature": "sha256(library id/path/duration/segments)",
  "settings": {"min_action": 1.5, "max_action": 10.0, "analysis_fps": 8.0, "min_visual_diff": 0.10},
  "total_actions": 24, "labeled_action_count": 24,
  "clips": [
    {"source_id": "M001", "clip_title": "合成演示｜城市日出", "action_ids": ["A0001", "A0002", "A0003"], "action_count": 3, "cut_source": "annotated_boundaries"}
  ],
  "actions": [
    {
      "id": "A0001", "source_id": "M001", "clip_title": "合成演示｜城市日出", "filename": "city_sunrise.mp4",
      "index_in_clip": 1,
      "cut_in": 0.0, "cut_out": 2.5, "start": 0.0, "end": 2.5, "duration": 2.5,
      "keyframe_time": 2.438,
      "still": "actions/A0001/still.jpg", "still_start": "actions/A0001/start.jpg", "still_end": "actions/A0001/end.jpg", "strip": "actions/A0001/strip.jpg",
      "description": "……动作/画面描述……", "tags": ["黎明前", "天空渐亮", "……", "昏暗", "冷色", "主色蓝色", "近乎静止"],
      "annotation_tags": ["黎明前", "天空渐亮", "……"], "auto_tags": ["昏暗", "冷色", "主色蓝色", "近乎静止"],
      "motion": {"mean": 0.0016, "peak": 0.0032, "level": "近乎静止", "relative": 0.0},
      "visual": {"brightness": 0.208, "warmth": -0.109, "saturation": 0.521, "dominant_colors": ["蓝色", "紫色", "黑色"]},
      "label_status": "annotated", "cut_source": "annotated_boundaries", "confidence": 1.0,
      "clip_description": "……素材级上下文……", "clip_tags": ["城市", "日出", "……"]
    }
  ],
  "warnings": []
}
```

- **每个动作**有 `cut_in`/`cut_out`（备用剪辑点；`start`/`end` 为同值别名）、`duration`、`keyframe_time`、`still`（阶段 1 用的峰值/代表性静帧 640×360）、`still_start`/`still_end`（480×270，失败时回退到 still）、`strip`（START/PEAK/END 三帧对照条，可能 null）。
- `cut_source`：`annotated_boundaries`（来自标注 `segments`，精确边界）、`auto_motion_scene`（自动提议：镜头硬切 + 运动安静谷值 + min/max 长度）、`fallback_whole_clip`（该素材特征分析失败时整条作为一个待确认动作，同时 warning）。
- `label_status`：`annotated`（有 description/tags 的边界标注）；`unlabeled`（自动提议或仅边界无文字）。自动拆解不会编造语义标签；`auto_tags` 仅来自实际测量的亮度/色温/饱和度/主色/运动。
- `motion.level`：`近乎静止/轻微运动/中等运动/明显运动`（由平滑运动均值阈值分类，原始 `mean/peak` 与素材内 `relative` 永久保留）；`visual.warmth = mean(R)−mean(B)`，`brightness` 为 0–1 亮度，`dominant_colors` 为静帧 HSV 分类占比 ≥12% 的颜色。
- 工具写 `actions/action_bank.html`、`actions/action_bank.csv`、`actions/A####/{still,start,end,strip}.jpg` 以及 `action_bank.json`。阶段 1 的任何动作库/静帧生成都**不调用视频渲染器**（不会出现 `review/animatic.mp4`、`review_manifest.json`、`final/*.mp4`、`logs/render_*.log`）。
- `input_signature` 由素材 id/path/duration/`segments` 计算。`annotate` 改语义或边界后签名变，`match`/`search`/`ensure_action_bank` 自动重建；`actions` 命令总是重建。重建只替换 `actions/` 目录，不动其它文件。

### 动作标注输入（`annotate --file` / 入口上传）

`annotate` 兼容原有 `{"clips":[{...}]}` / 数组格式；其中 `segments` 现在就是逐动作标注：

```json
{"clips":[{"filename":"morning_coffee.mp4","title":"合成演示｜咖啡与晨间",
  "description":"素材级上下文（弱权重）","tags":["咖啡","早晨","书桌"],
  "segments":[
    {"start":0.0,"end":2.5,"description":"窗边木桌上白瓷杯升起白色蒸汽，光照纸页。","tags":["咖啡","蒸汽","笔记本","晨光"]},
    {"start":2.5,"end":5.5,"description":"蒸汽向上飘，光线在纸页缓慢移动。","tags":["蒸汽飘动","晨光移动"]},
    {"start":5.5,"end":8.0,"description":"书桌稳定全景，窗边绿植轻摆。","tags":["咖啡杯","绿植","窗边"]}
  ]}]}
```

约束：`0 ≤ start < end ≤ 素材时长`，同素材动作不重叠（`annotate_library` 校验），可选 `keyframe_time`（在动作内，秒）作为 still 的时间。`annotate_library` 写入的 `segments` 标 `auto:false`，动作库会优先采用其精确边界；未标注素材保留自动提议边界。

### `match` 的评分与候选

`precut match` 读取最新动作库，逐镜调用 `rank_actions(action_bank, library, text, keywords, target_duration, ...)`；不再用整条 clip 的旧 `rank_candidates` 作为新版匹配入口（旧函数仍在模块中，兼容旧测试/旧数据）。

候选字段（`POST /api/rematch` 与 `search` 同结构）：

```json
{
  "clip_id":"M007","clip_title":"合成演示｜雨夜街角","filename":"rainy_street.mp4",
  "action_id":"A0019","action_label":"A0019 · 合成演示｜雨夜街角 #01","segment_id":"A0019",
  "source_in":0.0,"source_out":2.5,"source_duration":2.5,"speed":1.0,
  "duration":2.5,"target_duration":2.5,"shortfall":0.0,"fit_ratio":1.0,
  "score":73.0,"rank_score":73.0,"duration_penalty":0.0,"reuse_penalty":0.0,"previously_used":false,
  "reasons":["动作标签命中「雨夜」","动作标签命中「雨伞」","…"],
  "description":"……","tags":["…"],"note":"按动作单元匹配；入场/出点即动作切点，可手动微调",
  "has_audio":true,"action_still":"actions/A0019/still.jpg","keyframe_time":0.312,"motion_level":"近乎静止",
  "score_details":{"keyword":55.0,"token":9.4,"description":0.0,"theme_groups":4.0,"visual":5.5,"token_coverage":0.31,"group_hits":["雨","霓虹"],"visual_notes":["冷色","色彩饱和"]}
}
```

- `score`（0–100，可读匹配分）= 关键词 55 + 词段覆盖 20 + 描述 5 + 主题词群 8 + 画面属性 12 的截断和。`rank_score = score − 时长惩罚（14×|duration−target|/max(target,1)，上限24）− 复用惩罚（已用动作30，已用素材6）`。
- 关键词命中权重：动作标签 1.0、画面 tags 0.86、素材标签 0.80、动作描述 0.90、素材描述 0.55、标题 0.64；支持多词 bigram 词段。主题词群 `QUERY_GROUPS` 13 组双语扩展会给组命中小加成，也用于单个未直接命中的关键词。
- 画面属性由文案线索推断（夜/明亮、暖/冷、高饱和、主色、奔跑/安静等）与动作 `visual/motion` 比较，最高 12 分；无匹配不加减。
- 直接输出候选按 `rank_score` 排序；自动 `build_storyboard` 依次调用 `rank_actions(... used_action_ids, used_clip_ids ...)`，所以同镜优先不同动作、不同素材。每个镜头：
  - `action_id` = 选中动作；`source_in = action.cut_in`、`source_out = action.cut_out`、`speed=1.0`；`action_still = action.still`。
  - `match`：`score/rank_reasons/origin:"auto"/action_id/segment_id(action_id)/shortfall/note/alternatives`（候选使用 `_compact_action_candidate`）。
  - 需继续微调入出点时仍可在检阅台手动修改；stage1 保存会正常触发回执 stale。
- `weak_match`：score<12；`short_clip`：`duration+0.051 < target_duration`，写 `shortfall`；`long_clip`：`overage = duration−target_duration > max(0.2, 10%×target)`，写 `overage`。`summary.short_count / long_count / weak_count` 与 `warnings` 明示。

## `storyboard/storyboard.json`（阶段 1 唯一可编辑分镜）

v1.2 在 v1.1 基础上每镜新增 `action_id`、`action_still`，`match.action_id`，`match.alternatives` 使用动作候选字段（action_id/action_label/rank_score…）：

```json
{
  "schema_version":1,"tool":"PreCut","title":"把一天交给光","revision":1,
  "settings":{"width":1920,"height":1080,"fps":30,"video_bitrate_kbps":8000,"aspect_ratio":"16:9"},
  "shots":[{
    "id":"S001","order":1,"heading":"清晨的城市","text":"…","keywords":["城市","黎明前","太阳初升","楼群窗灯","第一束光"],
    "target_duration":2.5,"source_id":"M001","action_id":"A0001","action_still":"actions/A0001/still.jpg",
    "source_in":0.0,"source_out":2.5,"speed":1.0,"audio":true,
    "framing":{"mode":"crop","focus_x":0.5,"focus_y":0.5},
    "match":{"score":55.8,"reasons":["…"],"origin":"auto","action_id":"A0001","segment_id":"A0001","shortfall":0.0,"note":"…","alternatives":["…动作候选…"]},
    "duration":2.5,"timeline_in":0.0,"timeline_out":2.5,"shortfall":0.0,"overage":0.0,
    "flags":[],"status":"ready","thumb_url":"/review/thumbs/S001.jpg?r=1"
  }],
  "summary":{"shot_count":8,"total_duration":21.05,"target_duration_sum":21.05,"weak_count":0,"short_count":0,"long_count":0,
    "unique_clip_count":8,"reused_clip_count":0,"reused_clips":[],"clip_usage":{"M001":["S001"]},
    "output":{"width":1920,"height":1080,"fps":30,"aspect_ratio":"16:9","video_bitrate_kbps":8000},
    "script_char_count":0},
  "warnings":[]
}
```

- 手动可改字段校验同前（source 存在、0≤in<out≤duration、0.5≤speed≤2、0.2≤target≤300、framing 合法）；保存时服务端 `recompute_timeline` 重算派生值并检查 `expected_revision`（HTTP 409 冲突），保存前版本入 `storyboard/history/`（≤40）。
- **静帧**：`extract_shot_thumbs` 若镜头的 source_in/out 恰好等于其 `action_id` 的 cut_in/out（±0.005）且 `actions/A####/still.jpg` 存在，则用它生成 `review/thumbs/S###.jpg`（动作峰值静帧）；手动改切点后回退为该新出入区间中点的抽帧。`storyboard.html`、`image-storyboard.png`、CSV、MD 都带 `action_id`。
- `match.action_id` 来源于初始匹配/候选用此动作；手动编辑切点不清除来源，但 UI 会提示「已手动微调」并提供「恢复动作切点」。`selected` 使用现有的 storyboard 保存接口。

## 阶段回执（v1.1 已建立，保持）

- `stage1_approval.json` / `review/stage1_decision.json`：`schema_version, tool, stage:"image_storyboard", decision:"approved", reviewer, note, decided_at, storyboard_sha256, storyboard_revision, output_kind:"images_only"`。`stage1_approval_state`: `missing/pending/approved/stale`；`effective` 仅在 hash 与当前 storyboard 相符时 true；`receipt_sha256=sha256(stage1_approval.json)`。
- `review/review_manifest.json`：`schema_version, storyboard_sha256, stage1_sha256, preview_sha256, poster_sha256, storyboard_revision, preview:{file,width,height,fps,bytes,duration}, …`；`publish_review` 与 `render_preview_mp4` 要求 stage1 effective；`preview_dirty` 验证 manifest.stage1_sha256/matches receipt、storyboard/preview hash。阶段 1 确认后未生成 animatic → `dirty:true`，UI 显示「待生成动态预演」（不是已过期）。
- `approval.json` / `review/decision.json`：`decision:"approved|rejected", reviewer, note, decided_at, storyboard_sha256, stage1_sha256, preview_sha256, manifest_sha256, storyboard_revision, requested_output`；最终确认只有 stage1 effective + manifest stage1 匹配 + 所有 hash 当前才有效。`export-final`/`/api/confirm` 要 effective approved。
- `current_stage`: 0 无 storyboard；1 阶段 1 待确认；2 阶段 1 effective；3 最终 approved effective。`project_state` 另有 `stage1`、`actions`（见下）、`dirty/dirty_reason`、`manifest`、`approval`、`final`、`outputs`、`latest_revision`。
- 其他项目文件：`project.json`（v1.2 写 `version:"1.2.0"`）、`script_original.md`、`script.json`、`library.json`（clip 新增 `action_ids/action_count/action_cut_source`）、`review/{animatic.mp4,poster.jpg,review_manifest.json,review_data.json}`、`final/{*.mp4,verification.json,final_report.md,job_status.json}`、`logs/…`。

## 检阅台 `/api/state` 的新增

- `actions`: `{total_actions, labeled_action_count, generated_at, settings, clips, warnings, actions:[…动作库 items + still_url/strip_url/still_start_url/still_end_url…]}`；无动作库时 `{total_actions:0, actions:[]}`。
- `outputs.action_bank`（`/actions/action_bank.html`）、`outputs.action_bank_csv`（`/download/action_bank.csv`）；`storyboard_image`、`storyboard_doc` 等保留。
- `storyboard.shots[i]` 有 `action_id/action_still`，`summary.long_count`，`warnings` 含长于标的提示。
- `status_summary.actions = {total,labeled}`（CLI `status` 用）。
- `/api/rematch` body：`text, keywords, target_duration, used_clip_ids?, used_action_ids?, limit?（默认 30，最大 100）, offset?` → `{ok:true, candidates:[动作候选], total, limit, offset}`（自动 `ensure_action_bank`）。`/api/search?q=&limit=`（默认 30，最大 100）也同样按动作候选返回（query 空时为空）。
- 动作库静态路由（仅项目检阅台）：`GET /actions/action_bank.html`；`GET /actions/{still|strip|start|end}/A####`（jpg）；`GET /download/action_bank.csv|action_bank.json`。仍只绑定 `127.0.0.1`。
- 现有阶段路由与门禁同 v1.1：`POST /api/save`、`/api/stage1/confirm`、`/api/preview`、`/api/confirm`、`/api/reject`；各读端点 `/api/state`、`/api/poll` 等。

## 项目入口 `precut app`（v1.1 新增，与 v1.2 兼容）

| 方法/路径 | 作用 |
|---|---|
| `GET /` `/assets/hub.css` `/assets/hub.js` | 入口页（自选文件夹、脚本、最近项目） |
| `GET /api/config` `/api/roots` `/api/dirs?path=` | 配置、本机快捷位置、目录选择器（子目录 + 直接视频数；无效路径 409 中文错误） |
| `GET /api/projects` | 最近项目；v1.2 摘要含 `action_count`，卡片显示「镜 · 动作 · 素材 · 秒」 |
| `POST /api/projects` | `{source, script, name?, recursive?, settings?, annotations?, title?}`。流程：校验源文件夹有视频/脚本非空 → init → 可选 `annotate_library` → **`build_action_bank`（拆动作/静帧/剪辑点；不调用渲染器）** → `write_script` → 匹配/写图片分镜本 → 返回 `{ok, project, url, project_dir, output_kind:"images_only", action_count}` |
| `GET /api/projects/<id>/thumb` | 缩略图 |
| `POST /api/projects/<id>/open` | 启动/复用项目检阅台回环临时端口，返回带 `?hub=` 的地址 |

入口进程内 daemon thread 运行项目 `build_ui_server`（`port=0`，仅 `127.0.0.1`）；目录只扫 `projects_dir` 第一层含 `project.json` 的目录。`POST /api/projects` 失败只清理本次新建的项目目录。入口/摘要/接口字段详见实现与 README。

## 验证与演示路径

- **合成评测（v1.2）**：`examples/demo_media_manifest.json`（8 素材 × 3 动作，24 条带 tags/description 的动作标注）+ `examples/demo_script.md`（8 镜，21.05s 标的）。动作级 Top-1=8/8；首选/次选 `rank_score` 平均差 8.67、最小 2.55；weak/short/long=0。E2E 自动验证副本 `projects/precut-hub-e2e-v12-final/20261223-133820-浏览器验收-阶段-1-图片分镜`，成片实测 21.0667s/632帧/1920×1080/30fps/8004.7 kb/s，16 项 ok，SHA-256 `1ef23ad8d60b45a345ea7b3ec37a99726c9baa829354d140c438bc1d47e72b09`。均只用于自动验证，`hub-e2e` 审阅人不是用户确认。
- 当前阶段 1 演示：`projects/precut-demo/hub/` 下「把一天交给光 · 阶段 1 图片分镜」；8 镜/24 动作/21.05s，只有图片与动作静帧，未确认、无 animatic/manifest/final。
- 测试：`python -m unittest discover -s tests -t . -v`，当前 **43** 个；`tests/test_actions.py` 4 项覆盖边界算法、动作库文件（still/start/end/strip）、无标注自动拆解、动作级评分/视觉/复用；新增 `tests/test_hub.py` 进度/未完成不可打开测试。其余 35 个保持三阶段门禁/FFmpeg 集成/Hub/Web 回归；完整运行结果以实际输出为准。

## v1.2.1 · 准备中/历史项目状态（修复「无法打开历史项目」）

- `project.json` 存在不等于阶段 1 分镜就绪。hub 创建项目后先 `init_project(source_dir=None)` 写 `project.json`，再写 `stage1_build.json`（`status:"building", step:"scanning", clips_total, clips_done, updated_at`），`scan_source(..., progress_path=...)` 每扫描完一个 clip 更新心跳；扫描后 step 改为 `actions`，`build_action_bank` 写 `actions/build_progress.json`（`status:"building", started_at, updated_at, clips_total, clips_done, actions_done, current_clip`），每处理完一条素材/动作更新；完成后删除两个进度文件，随后才 `write_script`/`write_initial_storyboard`/写图片分镜本。失败清理本次新项目；构建中断可能留下进度文件（超过 180s actions / 300s 顶层视为过期）。
- `GET /api/projects` 摘要新增：`can_open: bool`（仅当 `storyboard/storyboard.json` 存在时为 true）、`build_state: "ready" | "building" | "incomplete"`、`build_progress: {phase:"scanning|actions|writing", label, percent, clips_done, clips_total, actions_done, message, updated_at}` 或 null、`open_hint`。`POST /api/projects/<id>/open` 在 `can_open=false` 时返回 HTTP 409 `{ok:false,error:open_hint,project:summary}`，不再从 `build_ui_server` 抛出「尚未生成分镜」让人误解为可点击。
- Hub 前端：`build_state=="building"` 的卡片显示进度条、素材/动作进度和禁用按钮「正在准备…」，`loadProjects` 每 2 秒轮询直到完成；`incomplete` 显示「尚未就绪」与提示；`openProject` 对 `can_open=false` 只给 toast，不请求 `/open`。完成后卡片自动恢复可点击「打开项目 →」。
- 真实历史项目 `1222`（63 个 4K MOV、约 17 分钟 footage；自动拆解得到 408 个动作、2 个镜头、阶段 1 待确认）在 v1.2.1 验证可打开。`state` 中 408 个动作、`build_state=ready`。它没有逐动作语义标注，`weak_match/short_clip` warnings 会显示，需逐镜核对或补充标注。
- v1.2.1 同时把动作 still 提取优化为 `_extract_clip_frames_batch`：每个 clip 用一次 FFmpeg `select='eq(n,...)+...'`+`fps_mode vfr` 批量输出 640×360 JPG，再由 PIL 缩小 start/end 为 480×270；任何异常/选帧缺失会回退旧的逐帧 `_extract_frame`。`tests/test_actions` 使用实际视频验证仍可生成。旧 `-vsync` 选项在本机 FFmpeg 不可用，已改 `-fps_mode vfr`。
