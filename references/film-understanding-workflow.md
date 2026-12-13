# 影片理解与多轮反馈（文件交换版）

本流程复用 `multimodal_scan.py` 生成的 JSON；本地生成分段提示及进度，用户将提示、字幕、联系表和需要的连续视频片段交给 AI，再将回答保存为 UTF-8 文本导入。程序不调用 AI，也不自动上传影片。缺少连续画面时，AI 应标明无法确认的内容。

```bash
python scripts/film_understanding.py init work/episode.multimodal.json work/understanding --segment-sec 300
python scripts/film_understanding.py materials work/understanding --choice skipped
```

若要审核材料，将第二条改为 `--choice reviewed --note "已检查字幕、关键帧及片源"`。选择 skipped 只表示跳过，不代表材料已核实。

为每段依次生成提示，将提示及相关片段交给支持该输入的 AI，保存回答为文本：

```bash
python scripts/film_understanding.py prompt work/understanding S0001 work/prompt-1.txt
python scripts/film_understanding.py answer work/understanding S0001 work/answer-1.txt
python scripts/film_understanding.py review work/understanding S0001 --decision revise --reason "人物关系不清楚"
python scripts/film_understanding.py followup work/understanding S0001 work/followup-1.txt --question "请核对人物关系并给出证据时间"
python scripts/film_understanding.py answer work/understanding S0001 work/answer-2.txt --feedback "请核对人物关系并给出证据时间"
python scripts/film_understanding.py review work/understanding S0001 --decision satisfied --reason "本段内容符合需求"
python scripts/film_understanding.py status work/understanding
```

每次输入新的 AI 回答会创建新的轮次；上一轮满意度不会自动沿用。可不限定轮数重复提问。随后为所有分段重复；状态里有结果表示收到文本，不证明 AI 实际看过全部画面。

生成整片综合提示，再将它交给 AI；`FILM` 表示整片报告，可与分段一样反复审核、反馈：

```bash
python scripts/film_understanding.py synthesis-prompt work/understanding work/film-prompt.txt
python scripts/film_understanding.py answer work/understanding FILM work/film-answer.txt
python scripts/film_understanding.py review work/understanding FILM --decision revise --reason "缺少伏笔回收"
python scripts/film_understanding.py followup work/understanding FILM work/film-followup.txt --question "核对伏笔并说明证据"
python scripts/film_understanding.py answer work/understanding FILM work/film-answer-2.txt --feedback "核对伏笔并说明证据"
python scripts/film_understanding.py review work/understanding FILM --decision satisfied --reason "报告符合需求"
python scripts/film_understanding.py aggregate work/understanding work/film-results.json
```

汇编输出保留缺失段落和当前满意状态，满意只是用户对报告的评价，不会把剧情事实自动标为 PASS。状态及报告均需人工审查；没有经过真实影片端到端验证。分集档案仍由现有 `import_ai_review.py` 等流程导入与审核，本功能不修改事实库。输出文件与轮次均禁止覆盖；扫描文件更改会要求建立新会话。工具不会自动截取或上传原片，也不能保证 AI 对每帧的覆盖。


## 本地分段材料包与过期提示

```bash
python scripts/film_understanding.py prepare work/understanding S0001 work/package-1 --include-video
```

该命令在新文件夹生成提示、对应关键帧、时间映射清单和本地分段 MP4；不上传文件。视频片段的时间须加上 manifest 中的 `video_start_offset_sec` 才是原片时间。扫描数据附带原片 SHA-256 时会验证；未附带时清单会标注未验证，用户需确认片源版本。字幕源仍需按提示另行提供；未找到的关键帧列入 missing_frames。省略 `--include-video` 只打包提示和已有关键帧。

综合提示生成时记录各段结果版本。任何分段结果在此后发生变化，整片报告会标记 `film_report_stale`，之前的满意状态不再有效；需重新生成综合提示并请 AI 更新整片报告。已有旧报告不会被覆盖。


## 分段边界吸附

等长分段按时钟切，常常切在一句对白或一个镜头的中间：上一段的 AI 只读到半句，下一段又从后半句开始。`init` 现在默认先按等长计划，再把每个切点在小窗口内挪到更合适的位置：

1. 字幕/转录两句话之间的停顿（尽量不落在任何一句之内）；
2. 音频低能量窗口；
3. 镜头切换（用 `--include-video` 裁出片段时，起点更干净）。

```bash
python scripts/segment_boundaries.py work/episode.multimodal.json --segment-sec 300      # 只预览，不建会话
python scripts/film_understanding.py init work/episode.multimodal.json work/understanding --segment-sec 300
python scripts/film_understanding.py init ... --no-snap                                   # 回到等长分段
python scripts/film_understanding.py init ... --snap-window 30                            # 自定义吸附窗口
```

- 窗口默认 `min(60 秒, 分段时长的 20%)`，显式指定的窗口最多取分段时长的 45%；任何分段不短于目标时长的一半（最后一段除外）。
- 打分：停顿长度（封顶 6 秒）、是否在镜头切换上、离理想切点的距离；落在对白中间有重罚，只有窗口内完全没有停顿时才会发生。
- 最后一段短于目标时长的 25% 时并入前一段（仅在吸附模式）。
- 扫描结果没有任何镜头、静音或字幕线索时，结果与旧版等长分段完全一致，`session.json` 的 `segmentation.mode` 为 `fixed`。
- 吸附计划写入 `session.json` 的 `segmentation`（每个边界的理想位置、实际位置、位移、依据、是否仍在对白中间）；`segments` 的字段形状不变。
- 某个边界只能落在对白中间时，相邻两段的提示会各加一句提醒，并在计划的 `warnings` 中列出。

吸附只改变"在哪里切"，不判断剧情含义；不会改动任何事实。

## 对白密度

```bash
python scripts/dialogue_density.py work/episode.multimodal.json --window 60
```

按时间窗口统计字幕/转录的文字量（CJK 每字 1 个单位，拉丁词每词 2 个单位，称"字当量"）和字幕在屏时间占比，并分为：

| 类别 | 默认条件 | 提示给 AI 的要求 |
|---|---|---|
| 对白为主 | ≥ 160 字当量/分钟 | 逐条核对说话人；字幕只证明文字出现；不要只复述台词 |
| 对白与画面并重 | 介于两者之间 | 同时核对字幕和画面 |
| 画面为主 | ≤ 40 字当量/分钟，或字幕在屏占比 ≤ 12% | 文字少不代表没事发生；优先依据连续画面逐镜头描述 |
| 无法判断 | 没有字幕/转录，或字幕在本段开始前已结束且离片尾 ≥ 60 秒 | 自行从音轨确认对白；不要把“没有字幕”理解为“没有对白” |

`prompt`、`prepare` 与 `status` 会自动带上每段的密度档案（含安静窗口，即 ≥ 8 秒没有文字的区间）。

重要限制：这衡量的是**文本轨道**，不是画面信息量，也不是真实的说话量。硬字幕若没有转录/OCR 成文本，不会出现在统计里；字幕缺失或提前结束时统一判为“无法判断”，不会被当成“画面为主”。阈值是未经真实影片校准的经验默认值，写在 `dialogue_density.py` 顶部的常量里，可按片源调整。


## 硬字幕 OCR 接入主流程

古装、方言、多人抢话的片子，语音转录常常错得没法当证据，而画面上烧着的官方字幕是准确的。`subtitle_ocr.py` 从画面逐帧识别硬字幕：

```bash
pip install -r requirements-optional.txt                       # numpy、opencv-python-headless、rapidocr-onnxruntime
python scripts/subtitle_ocr.py episode.mp4 --out-dir work/subs   # 白字字幕用默认 rec 模式；黄字/双行用 --mode det
python scripts/multimodal_scan.py episode.mp4 --subtitle work/subs/episode.subtitle.json
```

- 输出 `<视频名>.subtitle.json`（`[{start,end,text,conf}]` 列表，格式不变，`query.py`、`fix_typos.py`、`relation_scan.py` 继续读它）、`.subtitle.srt`，以及新增的旁路文件 `.subtitle.meta.json`（来源、引擎、参数、覆盖率、低置信度条数）。
- 扫描结果记录 `subtitle_origin=hard_subtitle_ocr`、`subtitle_stats`，每条 `transcript_segment` 线索带 `ocr_confidence`；AI 审核提示会明确说明字幕来自 OCR、可能错认形近字，关键台词要对照原帧。
- `batch_media_scan.py` 会优先找 `<视频名>.subtitle.json`。
- 覆盖率低于 15% 时命令行会警告：可能这部片没有硬字幕，或需要调整 `--sub-ratio`、`--white-thresh`、`--mode det`。
- 纯逻辑（合并、统计、写文件）不依赖 cv2/numpy，可在没装依赖的环境里导入和测试。

OCR 也会错认形近字（旨/冒、敕/教）。它比语音转录准得多，但仍然是识别结果，不是已核实的原话。

## 台词落地核对

AI 写入事件的 `quote` 此前没有任何环节核对它是否真的出现过。

```bash
python scripts/quote_grounding.py episode.dossier.json --scan work/episode.multimodal.json
python scripts/quote_grounding.py episode.dossier.json --subtitle work/subs/episode.subtitle.json --json > grounding.json
```

对事件和人物状态里的每条原句，在字幕/转录/OCR 文本中（默认容许 ±8 秒）查找：`GROUNDED`（原样出现）、`FUZZY`（近似，可能是 OCR/ASR 错字或转述）、`MISTIMED`（别处能找到，附实际时间和偏差）、`NOT_FOUND`、`NO_TRACK`（没有文本轨，不判断）、`TOO_SHORT`。**已 PASS 却找不到支撑的台词排在最前**，因为那是人签过字的。

只报告，不改档案；`--strict` 在存在 `NOT_FOUND`/`MISTIMED` 时退出码为 2。`NOT_FOUND` 不等于一定错：台词可能没有字幕，或是画面文字。

## 风险分级审核队列

```bash
python scripts/review_priority.py episode.dossier.json [--grounding grounding.json] [--tier P0] [--sample-rate 0.2]
```

只用结构信号给未解决的对象排序，不靠关键词猜“死亡”“反转”：没有证据（+3）、证据质量全是 low 或只有 ASR/推断、确定性等级（I2/I3/X）、非 actual 模态、身份未确认的人物、被多少对象引用、**已通过审核的对象依赖它**（+2）、处在多少条强因果边上、台词核对失败。

分级：`P0` ≥ 6 必须审；`P1` ≥ 3 应当审；`P2` 低风险，按对象 ID 与集号做可复现抽样（默认 20%）进入抽检；`BLOCKED` 是暂时不能 PASS 的解读对象，并写明原因。把它与 `quote_grounding.py --json` 的结果结合，台词核对失败的对象会被提到前面。

## 理解覆盖度报告

```bash
python scripts/understanding_report.py episode.dossier.json --scan work/episode.multimodal.json
```

回答“这一集的档案还薄在哪里”：

- **盲区**：连续 ≥ 120 秒没有任何事件的区间，并结合对白密度区分：字幕里有大量对白却没有事件（很可能漏记了对白事件）、以画面为主且没有事件（画面事件需要视觉审核）、无法判断（没有字幕或字幕提前结束）。
- 没被任何对象引用的人物、没有事件的场景和剧情线、不在任何因果边上的事件、没有证据的事件。
- 审核通过比例、证据与确定性分布、结构段落的时间轴覆盖。

这些是继续查看的线索，不是结论：安静的区间也可能确实没有事件。

对白密度对跨越字幕轨末尾的区间也做了处理：窗口大部分落在字幕轨之外时判为“无法判断”，否则只按字幕轨覆盖的那部分判断，不会把缺失的字幕当成安静的画面。

对白密度不会对不足 10 秒的区间做分钟外推：这样短的窗口判为“无法判断”，片尾的碎窗口并入前一个窗口，过短的分段没有密度档案。
