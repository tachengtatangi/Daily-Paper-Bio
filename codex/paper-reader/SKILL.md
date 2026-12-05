---
name: paper-reader
description: 读取单篇生物医学论文。支持 PubMed、DOI、本地 PDF 和论文网页；先获取 PDF/Figure 并用 MinerU-first 建立证据 job，再由当前 Agent 写可校验、可恢复的中文笔记。
---

# Paper Reader

旧版含 Figure 1 的冻结稿若提示 `Legacy Figure 1 author audit requires migration`，
保留现有正文和证据，在原 job 上重新执行 `note-audit-prepare` 并交给独立审阅者。
不要改写旧冻结文件或沿用旧审阅结果；新准备步骤会删除已退役的作者自审条目。

## 工作原则

这是 evidence job 流程，不启动嵌套 `codex exec`，也不在获取失败时用通用文字覆盖旧笔记。

1. 获取元数据、摘要、PDF、出版社 Figure 1；
2. PDF 笔记正文只以 MinerU Markdown 取得 `full_text` 资格；其他解析器仅作诊断或低层级回退；
3. 当前 Agent 读全文及图片，按分节证据增量写研究笔记 `note-draft.json`；
4. 校验原文锚点与证据完整性，经独立最终内容审阅后原子发布。

## 1. 准备证据

```powershell
python run_reader.py "<PubMed URL | DOI | PDF path | article URL>" --mode standard
```

默认会在配置的 `pdf_figure_folder/note-jobs/` 下创建 job。daily-papers 会显式传入 run-scoped `--prepare-note-job` 和 `--run-manifest`。

模式：

- `standard`：完整阅读；
- `quick`：较短，但仍需证据锚点；
- `critical`：加强方法假设、外推和因果边界。

本地 PDF 可用 `--local-only` 禁止网络元数据补全。只有确需复用已登录浏览器时才用 `--prefer-visible-browser`。

## 2. 写 draft

读取命令返回的 `job_path`、同目录 `INSTRUCTIONS.md`、`source-manifest.json` 和 `evidence/`。严格按 schema 写 `note-draft.json`，保留已经完成的 section。

第一名 Agent 写 draft 并填写 `author_id` 后停止。控制器必须创建一名新的审查 Agent，取得其系统 UUID，然后执行：

```powershell
python prepare_note_audit.py "<JOB_DIR>" --auditor-id "<SYSTEM_AGENT_UUID>"
```

只把命令返回的一次性 token、冻结稿、audit job、challenge 和完整 evidence bundle 交给对应审查 Agent。它依据 `AUDIT-INSTRUCTIONS.md` 写 `independent-audit.json`，不得修改 draft 或冻结稿。每项只填 `field/verdict/evidence_refs/reason`，引用该字段允许的证据 ref；整稿 hash、证据 hash 和 token 复制工具返回值，不手算逐字段 hash，也不重抄长 quote。程序从固定 ref 回填原文，保留整稿 hash 和证据 hash 绑定，不再计算逐字段 hash。finalize 会校验 UUID、token、冻结稿/证据哈希和所有发布字段；本地文件协议不能替代控制器实际创建第二名 Agent。

硬约束：

- `claim_evidence` 覆盖结论、阅读理由、问题、研究系统、设计、每项方法、每项发现、优点、局限、后续问题、可复用笔记和证据边界；每项只需 `field/claim_type/anchors`，保留精确原文出处，不要求作者填写 hash、verdict、grounding_terms、unsupported_factual_additions 或 reason 自审字段；
- 用自然中文准确转述，不以词重叠判断支持关系。不得虚构或升级因果、临床、疗效、安全性和普遍性结论；独立审阅者核对完整主张并说明拒绝理由，程序不把作者自证当成事实依据，也不自动补造自审记录；
- 每条 finding 自带 `claim_type` 和 `evidence_anchors`；
- 文本 anchor 的 quote 必须是摘要或 `section:NNN` 的逐字子串；
- `reviewer_inference` 必须显式标记，不能伪装成作者报告结果；
- Library 概念只能取 job allowlist，搜索词和论文关键词不能自动升级为概念。

## 3. Figure 1

Figure 1 优先下载出版社真实图片文件，HTML 截图不算成功。只有同时满足以下条件才进入证据：

- Pillow 可解码，尺寸不低于校验阈值；
- 标签、序号或出版社文件名明确指向 Figure 1；
- 有去除签名参数后的出版社 URL，或有已验证 PDF 的 SHA-256 血缘；
- 文件 SHA-256 在 finalize 时仍一致。

有可用 Figure 1 时，draft 必须写结构化 `figure_one`：可见信息、解释、证据 ref、支持的 finding 索引，不填写作者 `claim_audit`。解释、可见观察及图与发现的关系均由独立审阅者检查，并至少连接一条实际引用同一 `figure:N` 的 finding。Figure 2 不会被重命名成 Figure 1。

出版社规则在 `publisher_rules.py`，人工 F12 调试记录在 `references/publisher-assets.md`。

## 4. 发布

```powershell
python finalize_note_job.py "<JOB_DIR>"
```

finalize 先校验 evidence/job/review 的完整哈希血缘，再把笔记提交为 run 内内容寻址 artifact，最后镜像到 `PaperNotes/_inbox`。旧笔记在内容变化时备份为 `.bak-YYYYMMDD-HHMMSS.md`。

若内部 artifact 已提交但 Obsidian 镜像失败，manifest 保持 `publishing` 并记录可重试错误；再次执行同一 finalize 命令只复制已登记的相同 SHA-256 字节，不重新取证或改写。

`metadata`/`blocked` 不能发布必读笔记；`abstract` 可以生成明确标注证据层级的摘要级笔记；只有有效 PDF + MinerU Markdown 能成为 `full_text`，且至少要引用一个 section 或 Figure。

run 笔记的 `evidence/abstract.txt` 固定采用已提交 review 的摘要，并据此判断摘要层级；重新获取的摘要保留在 `record.json` 和 `metadata-source.json` 的 `abstract_acquisition` 诊断中（原文、hash、来源及是否不同）。合法来源间的摘要差异不替换冻结证据，也不阻止有真实全文的笔记。独立单篇 job 则使用本次获取的摘要。

## MinerU

MinerU 是强烈建议的可选依赖。内部等价调用形如：

```powershell
mineru -p "<paper.pdf>" -o "<output-dir>" --method auto --backend pipeline
```

可用 `PAPER_READER_MINERU_TIMEOUT` 调整默认 900 秒超时，`PAPER_READER_PDF_TEXT_ENGINE=legacy` 临时关闭 MinerU 升级。成功发布后保留 MinerU Markdown 与 provenance sidecar，只清理证据 seal 绑定的可再生 JSON、切图和 PDF 副本；`PAPER_READER_KEEP_MINERU_ARTIFACTS=1` 可用于调试。

## 浏览器与权限

默认 Patchright profile 按出版社持久化在临时目录中，不复制个人 Chrome profile/cookies；只有显式配置 `PAPER_READER_CDP_URL` 且浏览器已开启 CDP 时才复用该 context。显式 CAPTCHA/Turnstile 不自动点击；无人值守时记录 `blocked_access`，不得长时间等待或宣称已获得全文。机构登录或人机验证可能需要用户在可见浏览器中完成，也可能再次出现。
