---
name: daily-papers-review
description: 论文点评流程第 2 步。读取 run-scoped 富化候选，生成结构化阅读决策，校验后发布易读的每日推荐页。用于“跑论文点评”“继续某次论文推荐”或 daily-papers 总流程的 review 阶段。
---

# Daily Papers Review

只消费一个 `RUN_DIR`，不要读取全局固定名称的旧临时 JSON，也不要直接编辑最终 Markdown。

## 1. 准备 job

```powershell
python ..\daily-papers\run_pipeline.py review-prepare "{RUN_DIR}"
```

命令会返回并生成：

- 内容寻址的 `review/jobs/review-job-<hash>.json`
- 同目录 `INSTRUCTIONS-<hash>.md`
- `review/decisions.json`（仅零候选时自动生成）

prepare 仅在 fetch/enrich 已处于可发布终态、`fetch-status.json` 与 run
身份/候选数量一致，并且每个启用来源都有明确 coverage outcome 时继续。
网络失败、来源状态缺失或未确认的空抓取不得发布成“零结果”；只有所有启用
来源均完整成功且确实为零候选时，才生成 `system_zero_result`。

## 2. Agent 写判断

先读 job 的 `research_context`，再逐篇读标题和摘要。它来自本次 run 的有效配置，
不随之后编辑用户配置而变化。`research_interests` 描述用户要解决的研究问题；
`retrieval_keywords` 只用于召回。词命中、期刊等级和研究对象相同，都不足以决定必读。
若仅有关键词，明确按暂定主题范围判断；若没有兴趣信息，不假称与用户项目直接相关。

延续上游原理：脚本整理资料，Agent 负责语义判断和有证据的解读。先讲清文章研究了
什么、怎样得到结果、结果意味着什么，再说明可借鉴的具体数据、方法或解释。
进化研究要按问题检查比较设计、系统发育关系、选择与人口史等替代解释；只在适用时
讨论这些问题，不套用统一批评。摘要未报告不等于作者没有做。每日锐评总结当日读法，
不从少量候选夸大为整个领域的趋势。

当 `paper_count > 0` 时，第一名 Agent 读取命令返回的 `job_path` 和 `instructions_path`，把结果写入返回的 `decisions_path`。填写稳定 `author_id`。严格使用 job 里的 `run_id` 和 `paper_id`，每个候选恰好一条，不增不漏。

review job、decisions 和 audit job 使用 schema version **6**（独立审阅文件仍为 **2**）。
版本 6 移除作者 `claim_audit`；旧版 decisions 必须按当前 job 重新生成，不能直接发布。
当前版本输入中遗留的额外自审字段会被忽略，不校验、不保存、不渲染，也不会自动补造自审记录。

判断时直接回答：

- 研究对象、问题、数据/方法和主要发现是什么；
- 对象、问题、方法、发现、阅读理由和证据边界分别由哪段标题/摘要原文支持，写入 `evidence_basis[].supports`；
- 为什么值得投入时间，或为什么可以跳过；
- 当前摘要/元数据支持到哪一步，什么必须看全文确认；
- 与现有 Library 哪些概念有明确联系。

科学字段使用自然中文，允许忠实翻译与合理同义表达，不要求与英文原文共享 Latin 词。
只有 `evidence_basis[].quote` 必须是来源中的原文；引文存在不等于结论成立，语义支持由独立审阅判断。

第一名 Agent 保存 decisions 后停止。控制器随后必须派遣一名新的独立 Agent，并使用 agent 工具返回的系统 UUID 执行：

```powershell
python ..\daily-papers\run_pipeline.py review-audit-prepare "{RUN_DIR}" --auditor-id "{SYSTEM_AGENT_UUID}"
```

该命令先规范化并冻结 decisions，再签发仅返回一次的 `audit_token`，同时返回内容寻址的 `frozen_decisions_path`、`audit_job_path`、`challenge_path` 和 `audit_path`。控制器只把这些返回值及原始 review job 交给对应审查 Agent。第二名 Agent 不得修改 mutable decisions 或冻结稿，只能按 audit job 逐字段核对并写 `audit_path`。finalize 会同时校验审查者 UUID、一次性 token、冻结稿哈希、证据哈希和全部发布字段，包括顶部锐评、决策、置信度与 Library 概念。

独立审阅文件顶层填写 `schema_version: 2`、`subject_id`、`auditor_id`、`audit_token`、
`frozen_artifact_sha256`、`evidence_sha256`、`audit_mode: independent_evidence_review`、`verdict` 和 `fields`。
身份、token 和整稿/证据哈希直接复制控制器返回值及 challenge，不自行计算。
每项 `fields` 只需 `field`、`verdict`、`evidence_refs`、`reason`：从 audit job 的
`allowed_evidence` 选择引用，比较完整结论与证据后给出具体理由。支持时填 `supported`；
发现无依据结论时拒绝该项并将顶层 `verdict` 设为 `fail`。
无需逐字段计算 `claim_sha256`、重抄 `evidence_quotes` 或填写空的 `unsupported_factual_additions`。
程序从冻结引用回填原文；若旧输入仍提供逐字段哈希或引文，则继续核验其真实性。

本地文件系统无法证明控制器没有伪造 UUID；可信边界是 Codex/自动化控制器必须实际创建第二名 Agent，并原样使用工具返回 UUID。任意字符串不同于 `author_id` 不构成独立审查。缺少挑战、审计拒绝、字段遗漏、哈希过期或发现新增事实时，finalize 拒绝发布。

## 分级

- `must_read`：直接相关，有实质结果/资源/方法，现有证据足以讲清贡献，而且值得生成全文笔记。
- `worth_read`：有内容或周边价值，但不是当前最高阅读优先级。
- `skip`：主题漂移、只字面命中、证据不足，或投入产出比低。

没有比例配额。允许零篇或多篇必读，单篇候选也可以是值得看。

## 概念与关键词

- `paper_keywords` 是论文作者/索引提供的关键词，由 job 保留，Agent 不重写。
- `search_matches` 只解释论文为何进入候选，不是论文关键词。
- `library_concepts` 只能从 `allowed_library_concepts` 选择；Library 为空或没有可靠对应时写 `[]`。
- 每个可选概念在 job 中带稳定 concept ID、来源路径、概念页/词表文件哈希和定义性摘录。缺少可用摘录的概念不可选择；概念审计必须同时引用论文锚点与概念摘录。
- 禁止把搜索词、负向词或操作标签冒充 Library 概念。

## 3. 校验并发布

```powershell
python ..\daily-papers\run_pipeline.py review-finalize "{RUN_DIR}"
```

finalize 会校验 schema、run identity、候选完整性、逐字段原文锚点、独立审阅结果及其完整覆盖、证据层级和 Library 概念，并保留阶段、冻结稿和发布完整性检查。不再要求作者自审、claim type 或共同落地词；脚本不以词汇重叠证明语义蕴含。独立审阅及其身份、整稿哈希仍进入内容寻址血缘。先提交 run 内推荐 artifact，再原子镜像到 `YYYY-MM-DD-论文推荐.md`；校验失败时保留旧正式文件和当前 decisions。

普通 review 的 `daily_judgment` 必须是 2–4 个非空完整句，连续终止标点不计作多个句子。系统确认的零结果是单句例外，不创建或显示虚假的独立审查者。原文锚点按大小写敏感的精确字符区间与源文本哈希绑定；每个科学字段的第二审计只能使用该字段声明的 `evidence_basis` 锚点。

成功后，manifest 会保存 review job、decisions 和最终 Markdown 的哈希血缘，并为每篇 `must_read` 建立持久 note obligation。

只有 review 镜像提交并且 stage 完成后，notes 才能消费义务。重审决策使用内容寻址的不可变 artifact；内容变化时保留旧笔记血缘并建立新义务，禁止改写已完成义务的父哈希。

## 禁止事项

- 不把 `TODO` 或草稿字段发布到正式页。
- 不把英文摘要机械翻译成“短评”。
- 不从标题推断实验方法或主要结果；摘要缺失时必须明确标为无法确认。
- 不写“本轮命中”“因为得分高所以推荐”等流程叙述。
- 不在 review 阶段更新 history；history 不能吞掉尚未完成的必读任务。
- 不手动解析或改写正式 Markdown 作为 notes 的输入数据库。
