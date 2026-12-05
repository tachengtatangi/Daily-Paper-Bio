---
name: daily-papers-notes
description: 论文笔记流程第 3 步。直接消费 run manifest 中未完成的必读任务，获取 PDF/Figure、用 MinerU 构建分节证据包，生成并校验可恢复的深度笔记。用于“跑必读笔记”“继续失败的必读笔记”或 daily-papers 总流程的 notes 阶段。
---

# Daily Papers Notes

只消费 `RUN_DIR/run-manifest.json` 中的 note obligations。禁止从推荐 Markdown 解析“必读”。

## 1. 准备证据 job

```powershell
python ..\daily-papers\run_pipeline.py notes-prepare "{RUN_DIR}"
```

每篇任务按已有 publisher/PMC/preprint 路径实际尝试获取，不按 DOI 前缀预判“无权限”。默认单篇证据准备超时 2400 秒，MinerU 可以在其中使用完整配置时间。

成功后，每篇位于：

```text
RUN_DIR/notes/<paper-id>/
  job.json
  evidence-seal.json
  source-manifest.json
  INSTRUCTIONS.md
  record.json
  evidence/
    abstract.txt
    full-text.md
    original-mineru.md
    metadata-source.json
    library-concepts.json
    section-index.json
    figures.json
    sections/*.md
  published/             # 校验后的内容寻址笔记 artifact
  note-draft.json        # 由当前 Agent 增量写入
```

`full-text.md` 优先完整保留 MinerU Markdown，不压平、不做静默字符截断。`section-index.json` 给每个分节分配 `section:NNN` 证据 ID；Figure 清单使用 `figure:N`。

`abstract.txt` 固定采用已提交 review 的摘要，摘要层级判断也使用同一份冻结文本。重新获取的摘要及来源保留在 `record.json` 和 `metadata-source.json` 的 `abstract_acquisition` 诊断中，不因合法来源摘要不同而任意替换证据或阻止有真实全文的笔记。

证据层级：

- `full_text`：同时获得有效 PDF 与 MinerU Markdown，正文足量、不同于摘要且能识别论文分节；
- `abstract`：有可用摘要但没有已验证全文；
- `metadata`：只有题目/标识；
- `blocked`：访问或提取受阻且没有可用摘要。

PDF 文件存在本身不等于全文成功。pypdf、PyMuPDF 或 pdftotext 的回退文本不能取得 `full_text` 资格；MinerU 失败时降级到摘要/元数据并保留诊断。`metadata`/`blocked` 不发布伪笔记，只保留可恢复任务和原因。

## 2. Agent 分块写 draft

第一名 Agent 逐篇读取 `INSTRUCTIONS.md`、source manifest、全文分节和图片证据，再写研究笔记。填写稳定 `author_id`，将结果增量写入 `note-draft.json`。按 `overview`、`study`、`findings`、`judgment`、`connections` 分块完成；一次失败不得删除已完成区块。

硬性要求：

- `claim_evidence` 必须覆盖所有面向读者的科学字段，包括阅读理由、每项发现、后续问题与可复用笔记；每项只填 `field/claim_type/anchors`，保留精确原文出处，不要求作者 hash、verdict、grounding_terms、unsupported_factual_additions 或 reason 自审字段，也不自动补造兼容自审记录；
- 准确使用自然中文转述，不以词重叠作为门槛；不得新增无证据事实或升级为因果、临床、疗效、安全性、普遍性判断，完整主张交由独立最终内容审阅；
- 每条主要发现必须有 `claim_type`，并引用 `abstract`、`section:NNN` 或已验证的 `figure:N`；
- 文本证据必须附逐字 quote，不能只挂一个 section 编号；
- 全文级笔记至少有一条发现引用 section/Figure，不能全部只引用摘要；
- 方法、样本、物种、基因、统计数字和因果表述必须来自证据；
- 只有可解码、身份明确且来源可追溯的 Figure 1 才算证据；存在时必须结构化记录可见信息、解释和支持的 finding，并要求被支持 finding 引用同一个 Figure 证据；不填写作者 `claim_audit`；
- 科学局限只评价论文本身，访问受限写入“证据边界”；
- Library 概念只能从 job 的 allowlist 中选择；为空时写 `[]`。

draft 完成后必须派遣一名新的独立 Agent。控制器使用 agent 工具返回的系统 UUID 先执行：

```powershell
python ..\daily-papers\run_pipeline.py note-audit-prepare "{RUN_DIR}" "{paper_id}" --auditor-id "{SYSTEM_AGENT_UUID}"
```

命令会冻结规范化 draft，并返回仅显示一次的 `audit_token`、内容寻址的冻结稿、audit job、challenge 和 `audit_path`。只把这些返回值和完整 evidence bundle 交给对应审查 Agent。它不得编辑 draft/冻结稿，只写 `independent-audit.json`，逐字段核对完整主张而非一个重合词；书目信息、Library 概念、Figure 可见观察和 Figure-to-finding 关系也在审查范围内。

审阅者每项只填 `field/verdict/evidence_refs/reason`，选择该字段允许的证据 ref，用 reason 解释支持或拒绝的依据。整稿 hash、证据 hash 和 token 复制工具返回值，不手算逐字段 hash、不重抄长 quote、不必填空的 unsupported_factual_additions。程序从固定 ref 回填原文，保留整稿 hash 和证据 hash 绑定，不再计算逐字段 hash。发现不支持的主张必须将该项判为 `unsupported`、总 verdict 判为 `fail`。

`auditor_id` 必须是控制器实际创建的第二名 Agent 的系统 UUID，不得由作者自行填写。文件协议负责绑定身份、代次、稿件和证据，但不能在本机单独证明控制器诚实。缺挑战、缺审计、审计失败、发现新增事实、字段遗漏或哈希过期均不能发布。

## 3. 校验并发布

```powershell
python ..\daily-papers\run_pipeline.py note-finalize "{RUN_DIR}" "{paper_id}"
```

校验失败会把任务标为 `qa_failed` 并保留 draft，修复失败字段后重跑。成功时：

- run 内先原子提交 validation + 内容寻址 note artifact + obligation；
- 再镜像到 Obsidian，旧内容变化时备份为 `.bak-YYYYMMDD-HHMMSS.md`；
- manifest 单独记录 mirror artifact；
- 被笔记引用的 Figure 1 会复制为带内容哈希的 Obsidian asset，并成为笔记 artifact 的父节点；图片发布后被修改会使整条笔记谱系失效；
- 镜像失败时义务保持 `publishing` 并记录错误；重跑同一命令只重试已验证 artifact 的镜像，第三次重跑是无副作用的成功 no-op；
- job 的 review parent hash 过期时拒绝发布，不能把旧笔记挂到新决策。

笔记阅读顺序必须是：一句话结论 → 为什么值得读 → 问题/设计 → 发现与证据 → Figure 1 → 科学判断 → Library 连接 → 来源与采集元数据。

## 4. 收尾

本轮可完成的必读笔记发布后即执行 `closeout`，回填已完成笔记并更新 history 和 MOC。未完成任务保留，run 维持 `awaiting_notes`；以后补完后再次收尾。`blocked_access`、`human_action_required`、`failed` 都必须在最终汇总中逐篇报告，不能算成成功，也不能被 history 去重吞掉。

MinerU 的原始 Markdown 与 `mineru-provenance.json` 保留，以便按 PDF/Markdown SHA-256 复用；笔记成功后只清理证据 seal 明确绑定、可再生的图片/JSON/PDF 副本。清理逻辑不信任可变 `job.json`/`record.json` 中的任意路径。出版社图片优先，PDF 提图可作为 fallback，HTML 截图不算 Figure 成功。
