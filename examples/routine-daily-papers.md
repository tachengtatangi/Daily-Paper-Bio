# Example Grok Bot routine: morning paper digest

This is a saved-prompt template, not a live routine. Copy it into a Grok
Bot routine, then replace the bracketed values. Do not put API keys,
webhook URLs, or personal account names in the prompt.

Suggested schedule: every morning in the user's timezone, for example
`0 8 * * *` at 08:00, flexible timing. Literature arrives on weekends
too, so a seven-day schedule is reasonable for this digest. If the user
only wants weekdays, use `0 8 * * 1-5`.

The prompt is written as an intent. Each run should read the skills in
this repository rather than baking in tool schemas.

## Saved prompt

Run the Daily Paper Bio morning digest from the checkout at
`[REPO_ROOT]`, following the `daily-papers` skill and its fetch, review,
and notes stages.

Read configuration from `[REPO_ROOT]/_shared/user-config.json`, overlaid
by `[REPO_ROOT]/_shared/user-config.local.json` if that file exists. Do
not print keys or other secrets. The Obsidian vault path and topic lists
come from that config. The current example profile is bat chemoreceptor
evolution (olfactory, taste, and vomeronasal receptors). If the user has
replaced those topics, use the values now in the config.

Use today's date in the user's timezone as `--date`, with `--days 1`.
First check `pending-notes` and resume any unfinished must-read jobs
from earlier runs. Then start a new fetch for the date window. If fetch
or an enabled source fails, stop, and report the failure; do not publish
a fake zero-result page.

Write structured review decisions for the candidates, then run a distinct
audit pass with a different UUID before finalize, as the review skill
describes. After the recommendation page is published, prepare evidence
and write must-read notes for obligations in the run manifest only.
Skip or defer notes that are blocked by publisher access; report them
clearly. Close out the run so completed note links, history, and MOCs
update.

Produce a short digest for the user: the recommendation file path, how
many papers were fetched and how many were must-read / worth-read /
skip, one or two sentences on the daily judgment, and the must-read
titles with a one-line reason each. If no candidates survived triage
after a fully successful fetch, say so in one sentence.

Optional WeChat step: only if the companion WeChat Grok bridge
(`wechat-grok-bridge-public`) is installed and already configured on
this machine, also send that same short digest as plain text, no
Markdown. If the bridge is missing, skip this step and say that only
the Obsidian page and this chat summary were written.

Deliver the result to the user in this Grok Bot chat. If nothing new
was found after a successful fetch, still send the one-sentence
zero-result note. If the run failed, send the error and which stage
stopped. Use WakeParent only when the user must take an action, such as
a publisher CAPTCHA or a missing vault path.
