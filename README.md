[简体中文](README.zh-CN.md)

# Daily Paper Bio for Grok Bot

A Grok Bot skill pack for life-science paper triage. It fetches recent
papers from PubMed and bioRxiv, scores them against your research topics,
and, when at least one paper is must-read or worth-read, writes an
Obsidian recommendation page plus full structured notes for must-read
papers. If a successful run finds nothing to recommend, it reports
fetch counts in chat and does not create a page or notes.

This is a Grok Bot port of [Daily-Paper-Bio](https://github.com/tachengtatangi/Daily-Paper-Bio),
itself adapted from [huangkiki/dailypaper-skills](https://github.com/huangkiki/dailypaper-skills).
The original public repository targeted Codex. The Python pipeline here is
updated to the November 2026 local skills, and the `SKILL.md` files at the
repository root are rewritten for Grok Bot. Codex-oriented skill texts are
kept under [`codex/`](codex/README.md).

In everyday use you say one sentence to Grok Bot:

```text
今日论文推荐
过去3天论文推荐
读一下这篇论文 https://pubmed.ncbi.nlm.nih.gov/41803465/
```

Or, in English:

```text
Today's paper digest
Papers from the last 7 days
Read this paper https://pubmed.ncbi.nlm.nih.gov/41803465/
```

You can also attach a Grok Bot routine on an interval you choose
(every 1, 3, or 7 days; default 3). An example prompt is in
[`examples/routine-daily-papers.md`](examples/routine-daily-papers.md).
A short sample recommendation page is in [`examples/digest-example.md`](examples/digest-example.md).

## What it does

- Fetches recent papers from PubMed and bioRxiv.
- Scores them with your `research_interests`, `keywords`,
  `domain_boost_keywords`, `negative_keywords`, optional journal
  denylist, and optional CAS quartile filter.
- When something is recommended, publishes a recommendation page with
  `must-read`, `worth-read`, and `skip` buckets, plus a short judgment.
  Writes no page or notes when the run finds nothing to recommend.
- You (the Grok Bot assistant) write the reviewer-style comments and
  notes; the scripts prepare evidence, validate anchors, and publish
  atomically.
- Builds full structured notes only for must-read papers, using MinerU
  when it is available.
- Reads a PubMed URL, DOI, publisher page, local PDF, or bioRxiv PDF on
  demand.
- Maintains Obsidian paper-note indexes and concept MOCs.
- Optionally sends a short plain-text digest through the companion
  WeChat Grok bridge repository (`wechat-grok-bridge-public`), if you
  have that bridge set up separately.

The Obsidian layout looks like this:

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

The shipped example topics are for **bat chemoreceptor evolution**
(olfactory, taste, and vomeronasal receptors). Change them to your own
field before the first real run.

## Install into Grok Bot

The skills and the Python pipeline need to stay together. Clone or copy
the whole repository to a stable path the bot can read, then point Grok
Bot at the skill folders in that checkout. Do not copy a `SKILL.md` in
isolation.

```bash
# Use a checkout of this repository that contains the grok-bot work
# (locally this lives on the grok-bot branch; it is not published until you push it).
cd /path/to/Daily-Paper-Bio
python3 -m pip install -r daily-papers/requirements.txt
```

Then, in Grok Bot:

1. Add these skill directories from the checkout (each one has a
   `SKILL.md`): `daily-papers`, `daily-papers-fetch`,
   `daily-papers-review`, `daily-papers-notes`, `paper-reader`,
   `generate-mocs`.
2. Tell the bot the checkout path. That path is `REPO_ROOT`. The
   `_shared/` directory must remain a sibling of `daily-papers/`.
3. Edit `_shared/user-config.json` in the checkout (see below).
4. Optionally create a routine from
   [`examples/routine-daily-papers.md`](examples/routine-daily-papers.md).
   Choose how often it should run (every 1, 3, or 7 days; default 3)
   and a time in your timezone. Each run uses `--days N` for that same
   interval so nothing is missed between runs.

If you later copy the tree into another skills directory, copy `_shared`
and `daily-papers` and `paper-reader` together so imports keep working.

Install [MinerU](https://github.com/opendatalab/MinerU) separately and
make sure the `mineru` command works in the same environment the bot
uses. This project does not vendor MinerU; it calls the local CLI when
present. The internal equivalent is:

```bash
mineru -p "<pdf_path>" -o "<output_root>" --method auto --backend pipeline
```

Optional browser runtime, only needed for some publisher pages:

```bash
patchright install chromium
```

Optional NCBI and Elsevier keys go in `_shared/user-config.local.json`,
never in the public config or in chat.

## Configure

Edit `_shared/user-config.json` after the checkout is in place.

Minimum:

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

Use a POSIX path or a Windows path for `obsidian_vault`, depending on
the machine that runs the bot. Do not commit a personal home directory
or username.

Copy the local override for secrets:

```bash
cp _shared/user-config.local.json.example _shared/user-config.local.json
```

Then fill in `ncbi_api_key` and, if you need ScienceDirect full text,
`elsevier_api_key`. `_shared/user-config.local.json` is gitignored.

Useful knobs:

- `sources.biorxiv_categories` limits the bioRxiv slice (the example
  uses Evolutionary Biology, Genomics, and Zoology).
- `daily_papers.min_score` and `min_quartile` control how strict triage
  is. If the first run returns nothing, set `min_quartile` to `4` and
  `min_score` to `1`, then inspect `fetch/filter-audit.json`.
- `automation.git_commit` and `automation.git_push` default to false.
  Leave them false unless you really want the vault committed
  automatically.

## Everyday usage

Daily recommendations:

```text
今日论文推荐
过去3天论文推荐
过去一周论文推荐
2026-06-13 到 2026-06-16 论文推荐
今日论文推荐，关键词 convergent evolution taste receptor
```

Single-paper reading:

```text
读一下这篇论文 https://pubmed.ncbi.nlm.nih.gov/41803465/
快速看一下这篇论文 10.1101/2024.01.01.123456
批判性分析这篇论文 /path/to/paper.pdf
```

Refresh indexes:

```text
更新索引
```

The bot should run `python3 daily-papers/run_pipeline.py` (or
`paper-reader/run_reader.py`) from `REPO_ROOT`, write decisions and
notes itself, then publish through the finalize commands. Details are in
each skill's `SKILL.md`.

## Routine interval

[`examples/routine-daily-papers.md`](examples/routine-daily-papers.md) is
a ready-to-adapt Grok Bot routine prompt. Pick an interval of N days —
every 1, 3, or 7 days is a good starting set, and **3 is the default**,
because a narrow topic rarely has new papers every day. Each run should
use `--days N` so the lookback window is `[date-(N-1), date]` and
nothing is missed between runs. Choose a time in your timezone, for
example `0 8 * * *` (daily at 08:00), `0 8 */3 * *` or `@every 72h`
(every 3 days), or `0 8 */7 * *` (every 7 days). The saved prompt
should name your topics, the vault path or the config file to read,
whether to write full must-read notes, and whether to also send a short
WeChat digest.

The companion WeChat bridge is a separate repository. If it is not
installed, omit that step. When papers are recommended, the Obsidian
page is the main output; when none are, only the chat (and optional
WeChat) summary is sent.

## Browser sessions and human checks

Publisher PDF and figure extraction can use `patchright` with
per-publisher temporary profiles. The workflow does not copy your
personal browser profile. If a publisher shows an explicit CAPTCHA, the
skill does not click it. Record the limitation and fall back to an API,
abstract, or HTML evidence that you actually have. Institutional login
may need you in a visible browser once, and the check can reappear.

## Repository layout

```text
Daily-Paper-Bio/
├── daily-papers/            # fetch, score, enrich, review, notes, closeout
├── daily-papers-fetch/      # fetch skill
├── daily-papers-review/     # review skill
├── daily-papers-notes/      # must-read notes skill
├── paper-reader/            # single-paper reader
├── generate-mocs/           # Obsidian index generation
├── _shared/                 # config and shared helpers
├── examples/                # routine prompt and sample digest
├── codex/                   # Codex SKILL.md texts (optional)
├── playwright/              # optional Codex browser helper, unused by Grok Bot
└── README.md
```

## FAQ

**Do I have to use Obsidian?**

The files are Markdown, so you can read them anywhere. Obsidian is
recommended because the workflow uses wiki links, indexes, and concept
pages.

**Do I have to use MinerU?**

No, but it is strongly recommended. Without it, a paper cannot receive a
`full_text` note tier. The reader can still prepare abstract-level
notes when an abstract is available.

**Why did I get zero recommendations?**

First set `min_quartile` to `4` and `min_score` to `1`, then inspect
`RUN_DIR/fetch/filter-audit.json`. Typical causes are keywords that are
too narrow, a strict quartile filter, or negative keywords that match
too much. When nothing is recommended, the pipeline does not write
`DailyPapers/YYYY-MM-DD-论文推荐.md` or notes; the chat summary still
lists how many records each source fetched, that zero papers were
recommended, and the date window. If this happens often on a daily
schedule, switch the routine to every 3 or 7 days and keep `--days`
in sync with that interval.

**Does this automatically commit my Obsidian vault?**

No. `automation.git_commit` and `automation.git_push` are false by
default.

**Can this replace reading the paper?**

No. Treat it as triage, reading notes, and a starting point for
related-work organization. Generated comments can be wrong; check
important claims against the original paper.

**What happened to the Codex version?**

The November 2026 Codex `SKILL.md` files are under `codex/`, and they
use the same Python pipeline. See [`codex/README.md`](codex/README.md).

## Disclaimer

This is a personal research workflow, not a fully managed product.
AI-generated recommendations, comments, and notes may contain factual
errors, omissions, or misreadings. Use it as an assistant, not as a
replacement for your own judgment.

## License

Apache-2.0. See [LICENSE](LICENSE).

Some bundled helper assets keep their own notices, including files under
`playwright/`.
