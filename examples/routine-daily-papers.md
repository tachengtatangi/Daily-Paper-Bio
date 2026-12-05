# Example Grok Bot routine: morning paper digest

This is a saved-prompt template, not a live routine. Copy it into a Grok
Bot routine, then replace the bracketed values. Do not put API keys,
webhook URLs, or personal account names in the prompt.

Suggested schedule: every N days at a time in the user's timezone.
Recommend an interval of 1, 3, or 7 days; **default 3**, because a
narrow topic rarely has new papers every day. Examples: `0 8 * * *`
(daily at 08:00), `0 8 */3 * *` or `@every 72h` (every 3 days),
`0 8 */7 * *` (every 7 days). If the user only wants weekdays on a
daily interval, use `0 8 * * 1-5`.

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

Use today's date in the user's timezone as `--date`, with `--days N`
matching the routine interval (default 3). First check `pending-notes`
and resume any unfinished must-read jobs from earlier runs. Then start a
new fetch for the date window. If fetch or an enabled source fails,
stop, and report the failure; do not publish a fake zero-result page.

Write structured review decisions for the candidates, then run a distinct
audit pass with a different UUID before finalize, as the review skill
describes. If finalize returns `no_recommendations` (no must-read and no
worth-read, including a confirmed empty fetch), do not write a
recommendation page or notes. Just report fetched counts per source, that
0 papers were relevant or recommended, and the date window. Closeout may
still run to update history; it must not create a vault page in this
case. Only when something was recommended, prepare evidence and write
must-read notes for obligations in the run manifest, then close out so
note links, history, and MOCs update. Skip or defer notes that are
blocked by publisher access; report them clearly.

Produce a short digest for the user: the recommendation file path (or
that no page was written), how many papers were fetched per source and
how many were must-read / worth-read / skip, one or two sentences on the
judgment when there is one, and the must-read titles with a one-line
reason each. If nothing was recommended after a fully successful fetch,
keep the chat note brief and do not invent a page.

Optional WeChat step: only if the companion WeChat Grok bridge
(`wechat-grok-bridge-public`) is installed and already configured on
this machine, also send that same short digest as plain text, no
Markdown. If the bridge is missing, skip this step and say that only
the vault page (when one was written) and this chat summary were delivered.

Deliver the result to the user in this Grok Bot chat. If nothing was
recommended after a successful fetch, send only the short counts-and-
window note, with no page. If the run failed, send the error and which
stage stopped. Use WakeParent only when the user must take an action,
such as a publisher CAPTCHA or a missing vault path.
