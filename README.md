# PreCut 预剪台 · BETA 开发版（v1.2.1）

> **BETA 开发版 / BETA DEVELOPMENT BUILD — 不是稳定版。**
> 这是供测试、试用和反馈的开发中的版本：`v1.2.1-beta.1`。功能、接口、数据结构、匹配算法与界面仍可能变更；结果需要人工核对，不建议作为生产环境或唯一交付流程。完整说明见 [BETA.md](BETA.md)。
>
> 仓库：<https://github.com/Hyyyyy-0623/precut> · 最新测试版：见 GitHub 的 **Releases（Pre-release）**。

**先把每个素材拆成动作、留存静帧与剪辑点；再用动作匹配脚本，做成只有图片的分镜本。**

PreCut 是可移植的 DSH Skill + 本地程序（Python / FFmpeg / 零前端依赖）。v1.1 增加了自选素材文件夹入口与三阶段门禁；**v1.2 解决「静帧分镜本匹配度不够」**：

> **v1.2.1 修复「历史项目打不开」**：大素材文件夹的扫描/拆动作需要较长时间时，最近项目会显示**「准备中 · 正在扫描/拆解动作 x/y 条素材」+ 进度条**，完成前禁用「打开项目」并每 2 秒自动刷新，不会再点开一个尚未生成分镜的半成品而报「尚未生成分镜」。完成后自动变成「打开项目 →」。同时把每个素材的静帧提取改为**一次 FFmpeg 批量抽帧**（替代逐静帧 seek），并用进度心跳记录扫描/拆动作阶段。已完成的 `1222` 历史项目（63 素材 / 408 动作 / 2 镜，阶段 1 待确认）现在可以正常打开。**暂停/被中断的构建**会显示「准备未完成 · 暂无图片分镜」而不是可点击的打开按钮；可重新运行 `precut match --project <项目>` 或重新从入口新建。

1. **动作库（Action Bank）**：每个素材按动作拆开。每个动作保存 `cut_in / cut_out` 剪辑点、关键帧时间，以及 `start.jpg / still.jpg / end.jpg / strip.jpg` 四张静帧（或三帧对照条）。可浏览、检索、用某动作替换当前镜头，可一键恢复动作原切点。
2. **以动作作为匹配单位**：`match` 不再拿整条素材或随意居中裁窗去比，而是对动作库里的 `A0001…` 逐个打分；命中后 `source_in = cut_in`、`source_out = cut_out`，图片分镜本直接用该动作的峰值静帧。整段动作的剪辑点被完整保留，可在编辑器里微调或恢复。
3. **匹配质量增强**：动作级标签/描述权重、文案词段覆盖、双语词群扩展、时长贴合惩罚、亮度/色温/主色/运动属性匹配、主题一致性与复用规避都进入排序；每个候选用 `score_details` 和可读 reasons 说明依据。
4. **可核验的合成评测**：固定 8 镜合成演示脚本上，动作级 Top-1 = **8/8**（预期动作），首选与次选 `rank_score` 平均差 **8.67**、最小差 **2.55**；总分 21.05s，低把握、动作短缺/过长均为 0。仅为合成回归，不是对真实素材的准确率承诺。

![项目入口：自己选择素材文件夹](docs/hub.png)

## 1. 自选素材文件夹入口（v1.1）

```powershell
$SKILL = "<解压目录>\precut"
& "$SKILL\scripts\precut.ps1" app --projects-dir "D:\PreCut Projects" --port 8765 --open
```

或直接双击 `scripts\precut-app.cmd`（或 `.ps1`）：默认项目目录 `Documents\PreCut Projects`、端口 8765、自动开浏览器。

打开 `http://127.0.0.1:8765/`：

1. 点 **浏览文件夹…** → 本机目录选择器（主目录/文稿/桌面/下载/项目目录/盘符快捷入口，可进子目录或粘贴路径）→ 选好素材文件夹后 **选用此文件夹**。无效路径会在对话框内报错，不创建空项目。
2. 粘贴文字脚本，或「导入 .txt / .md」；填项目名；可选画幅/帧率/码率（只用于阶段 2/3）。
3. 可选上传 **动作级视觉标注 JSON**（与 `annotate --file` 同结构，见下）。要「按动作内容」高把握检索，这一步很重要；没有标注时一律显示低把握提示。
4. 点 **开始检索素材 → 生成图片分镜预剪本（阶段 1 · 仅图片）**：扫描 → **拆解每个动作并留存静帧/剪辑点** → 按脚本匹配动作 → 生成并打开阶段 1 检阅台。**不渲染视频、不生成成片。**

![浏览文件夹对话框](docs/folder-picker.png)

入口下方「最近的项目」显示缩略图、镜头数、**动作数**、素材数、当前阶段；可直接打开。**仍在扫描/拆动作的项目会显示进度条与「正在准备…」**（禁用打开、每 2 秒自动刷新），完成后自动出现「打开项目 →」；未完成的半成品不会触发「尚未生成分镜」报错。项目里底部有「← 项目入口」。服务只绑定 `127.0.0.1`，不上传素材。

## 2. 动作拆解与静帧/剪辑点留存

### 2.1 动作库位置

```
项目/
  actions/
    action_bank.json        ← 机器可读：动作列表、剪辑点、标签、静帧路径、运动/色彩属性
    action_bank.html        ← 人读版动作库（每条动作的静帧、cut_in–cut_out、描述/标签）
    action_bank.csv         ← 动作表（可导入其它工具）
    A0001/
      still.jpg             ← 动作关键帧（峰值/代表性静帧，640×360）
      start.jpg             ← 起点静帧（480×270）
      end.jpg               ← 结束前静帧（480×270）
      strip.jpg             ← START / PEAK / END 三帧对照条（用于读图标注）
    A0002/ …
```

`action_bank.json` 每条动作至少包含：

```json
{
  "id": "A0007", "source_id": "M003", "clip_title": "合成演示｜咖啡与晨间", "filename": "morning_coffee.mp4",
  "index_in_clip": 1, "cut_in": 0.0, "cut_out": 2.5, "start": 0.0, "end": 2.5,
  "duration": 2.5, "keyframe_time": 1.25,
  "still": "actions/A0007/still.jpg", "still_start": "actions/A0007/start.jpg",
  "still_end": "actions/A0007/end.jpg", "strip": "actions/A0007/strip.jpg",
  "description": "……具体动作/画面描述……", "tags": ["早晨", "咖啡", "蒸汽", "…"],
  "annotation_tags": ["早晨", "咖啡", "蒸汽"], "auto_tags": ["明亮", "暖色", "主色橙色", "近乎静止"],
  "motion": {"mean": 0.0006, "peak": 0.0008, "level": "近乎静止", "relative": 0.5},
  "visual": {"brightness": 0.61, "warmth": 0.17, "saturation": 0.31, "dominant_colors": ["橙色"]},
  "label_status": "annotated", "cut_source": "annotated_boundaries",
  "confidence": 1.0
}
```

`cut_in`/`cut_out` 即**备用剪辑点**；`still.jpg` 是阶段 1 图片分镜使用的动作静帧。`still_start` / `still_end` 若某端抽帧失败会回退到 `still.jpg`；`strip` 可能为 null。动作库 HTML/CSV 还包含 `clip_title`、关键帧、运动/亮度/色温/主色、描述和标签，方便人工挑选。

![动作库 HTML：每条动作的静帧、剪辑点与三帧对照条](docs/action-bank.png)

### 2.2 边界从哪来（二选一）

- **有动作级标注（首选，质量最高）**：标注 JSON 里的 `segments` 直接作为动作边界（`cut_source:"annotated_boundaries"`）。这是精确边界，`description/tags/keyframe_time` 都可写入动作库。
- **没有标注**：自动提议边界（`cut_source:"auto_motion_scene"`）：按 `histogram` 硬切镜头 + 运动能量曲线的显著安静谷值切分；每个候选切点必须用切点前后的分析帧做视觉差异校验（`min_visual_diff`，默认 0.10），相邻自动动作静帧过于相似时进一步合并，确保每张静帧之间有明显差异、细小动作变化不切分；再按 `min_action`/`max_action` 限制过短或过长片段。**它是提案，不是语义理解**；`label_status:"unlabeled"`，仅有亮度/色温/主色/运动等 `auto_tags`，匹配分和 `weak_match` 会如实反映。没有逐动作标注时不要宣称画面语义准确。

动作拆解命令：

```powershell
& "$SKILL\scripts\precut.ps1" actions --project $P --min-action 1.5 --max-action 10 --analysis-fps 8 --min-visual-diff 0.10
# 已标注的 segments 精确生成为动作；未标注素材按运动/场景与视觉差异自动提议。不会渲染视频。
& "$SKILL\scripts\precut.ps1" match --project $P     # 若动作库过期/不存在会自动重建，再匹配
```

`actions` 重建只替换项目内生成目录 `actions/`，不动其它文件；`annotate` 改标签/描述/动作边界后，`match`/`search` 会检测输入签名变化并重建动作库。

### 2.3 如何给每个动作写标注（提高匹配质量的关键）

先扫描/拆动作 → 读每个 `actions/A####/strip.jpg`（或看 `action_bank.html`）→ 把客观可见的动作写回 `annotations.json`，再 `annotate` + `actions` + `match`：

```json
{
  "clips": [
    {
      "filename": "morning_coffee.mp4",
      "title": "合成演示｜咖啡与晨间",
      "description": "窗边木桌、咖啡杯、摊开的笔记本与盆栽。",
      "tags": ["咖啡", "早晨", "书桌", "窗边", "暖色"],
      "segments": [
        {"start": 0.0, "end": 2.5, "description": "窗边木桌上，白瓷杯里升起一缕白色蒸汽；笔记本摊开，晨光落在纸页上。", "tags": ["咖啡", "蒸汽", "笔记本", "晨光", "窗边"]},
        {"start": 2.5, "end": 5.5, "description": "蒸汽向上飘动，晨光在纸页上缓慢移动；咖啡杯轻颤，风从窗缝穿过。", "tags": ["蒸汽飘动", "晨光移动", "咖啡杯", "微风"]},
        {"start": 5.5, "end": 8.0, "description": "咖啡杯与书桌的稳定全景，窗边绿植叶子轻摆，晨光逐渐变亮。", "tags": ["咖啡杯", "绿植", "窗边", "清晨"]}
      ]
    }
  ]
}
```

- 动作字段：`start, end, description, tags`，可选 `keyframe_time`（在该动作内选择更准确的静帧时刻，秒）。同素材动作不重叠，`0 ≤ start < end ≤ 素材时长`。
- **每个动作单独写描述/标签**，而不是给整条素材写一个宽泛标题——这样「同一素材的不同动作」才会被区分开，匹配才能选到正确动作与正确剪辑点。
- 实际工作流中由能读图的 Agent/用户逐张看 `strip.jpg`；也可以把 AI 产出的结构化标注通过入口页的「动作级视觉标注 JSON」上传。
- 没有标注时 `match` 仍能运行，但会在候选中出现「尚无逐动作语义标注」并可能触发低把握；用户不要被静帧的“看起来匹配”误导，必须人工核对。

## 3. 动作级匹配：如何提高匹配质量

`match` 对动作库中的每条动作（不是整条素材、不是随机窗口）打分并排序。每个镜头的 `storyboard.shots[i]` 会有 `action_id`；`source_in/out` 默认等于该动作的 `cut_in/cut_out`；`review/thumbs/S###.jpg` 与 `image-storyboard.png` 用动作峰值 `still.jpg`（手动改入出点后回退为重新抽帧）。截图里每条镜头卡与检阅台 Inspector 都显示 `A#### · 动作切点`，并可一键「恢复动作切点」。

### 3.1 评分组成（透明、可解释）

对候选动作与镜头文案/关键词打分；`score = min(100, 关键词分 + 词段覆盖分 + 描述分 + 主题词群分 + 画面属性分)`，另有 `rank_score = score - 时长惩罚 - 复用惩罚` 用于排序：

| 信号 | 权重/机制 |
|---|---|
| 显式关键词 | 动作标签命中 1.0、画面标签 0.86、素材标签 0.80、动作描述 0.90、素材描述 0.55、标题 0.64；合计最高 55。多词关键词可由词段覆盖。 |
| 文案词段覆盖 | 中英文 bigram/word 逐段检查（最多 80 个词段），平均覆盖 0–20 分；贴合的细粒度描述比单词碰撞更有优势。 |
| 描述一致 | 关键词在动作描述里的覆盖率，最高 5 分。 |
| 主题词群 | 置入 13 组双语语义扩展（城市、清晨、夜晚星空、雨、霓虹、咖啡室内、森林、山、海、列车、光/温暖、云/天气、动作）；如「城市」→ city/urban/skyline/street、`雨伞`→ rain/umbrella/reflection 等。组命中最高 8 分，关键词直接未命中时扩展命中最高 0.40 权重。 |
| 画面属性 | 从动作静帧/运动曲线测得的亮度、暖度（R−B）、饱和度、主色、运动强度；和由文案推断的「夜/明亮/暖/冷/高饱和/主色/奔跑/安静」等线索对照，最高 12 分，并在 reasons 里写明「画面属性吻合：偏暗、冷色、蓝色主色」。 |
| 动作时长 | 与目标时长的偏差扣分（每 100% 偏差扣 14 分、最高 24 分）；`rank_score` 排序，`score` 仍单独展示。避免被「文案很像但时长差两倍」的候选拐走。 |
| 复用规避 | 自动匹配时已用动作 −30、已用素材 −6（同动作另计）；优先不同动作、不同素材，必要时可同素材不同动作。 |
| 低把握/偏长/短缺 | `score < 12` → `weak_match`；动作实测时长+0.051s 小于标的 → `short_clip`；超出 `max(0.2s, 10%标的)` → `long_clip` 并写 `overage`。三类都在 UI 与 `storyboard.warnings` 明示，不隐藏。 |

候选 `score_details` 给出 `keyword/token/description/theme_groups/visual/token_coverage/group_hits/visual_notes`，reasons 给出如「动作标签命中「雨夜」」「文案词段覆盖 38%」「画面属性吻合：偏冷、色彩饱和」「动作时长接近标的」。低分候选不会因为“必须出片”而装成高分。

### 3.2 合成评测（8 镜，有动作级标注）

| 指标 | 结果 |
|---|---|
| 动作库 | 8 素材 · 24 动作 · 24 条有逐动作语义标注 · 24 个 `still.jpg` + 24 个 `strip.jpg` |
| 动作级 Top-1（预期动作/剪辑点） | **8 / 8** |
| 首选 vs 次选 `rank_score` 平均差 / 最小差 | **8.67 / 2.55** |
| 自动分镜总时长 / 标的合计 | 21.05s / 21.05s |
| `weak_count` / `short_count` / `long_count` | 0 / 0 / 0 |
| 各镜 source_in/out 与动作 cut_in/out 一致性 | 8 / 8 精确相等 |
| 该次 E2E 最终成片（仅自动验证用） | 21.0667s、632 帧、1920×1080、30fps、8004.7 kb/s、16 项验收通过 |

**同脚本对照旧法**（v1.1 的 `rank_candidates` 按标注片段居中取窗）：选对素材 clip **8/8**，但选中的入出窗口与目标动作完全对齐只有 **4/8**（S002 选到同素材末段 5.50–8.00s、S006 选了 2.75–5.25s 中段、S007 只取了 3.08–5.62s、S008 取 2.75–5.25s 中段；旧法平均窗口 IoU **0.50**）。v1.2 动作级匹配选对动作 **8/8**、精确保留动作切点 **8/8**——旧法“素材找对但选的不是那个动作”的问题正是这次整改重点。可用 `python examples/evaluate_matching.py --project <项目>` 复测（只读，不渲染、不写项目）。

评测脚本与合成标注在 `examples/demo_script.md`、`examples/demo_media_manifest.json`；真实素材的匹配质量取决于 `strip.jpg` 的读图标注质量、脚本是否具体，以及素材本身是否有对应动作。没有标注时分数和 `weak_match` 是诚实的，但仍需逐镜人工核对。

### 3.3 检阅台新增：动作库

![阶段 1 图片分镜检阅台](docs/editor-stage1.png)

阶段 1 主视图在原先的图片分镜、分镜列表/Inspector 下新增「**动作库**」区块（A0001…）：
- 每张动作卡有峰值静帧、`A####`、`cut_in–cut_out`、时长、动作描述、语义/画面标签、关键帧与边界来源；点静帧或「三帧对照 ↗」打开 START/PEAK/END 对照条；`动作库 HTML ↗`/`动作表 CSV` 可直接下载/查看完整动作库。
- 可按动作 ID、素材、标签、描述搜索过滤。点「**用此动作**」把选中镜头替换成该动作：`source_in/out` 设为该动作剪辑点、`match` 标 `action_id`、缩略图改用动作静帧。
- Inspector 显示「来源动作 A#### · cut_in–cut_out · 关键帧」。如果手动改了入出点，会提示并给「恢复动作切点」按钮；恢复后仍可用原动作静帧。
- 「选用素材」下拉若所选素材已有动作，会默认用其首个动作的完整切点；素材库「＋新镜头」也从该素材的第一个动作建镜头；「按当前文案重新匹配素材」请求 `/api/rematch`，一次返回最多 100 个动作候选（可带已用动作/素材列表，优先未复用的动作）。
- **更换镜头**：自动匹配默认保存最多 24 个备选动作；Inspector 候选区提供「换一个 ↻」一键循环切换下一候选、「显示更多候选」逐步展开，候选条目按钮为「更换」；分镜卡片右上角也有 `↻` 快捷更换按钮。更换后 `action_id`、`source_in/out`、静帧同步更新。
- 阶段 1 仍然**只有图片**：动作库、静帧、图片分镜本，不存在视频播放器/生成视频按钮；阶段门禁/确认/阶段 2 动态预演/阶段 3 最终确认完全保留。

动作库独立 HTML 也可在项目检阅台打开：`/actions/action_bank.html`；或用任意浏览器打开 `项目/actions/action_bank.html`。它引用同目录的 `A####/still.jpg`，是可移植的静态文件。

## 4. 三阶段（v1.1 起保持不变）

| 阶段 | 产物 | 门禁 |
|---|---|---|
| **阶段 1 · 动作拆解 + 图片分镜预剪本（仅图片）** | `actions/`（动作库/静帧/剪辑点）、`storyboard/storyboard.json`、`storyboard.html`、**`image-storyboard.png`**、CSV/MD/SRT、`review/thumbs/S###.jpg`；可逐镜编辑。 | 不渲染视频；没有 `review/animatic.mp4`、`review/review_manifest.json`、`final/*.mp4`。 |
| **阶段 2 · 动态预演** | `review/animatic.mp4`、`poster.jpg`、`review/review_manifest.json`（含 `stage1_sha256`）。 | 必须确认当前图片分镜才解锁；解锁后还要单独点「生成动态预演」；不会自动渲染。 |
| **阶段 3 · 最终确认 → 自动成片** | `final/PreCut_final_*.mp4`、验证报告等。 | 审阅当前动态预演并最终确认后自动剪辑；任何分镜修改让旧确认失效，回到阶段 1。 |

阶段 1 确认只写 `stage1_approval.json`（`output_kind:"images_only"`），**不渲染**；阶段 2 生成预演后仍没有最终成片；最终确认后才自动剪辑。变更 `storyboard.json` 会让 stage 1 回执过期，stage 2/3 全部失效。阶段 2 校验 `manifest.stage1_sha256` 与当前 stage1 回执；最终 approval 绑定 `stage1_sha256 + storyboard_sha256 + preview_sha256 + manifest_sha256`。

![阶段 1 交付：一页图片分镜预剪本](docs/image-storyboard.png)

![阶段 3 成片验收页（自动验证副本，内部审阅人）](docs/final-cut.png)

## 5. CLI 快速流程

`$P` 项目目录，`$SRC` 素材文件夹，`$S` 脚本文件：

```powershell
& "$SKILL\scripts\precut.ps1" doctor

# 建项 / 扫描
& "$SKILL\scripts\precut.ps1" init --project $P --source $SRC --name "项目名" --aspect 16:9 --fps 30 --bitrate 8000

# （可选但推荐）读图写动作级 annotations.json 后：
& "$SKILL\scripts\precut.ps1" annotate --project $P --file "$P\annotations.json"

# 阶段 1：拆动作并留静帧/剪辑点 → 以动作匹配 → 仅图片分镜本
& "$SKILL\scripts\precut.ps1" actions --project $P     # 已标注边界精确生成；未标注自动提议（不渲染）
& "$SKILL\scripts\precut.ps1" script --project $P --file $S
& "$SKILL\scripts\precut.ps1" match --project $P        # 自动确保动作库最新；此处只出图片分镜本
& "$SKILL\scripts\precut.ps1" serve --project $P --port 8766
# 阶段 1 检阅：看图片分镜/动作库/三帧对照/剪辑点，可手动换动作或用「按当前文案重新匹配」

# 用户看过图片并明确同意后（只解锁阶段 2，仍然不生成视频）：
& "$SKILL\scripts\precut.ps1" approve-stage1 --project $P --reviewer "用户称呼" --note "用户确认图片分镜"

# 阶段 2：动态预演
& "$SKILL\scripts\precut.ps1" render-preview --project $P

# 用户看过当前动态预演并最终同意后：自动成片
& "$SKILL\scripts\precut.ps1" approve --project $P --reviewer "用户称呼" --note "用户最终确认"
& "$SKILL\scripts\precut.ps1" export-final --project $P
& "$SKILL\scripts\precut.ps1" verify-final --project $P
& "$SKILL\scripts\precut.ps1" status --project $P
```

- 入口页 `precut app` 对应上面前半段（自动建项/扫描/拆动作/匹配/图片分镜本），不需要 CLI `actions` 单独跑。
- `actions` 的 `--min-action`（默认 1.5s）、`--max-action`（默认 10s）、`--analysis-fps`（默认 8）、`--min-visual-diff`（默认 0.10，0–1，越大切得越少）用于控制自动边界提议与静帧最小差异；标注边界不受这些默认值影响（只校验范围）。自动拆分是确定性的，可复现。
- `annotate` 接受旧 `segments` 结构，因此它是**逐动作语义标注**入口；改标注后再跑 `actions`（或直接 `match`/`search`，会自动重建）。`search --project P --query "…"` 也按动作候选返回。
- 阶段 1 确认前 `render-preview` 仍会报错；不要用任何方式绕过。可 `reject --project P --reviewer … --note …` 记录最终预演退回；保存分镜自动使阶段 1 回执 stale。

## 6. 文件、版本与验证

| 位置 | 说明 |
|---|---|
| `actions/action_bank.json/.html/.csv`、`actions/A####/{still,start,end,strip}.jpg` | **v1.2** 动作库：逐动作剪辑点与静帧 |
| `storyboard/storyboard.json` | 唯一可编辑分镜；每镜新增 `action_id/action_still`，`match.action_id`，可保留动作切点或手动调整 |
| `storyboard/storyboard.html`、`image-storyboard.png`、CSV/MD/SRT | 阶段 1 图文/图片分镜本（现在带动作编号） |
| `review/thumbs/S###.jpg` | 每镜缩略图；未手动改切点时=动作 `still.jpg` |
| `stage1_approval.json`、`review/stage1_decision.json` | 阶段 1 图片分镜确认回执（只解锁阶段 2） |
| `review/animatic.mp4`、`review/poster.jpg`、`review/review_manifest.json` | 阶段 2 动态预演（必须 stage1 有效后才可发布） |
| `approval.json`、`review/decision.json` | 最终确认回执（对应当前预览与 stage1） |
| `final/…mp4`、`final/verification.json`、`final_report.md`、`job_status.json` | 阶段 3 成片与 16 项实测 |

字段和 API 全量见 `docs/SCHEMAS.md`（已含 `actions`、`/actions/...` 路由、`/api/rematch` 的 `used_action_ids`、`long_count` 等）。

**验证**：`python -m unittest discover -s tests -t . -v` → **43 个 unittest 全部通过**（包含 `tests/test_actions.py` 4 项：静音谷值边界、动作库静帧/剪辑点/无视频残留、无标注自动动作、动作级评分/视觉属性/复用规避；`tests/test_hub.py` 新增准备中进度/禁止打开未完成项目；以及阶段门禁、FFmpeg 真实集成、Hub、Web、在线等）。`node --check` 通过 `ui/app.js` 与 `ui_hub/hub.js`；Impeccable 静态 detector 0 发现；ZIP 干净解压复跑 `doctor` + 43 tests 通过；浏览器 E2E 已实测：入口选文件夹 → 导入脚本/24 动作标注 → 阶段 1 动作库（24 卡片/24 still+strip）+无任何视频 → 确认阶段 1 → 生成动态预演 → 最终确认 → 自动成片 16/16 验收 → 回入口见阶段 3；Chrome 页面/控制台错误 0。v1.2.1 修复后在真实历史项目 `1222` 上验证：入口 can_open=true、`/api/state` 408 个动作/2 个镜头/阶段1待确认，Chrome 可正常呈现该检阅台。
- v1.2 浏览器自动验证副本：`projects/precut-hub-e2e-v12-final/20261223-133820-浏览器验收-阶段-1-图片分镜`。最终成片 `final/PreCut_final_1920x1080_30fps_8000k.mp4`：**21.0667s、632 帧、1920×1080、30fps、8004.7 kb/s、21,609,477 bytes、SHA-256 `1ef23ad8d60b45a345ea7b3ec37a99726c9baa829354d140c438bc1d47e72b09`**；内部审阅人 `hub-e2e …`，只作自动验证，**不是用户确认**。
- 阶段 1 演示由入口同款流程重建，位于 `projects/precut-demo/hub/`：8 镜/24 动作/21.05s；8 条素材、24 个动作都来自合成演示素材（`SYNTHETIC DEMO` 标识），仅生成阶段 1 图片/动作静帧；**未确认**、无 animatic/无成片。
- 合成源生成器 `examples/generate_demo_media.py`；标注 `examples/demo_media_manifest.json`；脚本 `examples/demo_script.md`。v1.2 演示脚本为每个动作写更具体的动作词（例如 S01 选到 A0001 的「黎明前 / 太阳初升」，而不是旧版仅靠素材级标签选到的其它动作）。

## 7. 安装与结构

复制整个 `precut` 到 `%USERPROFILE%\.dsh\skills\precut`（或对应 Skill 目录）；新会话会加载新 `SKILL.md`。ZIP 直接解压后运行 `scripts\precut.ps1`/`precut-app.cmd`。依赖 Python 3.10+、Pillow、numpy、FFmpeg/FFprobe（libx264/aac）；前端/HTTP 全用标准库。独立环境设 `PRECUT_PYTHON`、`PRECUT_FFMPEG`、`PRECUT_FFPROBE`。

```text
precut/
├─ SKILL.md                    # Agent 规范（v1.2：动作库/静帧/剪辑点、动作级匹配、三阶段门禁）
├─ README.md
├─ docs/                       # SCHEMAS.md、hub.png、folder-picker.png、editor-stage1.png、image-storyboard.png、final-cut.png
├─ scripts/                    # precut.ps1/.cmd/.sh、precut-app.cmd/.ps1
├─ precut/
│  ├─ actions.py               # v1.2：动作边界提议/标注、静帧、动作库 HTML/CSV、关键帧、视觉属性
│  ├─ matching.py              # v1.2：rank_actions 动作级评分、时长/视觉/主题/复用/双语扩展；历史 rank_candidates 保留兼容
│  ├─ cli.py                   # app/init/scan/annotate/actions/search/match/serve/approve-stage1/render-preview/approve/export-final/…
│  ├─ hub.py + ui_hub/         # 自选素材文件夹的项目入口
│  ├─ review.py + render.py + docgen.py
│  └─ ui/                      # 三阶段检阅台 + 动作库区块
├─ tests/                      # 43 个 unittest（含 test_actions.py、test_hub.py 进度状态）
└─ examples/                   # 合成演示生成器、逐动作标注、脚本
```

## 8. 已知边界（v1.2）

- **自动动作边界 ≠ 自动语义标注**。没有标注的素材，`actions` 只能根据镜头切换/运动安静谷值提议边界，并只给出亮度/色温/主色/运动等物理属性；「雨夜/咖啡/森林」这些语义必须靠逐动作读图标注（Agent/用户）或上传标注 JSON。没有标注时的匹配会维持低把握提示，不能保证准确。视频本身没有明显停顿（长镜头连续动作）时，自动提议可能得到较少/较粗的动作，可调 `--min-action/--max-action` 或写精确 `segments` 边界。
- 自动拆解的边界不保证符合你的“动作”语义（例如把镜头切换当动作边界、把两组连续动作合在一起）；**以你审阅/标注后的 `cut_in/cut_out` 为准**。动作库里的「用此动作」和「恢复动作切点」可以随时替换/恢复。
- 动作时长通常不是脚本最初写的目标时长；PreCut 用时长惩罚优先选最接近的动作，并明确给出 `short_clip`/`long_clip`（`overage`）。默认保留动作完整切点，不擅自把动作裁成目标长度；需要时在检阅台调倍速/入出点或改脚本目标时长。
- 匹配评分是透明启发式（词匹配 + 双语词群 + 可测视觉属性 + 时长/复用），不是训练出的语义模型；复杂隐喻、人物关系、剧情语境请逐镜人工核对或手动选动作。合成评测的 8/8 不代表你的真实素材也一定全对。
- 其余限制同 v1.1：素材为视频；不支持图片/音频/流媒体/DRM 输入、转场特效、花字、烧录字幕、TTS、BGM 混音、口型同步、AI 生成视频；只导出 SRT。在线检索依赖第三方且不解决许可；Windows 为当前实测平台；入口/检阅台只绑定 `127.0.0.1`。不要公开到非回环地址，不上传素材。
- 目录选择器/入口和阶段 1 演示的数据均为本地合成素材与内部自动验证；没有用户的真实素材成片。
