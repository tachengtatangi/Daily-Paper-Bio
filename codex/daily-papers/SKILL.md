---
name: daily-papers
description: 生物方向每日论文推荐总入口。用户说“今日论文推荐”“过去3天论文推荐”“过去一周论文推荐”“最近7天论文”时使用。串联 run-scoped fetch、结构化 review 和可恢复的 must-read notes。
---

# Daily Papers

## 时间窗口

- 今日/每日：`--days 1`
- 过去或最近 N 天：`--days N`
- `--date` 是闭区间终点，窗口是 `[date-(N-1), date]`。

## 1. 开始 run

先查询历史必读任务，恢复可继续的旧草稿，不要让新一期的历史去重掩盖未完成笔记：

```powershell
python run_pipeline.py pending-notes
```

按返回的 `run_dir` 使用 notes 流程。`blocked_access` / `human_action_required` 单独报告，
待访问条件改善后才用 `notes-prepare "{RUN_DIR}" --retry-blocked` 重试；不反复触发验证码。
自定义运行根目录时，查询和 start 都传同一个 `--runs-root`。

```powershell
python run_pipeline.py start --date YYYY-MM-DD --days N
```

保存返回的 `run_dir`。后续阶段只使用这个目录，不使用全局旧临时文件。

## 2. 生成推荐

按 `daily-papers-review` 执行：

```powershell
python run_pipeline.py review-prepare "{RUN_DIR}"
# 第一名 Agent 写 decisions.json；控制器取得新审查 Agent 的系统 UUID 后冻结稿件
python run_pipeline.py review-audit-prepare "{RUN_DIR}" --auditor-id "{AUDITOR_UUID}"
# 只把命令返回的一次性 token、冻结稿和 audit job 交给该审查 Agent
python run_pipeline.py review-finalize "{RUN_DIR}"
```

零候选时不需要 Agent 写 decisions 或伪造第二审查者。只有 fetch/enrich 与所有
启用来源 coverage 均明确完整成功时，系统才生成 `system_zero_result` 并 finalize
为非空零结果页；网络失败或未知来源状态必须停止。

## 3. 生成必读笔记

按 `daily-papers-notes` 消费 manifest 中未完成的 note obligations。不得从推荐 Markdown 反向解析必读条目。笔记失败必须保留任务和诊断，后续 run 先恢复未完成任务。

每篇笔记同样使用两个不同 Agent：作者只写 `note-draft.json`。控制器取得新审查 Agent 的系统 UUID 后执行 `note-audit-prepare`，再把返回的一次性 token、冻结稿和 audit job 交给该审查 Agent；审查者只写 `independent-audit.json`。不要由同一 Agent 冒充两个身份，也不要自行编造 UUID。

本轮可完成的必读笔记发布后执行结构化收尾，不必等待受阻论文：

```powershell
python run_pipeline.py closeout "{RUN_DIR}"
```

该命令从 accepted decisions 和 note mirror artifacts 回填已完成笔记链接、更新 history，并按配置刷新 MOC。未完成任务保留在 manifest 和 `pending-notes` 中，run 返回 `awaiting_notes`，不得报告全部成功。以后补完笔记再执行同一命令。它不解析或正则改写旧 Markdown，可重复执行并收敛到同一内容哈希。

## 完成条件

- 推荐页已通过结构化校验并原子发布；
- 每篇必读任务必须 `complete` 或被用户明确 `waived`，run 才能完成；`blocked_access`、`human_action_required` 和 `failed` 保持未完成并逐篇报告；
- 结构化 closeout、history 和 MOC 可先处理已完成部分，未完成任务不被 history 去重吞掉；
- 最终汇总逐项报告 fetch、review、PDF、MinerU、Figure、note QA 和索引状态。

网络失败不是零结果。推荐来源或审阅失败时停止发布推荐；单篇笔记受阻不阻塞其他已验证笔记的发布和收尾，不复用旧 artifact。
