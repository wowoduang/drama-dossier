# 评估基线与导入来源

没有标准答案，改提示词、换模型、调规则都只是感觉。这套工具给出可以逐次对比的数字，并记录每个结果来自哪个模型、哪版提示词。

## 一、导入来源记录（`provenance.py`）

每次导入 AI 回答都会在档案的 `import_log` 里留一条记录，并给这次导入创建的对象打上 `import_id`：

```bash
python scripts/import_ai_review.py episode.dossier.json review.json --model "你实际用的模型名" --prompt-file work/episode.multimodal_ai_review_prompt.md
python scripts/interpretation_layer.py import episode.dossier.json answer.json --model "..." --prompt-file interpretation_prompt.md
python scripts/provenance.py episode.dossier.json            # 列出每次导入：模型、提示词哈希、回答哈希、产生的对象
```

- 记录：工具、类型、回答文件名与 SHA-256、提示词文件名与 SHA-256、模型、计数。`--model` 是你填什么记什么，程序不会推断；不填就记为“未记录”。
- **同一份回答不能不小心导入两次**：回答的 SHA-256 已经在档案里时，导入会被拒绝（否则每个事件都会重复一份）。确实要重复导入请加 `--allow-duplicate`，记录里会注明。
- 提示词哈希相同、模型不同，就是在比模型；模型相同、提示词哈希不同，就是在比提示词。
- 导入记录不是待审核对象，不进审核队列。早于此功能的导入没有记录，对应对象没有 `import_id`，评估时归入“未记录来源”。

## 二、评估（`evaluate_dossier.py`）

### 1. 写标准答案（`gold.json`）

```bash
python scripts/evaluate_dossier.py template --dossier episode.dossier.json > gold.json
```

由**人对照原片独立标注**，不是修改 AI 的输出——如果拿 AI 的结果当底稿去改，标准答案会被它带偏，评估就会偏向这次的 AI。内容：

| 部分 | 写什么 |
|---|---|
| `events` | 这一集真正发生的事：`gold_id`、`time_sec`、一句话 `action`、可选 `actors`、`quote`，`importance: key` 标出剧情绕不开的关键事件 |
| `characters` | 人物名和别名 |
| `causal` | 因果对（用 `gold_id`），可注明类型 |
| `sequences` | 你认为的段落起止（用于量边界误差） |
| `negatives` | AI 曾经说错、或你确认从未发生的陈述（带大致时间）——用来统计“确认的幻觉” |

规模：先标 2–3 集、每集 30–60 个事件，比标一整季要有用得多。关键事件要标得严，次要事件可以少标。

### 2. 运行

```bash
python scripts/evaluate_dossier.py run episode.dossier.json gold.json --out report.json
python scripts/evaluate_dossier.py run ... --status PASS            # 只评估已人工通过的部分
python scripts/evaluate_dossier.py run ... --by-import              # 按导入来源（模型/提示词）分别统计
python scripts/evaluate_dossier.py run ... --import-id IMP_xxxx     # 只评估某一次导入产生的事件
python scripts/evaluate_dossier.py run ... --min key_recall=0.8 --max hallucination_rate=0.05   # 不达标退出码为 3
```

### 3. 看懂数字

| 指标 | 含义与注意 |
|---|---|
| 事件召回 / **关键事件召回** | 标准答案里的事件被找到多少；优先看关键事件 |
| **精度下限** | (匹配上的 + 人工确认正确的) ÷ 评估的事件数。**只是下限**：标准答案不可能穷尽，没匹配上的预测事件是“未验证”，不是“错” |
| **确认的幻觉** | 只算两类：命中 `negatives` 的陈述，和你在裁定里标为 `wrong` 的事件 |
| 疑似重复 | 与已匹配事件时间相近、描述相似的未匹配事件（常见于重复导入） |
| 时间误差 | 匹配上的事件与标准答案的时间差，中位数 |
| 台词 | 原样正确 / 部分 / 错 / 漏记 / 事件没找到；比对不看标点和大小写 |
| 人物 | 召回；**拆分**（一个人被记成多个）；**合并**（多个人被记成一个） |
| 因果 | 标准答案因果对的召回；类型正确率；两端事件都匹配上的因果边的精度下限 |
| 结构 | 段落边界与标准边界的平均误差，以及 20 秒内的比例 |
| 审核逃逸率 | **已 PASS 的对象里，确认是错的占多少**——衡量人工审核有没有把住关 |
| 按确定性 | 各确定性等级的匹配/确认错误/未验证数量；看 `F1_DIRECT` 是否真比 `I3_SPECULATIVE` 更可靠 |

### 3.5 匹配的局限与人工裁定

事件匹配用的是**字面相似度加时间**（字符与双字重合，默认相似度 ≥ 0.35、时间 ±20 秒），看不懂同义转述：“两人联手”对不上“丁与戊结盟”。所以：

```bash
python scripts/evaluate_dossier.py run dossier.json gold.json --emit-adjudication adj.json
# 打开 adj.json：把 matches 里的 null 改成对应的事件 ID（保持 null 表示确实漏了）；
# 确认是错的事件放进 wrong；正确但标准答案没列的放进 valid_extra
python scripts/evaluate_dossier.py run dossier.json gold.json --adjudication adj.json --out report.json
```

裁定文件**每次运行都复用**，所以跨次运行的数字可比。被你判为 `wrong` 的事件不会再被自动匹配。

### 4. 对比两次运行

```bash
python scripts/evaluate_dossier.py compare report_before.json report_after.json     # 有退步时退出码为 3
```

指标有方向（召回越高越好，幻觉率、边界误差越低越好）。比较要在**同一份标准答案、同一份裁定文件**下做，否则数字不可比。典型做法：同一集，分别用提示词 A、B 拿到回答，导入到两份档案副本（或同一份档案但各带 `--model`/`--prompt-file`），再分别评估。

## 局限

- 标准答案由人写，质量决定评估的上限；只标了几集的结论，不能外推到所有片子。
- 精度是下限，幻觉率是确认的下限；没有被你标出来的错，这里看不见。
- 字面匹配会漏掉同义转述，漏掉的会让召回偏低、让“未验证”偏高——用裁定补上，不要因此调低相似度阈值去凑数字。
- 这些数字用来比较两次运行，不是对一部片子“理解得有多对”的绝对评分。
