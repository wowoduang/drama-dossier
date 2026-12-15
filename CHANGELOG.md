# Changelog

## v4.6.2 档位扩到 2–15 分钟

- `highlight_engine.py` 新增 `2m / 8m / 10m / 15m` 档（原有 `30s / 60s / 3m / 5m` 保留，共 8 档，覆盖 30 秒到 15 分钟）。新档均为 `story` 策略，越长的档权重越偏向 `importance` 与 `standalone`，越不依赖单点冲突。
- 目标时长改为唯一来源：`PRESET_TARGETS` 由 `PRESETS` 派生，`series_compiler.py` 直接引用，不再各自维护一份 `{"30s":30,...}` 映射；`--preset` 的可选值也随之扩展。
- `web/workbench.html` 的档位按钮与内嵌 `PRESETS` 同步补上四个新档。
- 测试：新增档位完整性用例（覆盖 2–15 分钟、每档权重和为 1、维度齐全、策略合法、与 `series_compiler` 的目标值一致）。
- 档位只是参考上限；实际成片时长仍由精彩片段本身决定，不按秒数凑内容（既有规则未变）。

## v4.6.1 合并后加固（实片验证反馈）

- 修复 `skill.zip` 的跨平台字节差异：`zipfile` 在 Windows 上默认 `create_system=0`、其他平台为 3，导致同样内容的包在 Windows 与 Linux 上每个条目的字节都不同，CI 的“包与源码一致”闸门会对任何 PR 失败。`build_release.py` 现固定为 3，并有测试（模拟不同平台构建，字节必须完全相同）。
- 为 OCR 与 FFmpeg 兼容修复补上测试：`rec_text_score` 的两种输出形状与垃圾输入、`ffmpeg_compat` 的探测逻辑（旧版、新版、未知、无 ffmpeg、缓存）、以及用真实 ffmpeg 的往返验证；`rec_text_score` 现在要求文字必须是字符串。444 项测试在 FFmpeg 7.1 与 9.0.2 上各通过一次（7.1 走旧参数并打印弃用提示，9.0.2 走 `/` 前缀）。
- 独立复核：在 150 秒实片上用 7.1 与 9.0.2 各跑一遍扫描→分段吸附→对白密度→渲染，两版的分段计划、峰值/静音计数一致，成片均为 25.0 秒；四项关键修复的变异检查（打包 `create_system`、OCR 输出形状、短窗口外推、执行探测）都会被现有测试抓到。4.2.2 低于支持范围，3 项渲染用例失败，已在文档中标注。
- 修复对白密度的短窗口失真：不足 10 秒的区间不再按分钟外推（实片上最后 1.32 秒的窗口曾被外推成 336 字当量/分而误判为“对白为主”）；片尾碎窗口并入前一个窗口；过短的分段不提供对白密度。

## v4.6.0 可衡量的理解：评估基线与导入来源

- 新增 `evaluate_dossier.py`：对照人工标注的标准答案，给出事件召回（含关键事件）、精度下限、确认的幻觉、疑似重复、时间误差、台词正确率、人物拆分/合并、因果召回、段落边界误差、审核逃逸率与按确定性分布；支持按导入来源分别统计、两次运行对比（有退步时退出码 3）、阈值门禁。精度明确只是下限，歧义用一次性的人工裁定文件固定，保证跨次运行可比。
- 新增 `provenance.py` 与档案字段 `import_log`：每次导入记录工具、回答与提示词的 SHA-256、模型（由用户填写，不推断）与计数，并给本次创建的对象打 `import_id`；同一份回答重复导入会被拒绝（`--allow-duplicate` 可放行并注明）。`import_ai_review.py` 与 `interpretation_layer.py import` 新增 `--model`、`--prompt-file`、`--allow-duplicate`。
- `import_log` 不是待审核对象，不进入审核队列、风险队列和覆盖报告。
- 新增 `references/evaluation-guide.md`、`examples/gold.example.json` 与 `tests/test_provenance.py`、`tests/test_evaluate_dossier.py`。

## v4.5.0 理解可信度：OCR 接入、台词落地核对、风险审核队列、盲区报告、解读层审核页

- `subtitle_ocr.py` 接入主流程：保持 `.subtitle.json` 列表格式不变（`query.py`/`fix_typos.py`/`relation_scan.py` 仍可读），新增旁路 `.subtitle.meta.json`；`multimodal_scan.py` 记录 `subtitle_origin`/`subtitle_stats`、给线索加 `ocr_confidence`，AI 审核提示说明字幕来自 OCR；`batch_media_scan.py` 优先找 `.subtitle.json`；cv2/numpy 改为惰性导入，纯逻辑可脱离依赖测试；依赖写入 `requirements-optional.txt`。
- 新增 `quote_grounding.py`：核对事件与人物状态里的原句是否真的出现在字幕/转录/OCR 文本中（GROUNDED/FUZZY/MISTIMED/NOT_FOUND/NO_TRACK/TOO_SHORT），已 PASS 却无支撑的排在最前；只报告不改档案。
- 新增 `review_priority.py`：用结构信号（缺证据、确定性、模态、人物身份、被引用情况、已通过对象的依赖、强因果边、台词核对结果）把未解决对象分为 P0/P1/P2/BLOCKED，P2 按对象 ID 可复现抽检；不使用关键词猜测。
- 新增 `understanding_report.py`：盲区（结合对白密度区分“漏记对白”与“画面事件待审”）、未被引用的人物、无事件的场景与剧情线、因果孤立事件、审核与证据分布。
- 新增网页 `web/interpretation.html` 与共享模块 `web/interpretation-review.js`：时间轴上看结构段落与观众曲线，点击跳转原片，核对所依据的事件，修改并审核；与 `add_review` 有 Node 契约测试。人工修改过的解读对象自动记为 `source=manual`，不会被 AI 重新导入覆盖（`add_review` 同步）。
- 修正对白密度：窗口大部分落在字幕轨之外时判为“无法判断”，不再把缺失字幕误判为“画面为主”。

## v4.4.1 影片理解：分段边界吸附与对白密度

- 新增 `segment_boundaries.py`：`film_understanding.py init` 默认把等长分段的切点在小窗口内吸附到字幕停顿、低能量音频或镜头切换处，尽量避免切在一句对白中间；吸附计划记录在 `session.json` 的 `segmentation`；`--no-snap` 回到等长分段；没有任何线索时与旧版结果完全一致；最后一段过短时并入前一段（仅吸附模式）。
- 新增 `dialogue_density.py`：按窗口统计字幕/转录的字当量与在屏占比，分为对白为主/并重/画面为主/无法判断；没有字幕或字幕提前结束时判为“无法判断”，不会当成“画面为主”。
- `prompt`、`prepare`、`status` 带上每段的对白密度档案，并按类别给 AI 不同的取证提示；边界无法避开对白时，相邻两段提示各加一句提醒。
- 新增 `tests/test_segment_boundaries.py`、`tests/test_dialogue_density.py`。

## v4.4.0 解读层：结构段落与观众体验曲线

- 新增可选集合 `sequences`（结构段落）与 `audience_curve`（观众体验曲线），明确为解读而非事实：必须引用已有事件，不得修改事实，且不能先于所依赖的事实通过审核；`add_review` 在改动数据前拒绝，`validate` 同步校验。
- 新增 `interpretation_layer.py`：生成任务提示、导入 AI 回答（强制 `source=ai`/`UNREVIEWED`，忽略自带审批与 ID）、`append/fill-empty/replace` 写入模式（人工、锁定、已通过的对象受保护）、覆盖率与形态告警报告。
- 新增 `import_checks.py`：身份回显校验、宽松 JSON 解析、时间码解析、覆盖空档、机械等分与偷懒检测、字幕版本闸门。
- `import_ai_review.py` 在回答带 `scan_identity`/`episode_identity` 时核对所属集；`multimodal_scan.py` 提示要求回显身份，并记录 `subtitle_gate`。
- 新增 `references/interpretation-schema.json`、`references/interpretation-layer-workflow.md`、`examples/interpretation.example.json` 与 51 项测试。

## 影片理解材料包与版本追踪

- 新增本地分段视频、关键帧和提示材料包，保留原片时间偏移及可用的源文件哈希校验。
- 综合提示记录分段版本；后续分段改变时整片报告标记过期并撤销当前满意状态。


## 影片理解工作流

- 新增可选择的材料审核、分段提示、手动导入 AI 回答、多轮反馈及满意度记录。
- 新增整片汇总提示及结果汇编，明确缺失段落，不将满意度转换为事实审核通过。


## v4.3.2

- 修复剪辑边界建议始终不移动的问题，保留事件、已有字幕和人物状态证据，发现已有截断时标记人工复核。
- 修复旧版 FFmpeg 不支持新滤镜文件参数导致渲染失败的问题。


## v4.3.0

- 新增可选人物状态及显式状态变化模型，覆盖目标、认知、处境、关系、外显反应和行动结果；沿用 dossier schema 3.5 与 SQLite 原有完整 JSON 投影，无需新建状态数据库。
- 新增候选事务式导入、连续原片审核确认、人物/事件/证据/认知依赖快照及状态审核页；心理解释保留但不进入自动选材。
- 新增截止集与集内时间受限的主角轨迹、状态冲突提示、身份可见性证据检查；替换分集后重开旧可见性声明并留审计。
- 新增保留变化两端的整组素材编译，沿用 v4.2 版本批准与渲染复核；导演及故事弧提示保留人物状态上下文和来源标识。
- 新增状态模型/审核、浏览器与 Python 契约、无未来信息泄露、冲突/过期/身份映射及真实状态素材渲染测试。
- 更新字段说明、JSON Schema、全待审虚构示例与完整操作流程。
- 验证：156 项测试全部通过（含真实状态素材渲染）；Python 与 12 处 Web JavaScript 语法检查通过，完整 ZIP 校验通过。


## v4.2.0

- 完整连续性审核契约：追加审核者、理由、时间、前后状态和关联内容快照；兼容旧历史但禁止无审计 PASS 自动进入导演编排。
- 导演引擎读取审核通过的正反打、反应、对话及动作连续候选，严格限制同集事件/证据和既有素材窗口，保留来源与风险。
- 新增 A/B、增删/顺序/时间差异、版本比较页面和逐 clip 选择合并，所有新版本待审且输出不覆盖。
- 新增带项目指纹的反馈返工、未解决问题阻塞、版本审计批准和两个渲染器的过期/未审拦截。
- 新增渲染复核编排、成片时间轴/关键帧、黑场/静音问题回溯；语义重复、字幕与突兀切换保留人工审核边界。
- 新增浏览器审核导出与 Python 消费的契约测试，以及真实版本渲染、关键帧与检测回溯测试。
- 新增可复现完整 ZIP 构建及回归/语法/归档检查脚本。
- 验证：基线 104 项、新版 128 项测试全部通过（含真实 FFmpeg）；Python 与 10 处 Web JavaScript 语法检查通过，完整 ZIP 校验通过。


## 3.8.0

- 新增 `series_search.py`：强制指定截止集数的剧透安全检索，按分集本地记录构建检索文档，避免全剧合并身份/后期别名倒灌到早期观看视角。
- 新增 BM25 + 中文字符 n-gram 检索和保守领域同义词；提供截止集数受限的 ChatGPT 查询扩展提示。明确本版未使用向量 embedding。
- 新增人物视角筛选；角色认知只使用已审核、时点有效的记录，默认不把角色私有认知混入普通观众视角；指定全局人物视角还必须通过截止集之前的身份可见性声明。
- 新增 `series_visibility.py`：人工声明人物、剧情线、伏笔或跨集因果何时对观众可见；必须提供不晚于声明集、且直接关联实体的证据，并写入审计。
- 新增 `series_search_server.py` 和 `web/series-search.html`：本地截止集数检索界面/API，强制填写 as-of。
- 新增 `dedupe_clips.py`：基于同源时间重叠、FFmpeg 灰度 dHash 多帧相似度、文本/台词 n-gram 的重复素材候选检测。
- 新增 `web/dedupe-review.html`：人工审核相似素材，导出剪辑项目副本；检测器不自动删除、禁用或改动剧情事实。
- 新增剧透边界、未来别名隔离、检索扩展提示限制、可见性证据归属、dHash 多帧匹配与人工去重策略测试。


## 3.7.0

- 将跨集剪辑提升为“故事弧编译”：使用明确叙事角色、事件 ID、证据引用和连续性依据构建 setup→peak→reaction→payoff 等完整故事计划。
- 新增 `story_arc_compiler.py make-prompt`：按人物/关系/剧情线/伏笔扩展已审核剧情线上下文，并带入一跳因果邻居、分集故事弧、关系历史及人物/观众认知状态，供 ChatGPT 规划。
- 加强叙事计划校验：连续性边必须连接计划中实际选择的事件；片段证据必须属于该段所选事件；不允许将 imagined/hypothetical 当作现实事件。
- 加强发布门槛：缺失叙事角色、未审核事件/段落/因果边、未解除风险、关键角色缺少证据或要求的认知覆盖不足，均阻止 `release_ready`。
- 每个剪辑片段新增 `knowledge_gap_flags`，识别观众先于角色知道、角色先于观众知道的信息差；未来认知不会倒灌到早期事件。
- 更换分集 dossier 后，触及该集的已通过跨集因果边自动重开为 `NEED_EVIDENCE` 并写入审计。
- 新增 `story-arc-workbench.html` 计划审核、理由记录、段落顺序调整和导出；全剧记忆页增加人物认知与跨集因果浏览；跨集剪辑工作台显示叙事角色与认知差异。
- 新增故事弧计划 JSON Schema、示例和操作流程文档。
- 新增认知时间不倒灌、证据归属、因果审核、缺失角色、非线性理由、计划发布门槛和分集替换重开因果审核等测试。

## 3.5.0

- 新增 `batch_media_scan.py`：整季原片逐集预扫描，生成多模态 cue、关键帧、联系表和 AI 审核提示。
- 批量扫描增加 SHA-256 清单、断点续跑、失败记录与源视频变化保护。
- 新增 `series_memory.py`：使用 SQLite 管理 series、episodes、人物全局实体、分集人物提及、事件时间线、关系历史、剧情线、伏笔和审计日志。
- 新增逐集 dossier 批量导入；每集独立事务、内容哈希去重、变化覆盖需显式 `--replace`。
- 新增跨集人物身份、剧情线与伏笔/线索精确匹配候选；默认不自动合并。
- 新增人工 `link-character` / `link-storyline` / `link-thread`，以及 `reject-candidate`；必须填写理由并保留审计记录。
- 新增跨集检索、进度状态、全剧记忆 JSON 导出、证据时间码索引与可视化审计日志。
- 新增 `web/series.html` 只读全剧记忆面板。
- 明确单集 dossier schema 保持 3.4.0；v3.5 series memory 为独立可重建投影，避免无必要的单集档案迁移。
- 新增系列记忆、批量导入、断点续跑、身份/剧情线链接与检索测试。


## 3.4.0

- 新增完整转录时间段 cue（`transcript_segment`），保留全部字幕/ASR 时间码；该 cue 不参与峰值锚点生成。
- 多模态扫描增加均匀关键帧覆盖策略：即使片中 cue 很多，也会保留全片分布式抽帧。
- 增加 RMS 音量峰值与持续低能量区间定位；明确不将它们解释为情绪。
- 增加 JPG 故事板联系表、HTML 故事板和 ChatGPT 视觉审核提示。
- 增加 AI 视觉审核 JSON Schema 与示例。
- 增加 `import_ai_review.py`，事务式导入视觉观察为 `VIS` 证据、事件候选为 `UNREVIEWED`；输入校验失败不改动原档案。
- 重构剧情弧线候选：`payoff` 仅在同剧情线或直接因果关系成立时提出；缺项进入 `missing_roles`。
- 音量峰值/镜头切换不再自动抬高情绪/视觉/剧情价值评分。
- 剪辑项目保留 `story_arc_ids`，让成片片段可追溯到剧情弧线。
- 审核台支持导入 AI 视觉审核 JSON；剪辑工作台增加音画线索轨道和可点击弧线段落。
- 加强档案校验：弧线锚点、段落角色、段落范围、引用和分数范围检查。
- 增加迁移、音频静音定位、AI 导入事务性、弧线 payoff 关联、剪辑来源追踪等测试。


## v3.6.0

- 新增 `series_compiler.py`：从全剧记忆库按人物、双人物关系、剧情线、伏笔或词面查询生成跨集剪辑项目。
- 默认只纳入审核通过的实际事件；保留集数、原片路径、时间码、事件、高光与证据来源。
- 增加目标时长完整片段选择；不通过硬截断单个事件凑时长；`--all-events` 保留全部合格事件。
- 新增 `render_series_project.py`：多源 FFmpeg 渲染，统一画幅/帧率/像素格式/音频规格，无音轨片段补静音。
- 新增 `web/series-workbench.html`：跨集多源视频预览、片段入点/出点精修、启用/禁用、排序、移除与 JSON 导出。
- 修复全剧记忆页面伏笔详情分支重复导致的 UI 错误，并增加进入跨集剪辑工作台的入口。
- 新增跨集编译、双人物关系、时长筛选、多源音轨兼容测试。

## v3.9.0
- 新增 evidence-aware cut-boundary suggestions from subtitle, shot-change and silence cues; suggestions remain unreviewed and do not mutate clips automatically.
- 新增 edit continuity QC for invalid ranges, source-duration overflow (when supplied by caller), source overlaps, missing traceability and unreviewed boundaries.
- 新增 `tests/test_edit_quality.py`.
- 95 regression tests pass.

## v4.0.0
- Added explainable director pacing/transition suggestions keyed to narrative roles and reviewed shot observations; no automatic trimming.
- Added post-render FFprobe/FFmpeg technical review for streams, duration, black segments and silence candidates.
- Added real generated H.264/AAC post-render integration test.
- 99 regression tests pass.

## v4.1.0
- Added evidence-linked shot/reverse-shot, reaction-shot, dialogue-turn and action-continuity candidate matching from reviewed shot observations and media cues.
- Added continuity risk checks for gaze direction, axis/position, action phase, dialogue overlap and missing evidence.
- Candidates remain UNREVIEWED; no face recognition or unsupported identity inference.
- 99 regression tests pass, including real FFmpeg H.264/AAC post-render review.

## v4.1.0
- Added evidence-linked shot/reverse-shot, reaction-shot, dialogue-turn and action-continuity candidates from reviewed shot observations.
- Added dedicated human review UI at `web/shot-continuity-review.html`.
- Added continuity QC for missing event/evidence links and unreviewed candidate states.
- All candidates remain UNREVIEWED; no face recognition or unsupported identity inference.
- 104 regression tests pass.



## v4.3.1 (patch candidate)

- Tighten state-change validation: each linked context event must occur within the inclusive interval between the source and destination state timestamps.
- Add regression tests for events before, after, and exactly at the transition endpoint.
- No dossier schema or SQLite migration; existing records remain readable, but invalid transition links must be corrected and re-reviewed.
- Full repository test/build validation is pending; this patch is published on a dedicated branch for review, not merged to main.


## v4.3.1 (patch candidate)

- Require state-change context events to fall within the inclusive source-to-destination state time interval.
- Add local/global target-character mapping fields to trajectory records; unreviewed or absent mappings remain `UNRESOLVED`. The current one-to-one local mention schema makes `AMBIGUOUS` unreachable, so that status was removed rather than expanding the database model.
- Add diagnostics for overlapping conflicting state validity intervals and transition graph forks/merges.
- Add a user-defined character-arc milestone coverage checker; no automatic claim of semantic growth.
- Added regression coverage for event timing and state graph diagnostics. Full repository validation remains pending.


## v4.3.1 WorkBuddy regression fixes (in progress)

- B1: state graph fork/merge diagnostics now expose a consistent `state_ids` field expected by the state-cut compiler.
- B2: correct the regression fixture to distinguish a timestamp strictly before the source state from the inclusive source-state endpoint; preserve closed-interval semantics.
- B3: scope state-graph diagnostics to the requested local character in trajectory queries.
- B4: close the FFmpeg filter-script temporary file before launching the subprocess on Windows, clean it up in `finally`, and preserve stderr in a CLI-friendly error.
- Added regression tests for B1/B2/B3. B4 still requires Windows execution in the reported environment. B5-B10 are not changed until their full report evidence is available.

- Fix arc integrity coverage to ignore disabled clips and reject unknown plan fields; reject unknown character-state fields in Python validation and JSON Schema.
- Add regression tests for review downgrade, enabled/disabled arc coverage, unknown fields, unresolved target mappings and Windows-safe FFmpeg temp-file lifecycle.


## v4.3.1 validation update

- Fix Windows review-cut temporary filter file lifecycle and UTF-8-safe FFmpeg stderr decoding.
- Switch single-episode and cross-episode renderers to FFmpeg 7.1+ `-/filter_complex`, addressing FFmpeg 9 removal of `-filter_complex_script` while retaining compatibility with FFmpeg 8.1.
- Correct the cross-character test fixture so each transition timestamp equals its destination state timestamp.
- CI result: 175 tests passed on Windows and 175 passed on Ubuntu; Python syntax checks and 12 Web JavaScript blocks/files passed on both; each build produced and verified a 100-file `skill.zip`.
- B8/B9 remain unassessed because their detailed repro steps were not included in the uploaded WorkBuddy handoff summary; do not infer their fixes.


- Clarify N5: the character-state JSON Schema validates candidate import payloads only; the complete dossier example is validated by the Python dossier validator. Schema description, README, SKILL and workflow documentation now state this mapping explicitly.



## v4.3.1 audit follow-up (CI validated)

- N1: unreviewed/draft lifecycle conflicts remain visible in diagnostics but no longer block independently approved state-change material; approved conflicts remain blocking and malformed diagnostic contracts fail closed.
- N2: visibility declarations are monotonic; later declarations are audited without replacing an earlier effective episode. Moving an approved visibility episode earlier or later requires explicit `--correct` and is audited.
- N3: test file IO and captured subprocess text now specify UTF-8 explicitly to avoid locale-dependent failures.
- N4: PR validation rebuilds and commits the generated `skill.zip`; the canonical Ubuntu PR job checks package/source consistency.
- N5: schema scope is explicitly documented as candidate payload only; complete dossiers use the Python dossier validator.
- CI run 41488884867 passed on the current PR HEAD: 179 tests on Ubuntu and Windows, plus a second full Windows release build with `PYTHONUTF8=0`; Python syntax, 12 Web JavaScript blocks/files and 100-file ZIP integrity checks passed.
