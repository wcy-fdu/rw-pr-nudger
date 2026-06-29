# rw-pr-nudger

Nudges reviewers for stale-but-active PRs in `risingwavelabs/risingwave` every other weekday at 11:00 Asia/Shanghai.

## What it does

- Pulls all open PRs from `risingwavelabs/risingwave` via GitHub GraphQL.
- Keeps PRs that are: open > 3 days, updated within 14 days, non-draft, non-dependabot, not approved.
- Classifies each PR to a module owner by file path / label. Unmatched PRs round-robin across the 6 owners by PR number.
- Posts a grouped Slack message and publishes the same view as a static GitHub Pages site.

## Setup

1. Push to a GitHub repo (any owner, public or private).
2. Add secret `SLACK_WEBHOOK` — incoming webhook URL for the target Slack channel.
3. (Optional) Add secret `RW_READ_TOKEN` — a PAT with `repo` scope. Default `GITHUB_TOKEN` only works if the repo is in the `risingwavelabs` org or the repo itself has access; otherwise create a fine-grained PAT with read access to `risingwavelabs/risingwave`.
4. In repo Settings → Pages, set source to "GitHub Actions".
5. Run `PR Nudge` workflow manually (`workflow_dispatch`) to verify. After success, the cron takes over (Mon/Wed/Fri 11:00 Asia/Shanghai).

## Module routing

| Module | GitHub | Slack |
|---|---|---|
| cdc (`src/connector/src/source/cdc/`, `java/connector-node/`, label `cdc`) | wcy-fdu | @congyi-wang |
| meta (`src/meta/`) | wenym1 | @yiming |
| frontend (`src/frontend/`) | chenzl25 | @Dylan |
| stream (`src/stream/`) | xiangjinwu | @xiangjin |
| batch (`src/batch/`) | zwang28 | @wangzheng |
| storage (`src/storage/`) | li0k | @liyu |
| _unmatched_ | round-robin | round-robin |

Edit `MODULE_RULES` / `ROUND_ROBIN` in `nudge.py` to adjust.

## Local dry-run

```bash
GH_TOKEN=$(gh auth token) HTML_OUT=/tmp/pr-nudge.html python3 nudge.py
```

Prints the Slack message to stdout and writes the static HTML view to `/tmp/pr-nudge.html`.

Optional env: `STALE_DAYS` (default 3), `ACTIVE_DAYS` (default 14).
