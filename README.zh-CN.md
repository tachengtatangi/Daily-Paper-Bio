[English](README.md)

# Daily Paper Bio for Grok Bot

这是一套给 Grok Bot 用的生命科学选文技能。它从 PubMed 和 bioRxiv
抓取近期论文，按你配置的研究方向打分；只有出现「必读」或「值得看」的论文时，才会写入 Obsidian 推荐页，并只为「必读」论文生成完整的结构化笔记。如果一次成功运行后没有可推荐的论文，它只在对话里汇报抓取数量，不写推荐页，也不写笔记。

本项目是 [Daily-Paper-Bio](https://github.com/tachengtatangi/Daily-Paper-Bio) 的 Grok Bot 移植版，原项目又改编自 [huangkiki/dailypaper-skills](https://github.com/huangkiki/dailypaper-skills)。原先的公开仓库面向 Codex。这里的 Python 流程已更新为 2026 年 11 月的本地 skill 版本，仓库根目录下的 `SKILL.md` 也已改写成给 Grok Bot 使用。面向 Codex 的 skill 文本保留在 [`codex/`](codex/README.md)。

日常使用时，对 Grok Bot 说一句话即可：

```text
今日论文推荐
过去3天论文推荐
读一下这篇论文 https://pubmed.ncbi.nlm.nih.gov/41803465/
```

或者用英文：

```text
Today's paper digest
Papers from the last 7 days
Read this paper https://pubmed.ncbi.nlm.nih.gov/41803465/
```

也可以加一条 Grok Bot 定时任务，按你选择的间隔运行（每 1、3 或 7 天；默认 3 天）。示例提示词见 [`examples/routine-daily-papers.md`](examples/routine-daily-papers.md)。示例推荐页见 [`examples/digest-example.md`](examples/digest-example.md)。

## 它会做什么

- 从 PubMed 和 bioRxiv 抓取近期论文。
- 用你的 `research_interests`、`keywords`、`domain_boost_keywords`、`negative_keywords`、可选期刊黑名单和可选 CAS 分区进行筛选打分。
- 有可推荐论文时，生成推荐页，分成「必读 / 值得看 / 可跳过」，并附一段判断。没有可推荐的论文时，不写推荐页，也不写笔记。
- 由 Grok Bot 撰写点评和笔记；脚本负责准备证据、校验原文锚点，并原子发布。
- 只为必读论文生成完整结构化笔记（若本机有 MinerU，会优先用它抽 PDF 正文）。
- 支持按 PubMed 链接、DOI、出版社页面、本地 PDF 或 bioRxiv PDF 阅读单篇。
- 维护 Obsidian 论文目录页和概念索引（MOC）。
- 如果另外部署了配套的微信桥接仓库（`wechat-grok-bridge-public`），还可以再发一份纯文本摘要到微信。

Obsidian 里的目录结构大致如下：

```text
ObsidianVault/
├── DailyPapers/
│   └── YYYY-MM-DD-论文推荐.md
├── PaperNotes/
│   ├── _inbox/
│   │   └── PMID - Paper title.md
│   ├── _concepts/
│   └── PaperNotes.md
└── AllPdfFig/
```

仓库预填的示例主题是 **蝙蝠化学感受受体演化**（嗅觉、味觉和犁鼻器受体）。第一次正式运行前，请先改成你自己的方向。

## 在 Grok Bot 里安装

技能说明和 Python 流程必须放在一起。请把整个仓库放到 Grok Bot 能读到的稳定路径，再把该路径下的 skill 目录加进 Bot。不要只单独复制一份 `SKILL.md`。

```bash
# 使用包含 grok-bot 改动的仓库副本
# （目前这些改动在本地 grok-bot 分支上，在你推送之前不会出现在公开默认分支上）
cd /path/to/Daily-Paper-Bio
python3 -m pip install -r daily-papers/requirements.txt
```

然后在 Grok Bot 中：

1. 从该仓库加入这些带 `SKILL.md` 的目录：`daily-papers`、`daily-papers-fetch`、`daily-papers-review`、`daily-papers-notes`、`paper-reader`、`generate-mocs`。
2. 告诉 Bot 仓库路径。这个路径就是 `REPO_ROOT`。`_shared/` 必须和 `daily-papers/` 放在同一层。
3. 编辑仓库里的 `_shared/user-config.json`（见下文）。
4. 如需自动跑，可用 [`examples/routine-daily-papers.md`](examples/routine-daily-papers.md) 创建定时任务。请选择间隔（每 1、3 或 7 天；默认 3 天）和时区里的运行时间。每次运行使用相同的 `--days N`，以免两次运行之间漏掉论文。

如果以后要把文件复制到别的 skills 目录，请把 `_shared`、`daily-papers` 和 `paper-reader` 一起复制，以免导入路径断开。

请另行安装 [MinerU](https://github.com/opendatalab/MinerU)，并确认 Bot 所用环境里可以直接运行 `mineru` 命令。本项目不打包 MinerU，只在本机找得到时调用它。内部等价命令是：

```bash
mineru -p "<pdf_path>" -o "<output_root>" --method auto --backend pipeline
```

可选的浏览器运行时，只在部分出版社页面需要：

```bash
patchright install chromium
```

可选的 NCBI、Elsevier 密钥请只放在 `_shared/user-config.local.json`，不要放进公开配置或聊天记录。

## 配置

安装好仓库后，编辑 `_shared/user-config.json`。

最低限度的配置：

```json
{
  "paths": {
    "obsidian_vault": "/path/to/your/ObsidianVault"
  },
  "daily_papers": {
    "research_interests": [
      "Evolution of bat chemoreceptor genes, including olfactory, taste, and vomeronasal receptors."
    ],
    "keywords": ["chemoreceptor", "olfactory receptor", "taste receptor"],
    "domain_boost_keywords": ["bat", "chiroptera", "vomeronasal"],
    "negative_keywords": ["crop", "battery"]
  }
}
```

`obsidian_vault` 请按运行 Bot 的系统设计路径（POSIX 或 Windows 均可）。不要把个人主目录或用户名提交进仓库。

密钥请放到本地覆盖文件中：

```bash
cp _shared/user-config.local.json.example _shared/user-config.local.json
```

然后填写 `ncbi_api_key`；如果需要读取 ScienceDirect 全文，再填写 `elsevier_api_key`。`_shared/user-config.local.json` 已被 git 忽略。

常用选项：

- `sources.biorxiv_categories` 用来限制 bioRxiv 的栏目范围（示例用的是 Evolutionary Biology、Genomics 和 Zoology）。
- `daily_papers.min_score` 和 `min_quartile` 控制筛选严格程度。如果第一次运行为空，先把 `min_quartile` 设为 `4`、`min_score` 设为 `1`，再查看 `fetch/filter-audit.json`。
- `automation.git_commit` 和 `automation.git_push` 默认都是 false。除非你确实希望自动提交 vault，否则请保持关闭。

## 日常用法

每日推荐：

```text
今日论文推荐
过去3天论文推荐
过去一周论文推荐
2026-06-13 到 2026-06-16 论文推荐
今日论文推荐，关键词 convergent evolution taste receptor
```

阅读单篇：

```text
读一下这篇论文 https://pubmed.ncbi.nlm.nih.gov/41803465/
快速看一下这篇论文 10.1101/2024.01.01.123456
批判性分析这篇论文 /path/to/paper.pdf
```

刷新索引：

```text
更新索引
```

Bot 应在 `REPO_ROOT` 下运行 `python3 daily-papers/run_pipeline.py`（或 `paper-reader/run_reader.py`），自己撰写决策和笔记，再通过 finalize 命令发布。细节见各 skill 的 `SKILL.md`。

## 定时任务间隔

[`examples/routine-daily-papers.md`](examples/routine-daily-papers.md) 是一份可改的 Grok Bot 定时任务提示词。请选择每隔 N 天运行一次——建议 1、3 或 7 天，**默认 3 天**，因为较窄的主题很少每天都有新论文。每次运行都应使用 `--days N`，回看窗口为 `[date-(N-1), date]`，这样两次运行之间不会漏文。再选择时区里的运行时间，例如每天 08:00 用 `0 8 * * *`，每 3 天用 `0 8 */3 * *` 或 `@every 72h`，每 7 天用 `0 8 */7 * *`。提示词里应写明主题、vault 路径或要读取的配置文件、是否生成必读笔记，以及是否再发一份微信摘要。

微信桥接是另一个独立仓库。如果没有安装，就跳过这一步。有可推荐论文时，Obsidian 推荐页是主要输出；没有可推荐论文时，只发送对话（以及可选的微信）摘要。

## 浏览器会话和人机验证

获取出版社 PDF 和图片时，可以使用带分出版社临时 profile 的 `patchright`。流程不会复制你的个人浏览器配置。如果出版社出现明确的验证码，skill 不会自动点击。请记录访问限制，并退回到你实际拿到的 API、摘要或 HTML 证据。机构登录可能需要你在可见浏览器里完成一次，而且以后还可能再次出现。

## 仓库结构

```text
Daily-Paper-Bio/
├── daily-papers/            # 抓取、打分、富化、点评、笔记、收尾
├── daily-papers-fetch/      # 抓取 skill
├── daily-papers-review/     # 点评 skill
├── daily-papers-notes/      # 必读笔记 skill
├── paper-reader/            # 单篇阅读
├── generate-mocs/           # 生成 Obsidian 索引
├── _shared/                 # 配置和共用模块
├── examples/                # 定时任务提示词和示例摘要
├── codex/                   # Codex 版 SKILL.md（可选）
├── playwright/              # 可选的 Codex 浏览器辅助，Grok Bot 用不到
└── README.md
```

## 常见问题

**必须使用 Obsidian 吗？**

输出是 Markdown，在哪里都能读。推荐 Obsidian，是因为这套流程会用到 wiki 链接、目录页和概念页。

**必须使用 MinerU 吗？**

不是必须，但强烈建议。没有 MinerU 时，论文不能获得 `full_text` 笔记层级；如果有摘要，仍然可以生成明确标注的摘要级笔记。

**为什么推荐结果是 0 篇？**

先把 `min_quartile` 设为 `4`、`min_score` 设为 `1`，再查看 `RUN_DIR/fetch/filter-audit.json`。常见原因是关键词过窄、分区过滤过严，或负向词匹配过多。没有可推荐论文时，流程不会写 `DailyPapers/YYYY-MM-DD-论文推荐.md`，也不会写笔记；对话摘要仍会列出各来源抓取数量、推荐为 0，以及日期窗口。如果按每天运行经常为空，把定时任务改成每 3 天或每 7 天，并让 `--days` 与该间隔保持一致。

**它会自动提交我的 Obsidian 仓库吗？**

不会。`automation.git_commit` 和 `automation.git_push` 默认都是 false。

**它能代替自己读论文吗？**

不能。请把它当作筛选、读书笔记和相关工作整理的起点。生成的点评可能有误，重要结论仍需对照原文核实。

**Codex 版本呢？**

2026 年 11 月的 Codex 版 `SKILL.md` 在 `codex/` 目录，和 Grok Bot 版共用同一套 Python 流程。详见 [`codex/README.md`](codex/README.md)。

## 免责声明

这是一套个人科研辅助流程，不是托管式产品。由 AI 生成的推荐、点评和笔记可能有事实错误、遗漏或误读。请把它当作助手，而不是代替你自己的判断。

## 许可

Apache-2.0。见 [LICENSE](LICENSE)。

部分附带的辅助文件有自己的声明，包括 `playwright/` 下的文件。
