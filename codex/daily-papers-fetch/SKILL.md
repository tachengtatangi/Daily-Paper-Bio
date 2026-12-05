---
name: daily-papers-fetch
description: 论文抓取流程第 1 步。按日期窗口抓取 PubMed 和 bioRxiv，打分、去重、富化，并建立隔离的 run manifest。用于“跑论文抓取”或 daily-papers 总流程的 fetch 阶段。
---

# Daily Papers Fetch

运行唯一入口：

```powershell
python ..\daily-papers\run_pipeline.py start --date YYYY-MM-DD --days N
```

按需追加 `--keywords "..."` 或 `--refresh-profile`。不要直接复用全局 `daily_papers_enriched.json`。

成功时命令返回 `status=awaiting_review`、`run_dir`、`manifest_path` 和候选数。候选为 0 仍是成功；网络/数据源失败会返回非零并在 manifest 的 fetch 阶段记录错误，不能伪装成零结果。

输出位于独立的 `RUN_DIR`：

- `fetch/candidates.json`
- `fetch/filter-audit.json`
- `fetch/fetch-status.json`
- `enrich/candidates.json`
- `run-manifest.json`

每个 artifact 都有 SHA-256、producer 和 parent lineage。后续只传递 `RUN_DIR`。

