# 解读层工作流（结构段落与观众体验曲线）

解读层回答"这一集的结构怎么搭、观众体验怎么起伏"，与事实层（事件、证据、因果）严格分开：

| | 事实层 | 解读层 |
|---|---|---|
| 内容 | 谁在何时做了什么，证据是什么 | 段落功能、信息释放、节奏、观众体验强度 |
| 对象 | events / evidence / causal_edges … | `sequences` / `audience_curve` |
| 可信度机制 | 证据 ID + 确定性等级 + 审核 | 必须引用事实；`source`、`locked`、审核状态 |
| 能否反向修改对方 | — | 不能；解读不得改动事实 |

## 规则

1. **解读必须锚定事实。** `sequences.event_ids`、`audience_curve.event_ids / sequence_ids` 只能引用档案里已存在的 ID。AI 回答引用了不存在的 ID，该条整条拒收。
2. **解读不能先于事实通过。** 对象标为 `PASS` 时，所引用的事件必须已经是 `PASS`；曲线点还要求所引用的段落已 `PASS`。`add_review` 在改动任何数据之前拒绝，`validate` 也会报错。`PASS` 必须填写审核者。
3. **AI 不能自批。** 导入时一律 `source=ai`、`locked=false`、`review_status=UNREVIEWED`；回答里自带的审核状态、锁定、来源和 ID 全部忽略。
4. **人工成果受保护。** `locked=true`、`source=manual` 或已 `PASS` 的对象，任何导入模式都不会覆盖或删除。
5. **事实纪律写进提示。** `I2_PLAUSIBLE/I3_SPECULATIVE` 事件在 summary 里必须用推测措辞；非 `actual` 模态（回忆、想象、威胁……）不得写成已发生。

## 字段

**sequence（结构段落）**：`start_sec/end_sec`、`title`（具体事件标题）、`summary`、`position`（结构位置）、`function`（段落功能）、`primary_storyline_id/storyline_ids`、`event_ids`、`evidence_ids`、`key_beats`（带时间码的节拍）、`information_control`、`rhythm`、`confidence`。

`position` 与 `function` 是两个独立维度：前者说段落在整集形状中的位置（开场、发展、转折、高潮、收束、尾声），后者说它起什么作用（铺垫、冲突、升级、揭示、反转、反应、过渡、收束、情感节拍）。

**audience_curve 点**：`time_sec`、`intensity`（0-100，观众即时投入程度）、`valence`（-100 到 100，情绪方向）、`emotion_type`、`rhythm_role`、`importance`、`title`、`description`、`sequence_ids`、`event_ids`。

强度不是开心程度，也不是情节重要性：安静但揪心的戏是高强度、低或负 valence。音量和镜头切换不是强度依据。

完整字段和枚举见 `references/interpretation-schema.json`；示例回答见 `examples/interpretation.example.json`。

## 流程

```bash
# 1. 根据档案事件生成任务提示（含身份回显要求、事件表、剧情线、枚举）
python scripts/interpretation_layer.py prompt episode.dossier.json interpretation_prompt.md

# 2. 把提示、字幕和必要的关键帧交给 AI（本程序不上传任何文件），保存回答为 answer.json

# 3. 导入为待审核候选
python scripts/interpretation_layer.py import episode.dossier.json answer.json --mode append

# 4. 看覆盖率、空档、段外事件和曲线形态告警
python scripts/interpretation_layer.py report episode.dossier.json

# 5. 人工审核（先事实，后解读）
python scripts/dossier_v3.py review episode.dossier.json SEQ_xxx --status PASS --reason "核对原片" --reviewer 你的名字
```

## 导入时的检查

| 检查 | 行为 |
|---|---|
| 身份回显 | 回答必须带 `episode_identity`；`episode_id`、`source_version`（双方都有时）、时长（超出 max(5s, 1%)）不一致则整体拒绝，档案不变。缺少回显默认拒绝，需显式 `--allow-missing-identity`。标题不一致仅警告 |
| 宽松 JSON | 先严格解析，失败后才尝试去除代码块外文字、尾逗号、弯引号；修复结果必须能解析才被接受 |
| 时间格式 | 接受秒数、`mm:ss`、`hh:mm:ss`、`12:30.5`；超出时长 ≤2 秒自动截到片尾，更多则拒收该条 |
| 逐条拒收 | 缺 title/summary、段落过短、强度越界、未知 emotion_type、未知事件/证据 ID：只拒收该条，其余照常导入，并列出原因 |
| 全部被拒 | 整体报错，不写入任何内容 |
| 事务性 | 任何失败都不改动档案 |

导入后给出非阻断告警（疑似偷懒或机械切分）：段落数偏少、段落时长几乎相等、时间轴覆盖率 < 60%、曲线点数过少或过多、曲线平线、强度单调上升、缺少回落或上升、没有峰值点、曲线只落在前半段。`report` 另会列出不在任何段落内的事件，以及事件数相对时长偏少的提示。

## 写入模式

| 模式 | 行为 |
|---|---|
| `append`（默认） | 追加全部通过校验的条目 |
| `fill-empty` | 段落：已被现有段落覆盖超过 20% 的跳过；曲线点：离现有点不足 5 秒的跳过 |
| `replace` | 删除现有**未受保护**的对象再写入新的；与受保护对象重叠的新条目跳过。被删段落仍被保留曲线点引用时，自动移除失效引用并提示 |

## 字幕版本闸门

`multimodal_scan.py` 会在扫描结果里记录 `subtitle_gate`：字幕最后一条比影片晚结束超过 `min(360s, 影片时长)` 时标为疑似拉错版本并在终端警告。也可单独检查：

```bash
python scripts/interpretation_layer.py check-subtitle subtitle.srt --duration 2700   # 疑似错版时退出码为 3
```

## 视觉审核结果的身份回显

`multimodal_scan.py` 生成的 AI 审核提示现在要求回答原样回显 `scan_identity`（视频文件名与时长）。`import_ai_review.py` 在回答带有 `scan_identity` 或 `episode_identity` 时核对其与当前档案是否一致，不一致则拒绝；没有回显的旧回答仍可导入，但会提示。

## 网页审核页

```bash
python scripts/serve_review.py        # 然后打开 /web/interpretation.html
```

载入含 `sequences` / `audience_curve` 的档案：上方是结构段落条，下方是观众体验强度曲线，颜色表示审核状态；点击任一段落或曲线点会跳到原片对应时间，并列出它所依据的事件（含原句、确定性、审核状态）。

- 审核规则与命令行一致（`web/interpretation-review.js` 与 `add_review` 有契约测试）：PASS 必须填审核者、所依据的事件已 PASS、曲线点所引用的段落已 PASS；网页额外要求勾选"已回看连续原片"。依赖未满足时页面直接列出缺什么。
- 可以直接修改标题、总结、枚举字段、强度和情绪方向；只提交被改动的字段，改动后对象视为人工成果（`source=manual`），不会被 AI 重新导入覆盖。事件引用、审核状态、来源、ID 等字段不允许在页面里改。
- 数据只在浏览器里处理，导出的是档案副本；页面不联网。

## 边界

- 解读层只是候选；是否可用于剪辑或后续文案由人工审核决定。
- 审核既可用 `dossier_v3.py review` / `queue`，也可用网页工作台（见下）。
- `schema_version` 未提升：两个集合是可选的，旧档案无需迁移即可通过校验。
