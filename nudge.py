#!/usr/bin/env python3
"""
RisingWave PR nudger.

Pulls open PRs from risingwavelabs/risingwave, classifies each PR to a module
owner by file path / label, filters those that are stale (open > 3 days, not
draft, not yet approved), and prints / posts a Slack-formatted nudge message.

Env:
  GH_TOKEN     GitHub token with `repo` scope. Required.
  SLACK_WEBHOOK Slack incoming webhook URL. Optional. If unset, dry-run (stdout).
  STALE_DAYS   Override the 3-day threshold. Optional.
"""

import html
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

REPO_OWNER = "risingwavelabs"
REPO_NAME = "risingwave"
STALE_DAYS = int(os.environ.get("STALE_DAYS", "3"))
ACTIVE_DAYS = int(os.environ.get("ACTIVE_DAYS", "14"))

# Per RisingWave Module HA Model (Primary owners only; Shadow TBD) + boss's
# refinement to split Connector into cdc / sink / source.
# Order matters: first matching module wins. More-specific patterns precede
# more-generic ones (cdc + iceberg before generic sink/source; sink/source
# before generic connector fallback).
MODULE_RULES = [
    ("cdc", [
        "src/connector/src/source/cdc/",
        "java/connector-node/",
    ], ["cdc"], [
        ("wcy-fdu", "congyi-wang"),  # boss self-assigns to CDC reviews
    ]),
    ("iceberg", [
        "src/connector/src/sink/iceberg/",
        "src/connector/src/source/iceberg/",
    ], [], [
        ("chenzl25", "Dylan"),
    ]),
    ("sink", [
        "src/connector/src/sink/",
    ], [], [
        ("xiangjinwu", "Xiangjin"),
        ("Bohan-Zhang-RW", "bohan zhang"),  # GitHub username TBD-confirmed
    ]),
    ("source", [
        "src/connector/src/source/",
        "src/connector/src/parser/",
    ], [], [
        ("xiangjinwu", "Xiangjin"),
        ("Bohan-Zhang-RW", "bohan zhang"),
    ]),
    ("streaming", ["src/stream/"], [], [
        ("chenzl25", "Dylan"),
        ("yuhao-su", "Yuhao"),
    ]),
    ("storage", ["src/storage/"], [], [
        ("wenym1", "Yiming Wen"),
        ("li0k", "Yu Li"),
    ]),
    ("batch", ["src/batch/"], [], [
        ("zwang28", "Zheng"),
        ("chenzl25", "Dylan"),
    ]),
    ("connector", [  # leftover connector paths not caught above
        "src/connector/",
    ], ["connector"], [
        ("xiangjinwu", "Xiangjin"),
        ("Bohan-Zhang-RW", "bohan zhang"),
    ]),
    ("meta", ["src/meta/"], [], [
        ("wenym1", "Yiming Wen"),
    ]),
]

# Per-author reviewer override: keyed by PR author GitHub username, value is the
# reviewer to use instead of the module's primaries. Boss-decreed.
AUTHOR_OVERRIDES = {
    "Bohan-Zhang-RW": ("??-patrick-gh", "Patrick"),  # Patrick's GitHub username TBD
}

# Cross-module round-robin pool: used when (a) PR doesn't match any module, or
# (b) the only module primary IS the PR author (anti-self-review fallback).
ROUND_ROBIN = [
    ("chenzl25", "Dylan"),
    ("yuhao-su", "Yuhao"),
    ("wenym1", "Yiming Wen"),
    ("li0k", "Yu Li"),
    ("zwang28", "Zheng"),
    ("xiangjinwu", "Xiangjin"),
]


GRAPHQL_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 50, states: OPEN, orderBy: {field: CREATED_AT, direction: DESC}, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        title
        url
        isDraft
        createdAt
        updatedAt
        author { login }
        reviewDecision
        labels(first: 20) { nodes { name } }
        files(first: 100) { nodes { path } }
      }
    }
  }
}
"""


def gh_graphql(token, cursor=None):
    body = json.dumps({
        "query": GRAPHQL_QUERY,
        "variables": {"owner": REPO_OWNER, "name": REPO_NAME, "cursor": cursor},
    }).encode()
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "rw-pr-nudger",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def fetch_all_open_prs(token):
    prs = []
    cursor = None
    while True:
        resp = gh_graphql(token, cursor)
        if "errors" in resp:
            raise RuntimeError(f"GraphQL errors: {resp['errors']}")
        page = resp["data"]["repository"]["pullRequests"]
        prs.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return prs
        cursor = page["pageInfo"]["endCursor"]


def _module_for(pr):
    """Return (module_name, [reviewer candidates]) or (None, []) if unmapped."""
    label_names = {l["name"].lower() for l in pr["labels"]["nodes"]}
    paths = [f["path"] for f in pr["files"]["nodes"]]

    for module, path_patterns, label_keywords, reviewers in MODULE_RULES:
        if any(any(p.startswith(pat) for pat in path_patterns) for p in paths):
            return module, reviewers
        if any(any(kw in lbl for kw in label_keywords) for lbl in label_names):
            return module, reviewers
    return None, []


def classify(pr):
    """Return (module_label, github_user, slack_handle).

    Rules:
      1. Per-author override (boss-decreed) takes top priority.
      2. Otherwise route by module; if author is one of the primaries, pick
         a different primary (anti-self-review).
      3. If author is the sole primary, fall back to cross-module round-robin
         skipping the author.
      4. Unmapped paths (e.g. src/frontend/) go to round-robin too with a
         "(unmapped)" module label so it surfaces in the UI for follow-up.
    """
    author = pr["author"]["login"] if pr["author"] else None

    # 1. Per-author override.
    if author and author in AUTHOR_OVERRIDES:
        gh_user, slack = AUTHOR_OVERRIDES[author]
        module, _ = _module_for(pr)
        return (module or "unmapped") + " (override)", gh_user, slack

    module, reviewers = _module_for(pr)

    if reviewers:
        # 2. Anti-self-review: exclude author from candidates.
        candidates = [r for r in reviewers if r[0] != author]
        if candidates:
            gh_user, slack = candidates[0]
            return module, gh_user, slack
        # 3. Author is the only primary — fall back to round-robin (skip author).
        rr = [r for r in ROUND_ROBIN if r[0] != author]
        gh_user, slack = rr[pr["number"] % len(rr)]
        return f"{module} (author-only → rr)", gh_user, slack

    # 4. Unmapped path (e.g. src/frontend/, src/sqlparser/, etc.).
    rr = [r for r in ROUND_ROBIN if r[0] != author]
    gh_user, slack = rr[pr["number"] % len(rr)]
    return "unmapped", gh_user, slack


def is_dependabot(pr):
    return bool(pr["author"]) and pr["author"]["login"] in ("dependabot", "dependabot[bot]")


def is_stale(pr, now):
    if pr["isDraft"]:
        return False
    if pr["reviewDecision"] == "APPROVED":
        return False
    if is_dependabot(pr):
        return False
    created = datetime.fromisoformat(pr["createdAt"].replace("Z", "+00:00"))
    if (now - created) < timedelta(days=STALE_DAYS):
        return False
    updated = datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00"))
    if (now - updated) > timedelta(days=ACTIVE_DAYS):
        return False
    return True


def _age_days(iso, now):
    return (now - datetime.fromisoformat(iso.replace("Z", "+00:00"))).days


def format_slack(stale_prs, now):
    if not stale_prs:
        return f"✅ No stale PRs (open > {STALE_DAYS}d, updated within {ACTIVE_DAYS}d, non-draft, non-dependabot, not approved). Nice."

    by_module = {}
    for pr, module, gh_user, slack in stale_prs:
        by_module.setdefault((module, slack), []).append(pr)

    lines = [f"⏰ *RisingWave PR nudge* — {len(stale_prs)} active PR(s) waiting for review (open >{STALE_DAYS}d, updated within {ACTIVE_DAYS}d, sorted by idle desc):"]
    for (module, slack), prs in sorted(by_module.items()):
        lines.append(f"\n*[{module}]* → @{slack}")
        # Most-idle first inside each module.
        for pr in sorted(prs, key=lambda p: p["updatedAt"]):
            age = _age_days(pr["createdAt"], now)
            idle = _age_days(pr["updatedAt"], now)
            author = pr["author"]["login"] if pr["author"] else "?"
            lines.append(f"  • <{pr['url']}|#{pr['number']}> {pr['title']} · `{author}` · open {age}d · idle {idle}d")
    return "\n".join(lines)


HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<title>RisingWave PR Nudge</title>
<style>
  :root {{
    --bg: #0a0d12;
    --bg-grad: radial-gradient(ellipse 100% 60% at 50% -10%, rgba(88,166,255,0.08), transparent 60%), #0a0d12;
    --panel: #11161d;
    --panel-2: #161c25;
    --border: #232a35;
    --border-strong: #2d3543;
    --text: #e6edf3;
    --text-2: #c9d1d9;
    --muted: #7d8590;
    --link: #58a6ff;
    --link-dim: #4493d8;
    --green: #3fb950;
    --yellow: #d29922;
    --orange: #db6d28;
    --red: #f85149;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", Helvetica, sans-serif;
    background: var(--bg-grad);
    color: var(--text);
    padding: 40px 24px 80px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }}
  .wrap {{ max-width: 1180px; margin: 0 auto; }}
  header {{
    display: flex; align-items: flex-start; justify-content: space-between;
    margin-bottom: 36px; gap: 24px;
  }}
  header h1 {{
    margin: 0; font-size: 2em; font-weight: 700; letter-spacing: -0.025em;
    background: linear-gradient(135deg, #ffffff 0%, #a3b3c2 100%);
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }}
  header h1 .accent {{
    background: linear-gradient(135deg, #58a6ff 0%, #a371f7 100%);
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }}
  header .meta {{ color: var(--muted); font-size: 0.82em; text-align: right; line-height: 1.6; }}
  header .meta b {{ color: var(--text-2); font-weight: 500; }}

  .toolbar {{
    display: flex; gap: 8px; align-items: center;
    margin: 0 0 24px; padding: 10px 14px; background: var(--panel);
    border: 1px solid var(--border); border-radius: 10px;
  }}
  .toolbar .label {{ color: var(--muted); font-size: 0.82em; }}
  .toolbar button {{
    background: transparent; color: var(--muted); border: 1px solid var(--border);
    border-radius: 6px; padding: 4px 10px; font-size: 0.8em; cursor: pointer;
    transition: all .12s ease;
  }}
  .toolbar button:hover {{ background: var(--panel-2); color: var(--text-2); border-color: var(--border-strong); }}
  .toolbar .grow {{ flex: 1; }}
  .toolbar .muted-count {{ color: var(--muted); font-size: 0.8em; }}

  .stats {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
    gap: 12px; margin-bottom: 36px;
  }}
  .stat {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px 18px; transition: all .18s ease; position: relative; overflow: hidden;
  }}
  .stat:hover {{ transform: translateY(-1px); border-color: var(--border-strong); }}
  .stat .n {{ font-size: 2.1em; font-weight: 700; line-height: 1; letter-spacing: -0.02em; }}
  .stat .l {{ color: var(--muted); font-size: 0.72em; text-transform: uppercase; letter-spacing: 0.08em; margin-top: 8px; font-weight: 500; }}
  .stat.sev-red .n {{ color: var(--red); }}
  .stat.sev-orange .n {{ color: var(--orange); }}
  .stat.sev-yellow .n {{ color: var(--yellow); }}

  .module {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
    margin-bottom: 20px; overflow: hidden;
    animation: fadeIn .35s ease both;
  }}
  .module-head {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 14px 20px; background: linear-gradient(180deg, var(--panel-2) 0%, var(--panel) 100%);
    border-bottom: 1px solid var(--border);
  }}
  .module-head .name {{ font-size: 1.0em; font-weight: 600; display: flex; align-items: center; gap: 10px; }}
  .module-head .name .dot {{ width: 6px; height: 6px; border-radius: 50%;
    background: var(--link); box-shadow: 0 0 8px rgba(88,166,255,0.6); }}
  .module-head .name .count {{
    color: var(--muted); font-size: 0.78em; padding: 2px 8px;
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 20px;
    font-weight: 500;
  }}
  .module-head .owner {{ color: var(--muted); font-size: 0.85em; }}
  .module-head .owner b {{ color: var(--link); font-weight: 600; }}

  .pr {{
    display: grid; grid-template-columns: 70px 1fr auto auto;
    gap: 16px; align-items: center; padding: 14px 18px 14px 14px;
    border-bottom: 1px solid var(--border); border-left: 3px solid transparent;
    transition: background .12s ease, border-left-color .12s ease;
  }}
  .pr:last-child {{ border-bottom: none; }}
  .pr:hover {{ background: rgba(255,255,255,0.02); }}
  .pr.sev-green {{ border-left-color: var(--green); }}
  .pr.sev-yellow {{ border-left-color: var(--yellow); }}
  .pr.sev-orange {{ border-left-color: var(--orange); }}
  .pr.sev-red {{ border-left-color: var(--red); }}
  .pr.muted {{ opacity: 0.4; }}
  .pr.muted:hover {{ opacity: 0.7; }}

  .pr .num a {{
    font-family: "JetBrains Mono", ui-monospace, SFMono-Regular, monospace; font-size: 0.88em;
    color: var(--link); text-decoration: none; font-weight: 500;
  }}
  .pr .num a:hover {{ text-decoration: underline; color: var(--link-dim); }}
  .pr .body .title {{ font-weight: 500; color: var(--text); font-size: 0.94em; }}
  .pr .body .author {{ color: var(--muted); font-size: 0.78em; margin-top: 4px; }}
  .pr .body .author code {{
    background: var(--panel-2); padding: 1px 6px; border-radius: 4px;
    font-family: "JetBrains Mono", ui-monospace, SFMono-Regular, monospace; font-size: 0.92em;
    color: var(--text-2); border: 1px solid var(--border);
  }}

  .badges {{ display: flex; gap: 6px; }}
  .badge {{
    display: inline-flex; flex-direction: column; align-items: center; justify-content: center;
    padding: 6px 10px; border-radius: 8px; min-width: 58px;
    font-size: 0.65em; text-transform: uppercase; letter-spacing: 0.06em;
    background: var(--panel-2); border: 1px solid var(--border); color: var(--muted);
    font-weight: 500;
  }}
  .badge .v {{ font-size: 1.55em; font-weight: 700; color: var(--text); line-height: 1; margin-bottom: 2px; letter-spacing: -0.01em; }}
  .badge.sev-green {{ border-color: rgba(63,185,80,0.4); background: rgba(63,185,80,0.05); }}
  .badge.sev-green .v {{ color: var(--green); }}
  .badge.sev-yellow {{ border-color: rgba(210,153,34,0.4); background: rgba(210,153,34,0.05); }}
  .badge.sev-yellow .v {{ color: var(--yellow); }}
  .badge.sev-orange {{ border-color: rgba(219,109,40,0.4); background: rgba(219,109,40,0.05); }}
  .badge.sev-orange .v {{ color: var(--orange); }}
  .badge.sev-red {{
    border-color: rgba(248,81,73,0.5); background: rgba(248,81,73,0.08);
    animation: pulse 2.4s ease-in-out infinite;
  }}
  .badge.sev-red .v {{ color: var(--red); }}

  .mute-btn {{
    background: transparent; border: 1px solid var(--border); color: var(--muted);
    border-radius: 6px; padding: 6px 8px; cursor: pointer; font-size: 1em;
    transition: all .12s ease; line-height: 1;
  }}
  .mute-btn:hover {{ background: var(--panel-2); border-color: var(--border-strong); color: var(--text); }}
  .pr.muted .mute-btn {{ color: var(--yellow); border-color: rgba(210,153,34,0.4); }}

  .muted-section {{
    margin-top: 32px; background: var(--panel); border: 1px solid var(--border);
    border-radius: 12px; overflow: hidden;
  }}
  .muted-head {{
    padding: 12px 18px; color: var(--muted); font-size: 0.88em;
    background: linear-gradient(180deg, var(--panel-2) 0%, var(--panel) 100%);
    border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 10px;
  }}
  .muted-list {{ overflow: hidden; }}

  .empty {{
    text-align: center; padding: 80px 20px; color: var(--green);
    font-size: 1.5em; background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
  }}

  footer {{ color: var(--muted); font-size: 0.78em; text-align: center; margin-top: 48px; }}
  footer a {{ color: var(--link); text-decoration: none; }}

  @keyframes fadeIn {{
    from {{ opacity: 0; transform: translateY(8px); }}
    to   {{ opacity: 1; transform: translateY(0); }}
  }}
  @keyframes pulse {{
    0%, 100% {{ box-shadow: 0 0 0 0 rgba(248,81,73,0); }}
    50%      {{ box-shadow: 0 0 0 4px rgba(248,81,73,0.18); }}
  }}

  @media (max-width: 700px) {{
    .pr {{ grid-template-columns: 1fr auto; gap: 10px; }}
    .pr .body {{ grid-column: 1 / -1; order: 2; }}
    .pr .badges {{ order: 3; }}
    .pr .mute-btn {{ order: 4; }}
    .pr .num {{ order: 1; }}
    header {{ flex-direction: column; align-items: flex-start; gap: 8px; }}
    header .meta {{ text-align: left; }}
  }}
</style></head>
<body><div class="wrap">
<header>
  <h1>RisingWave <span class="accent">PR Nudge</span></h1>
  <div class="meta"><b>{generated_at}</b><br>open &gt;{stale}d · updated within {active}d · non-draft · non-dependabot · not approved · sorted by idle desc</div>
</header>
{body}
<footer>generated by <a href="https://github.com/wcy-fdu/rw-pr-nudger">rw-pr-nudger</a> · mute state stored in browser localStorage</footer>
</div>
<script>
  const MUTE_KEY = "rw-pr-nudger:muted";
  function loadMuted() {{
    try {{ return new Set(JSON.parse(localStorage.getItem(MUTE_KEY) || "[]")); }}
    catch (e) {{ return new Set(); }}
  }}
  function saveMuted(s) {{ localStorage.setItem(MUTE_KEY, JSON.stringify([...s])); }}
  function refresh() {{
    const muted = loadMuted();
    let mutedCount = 0;
    document.querySelectorAll(".pr[data-pr]").forEach(el => {{
      const n = el.dataset.pr;
      const isMuted = muted.has(n);
      el.classList.toggle("muted", isMuted);
      el.querySelector(".mute-btn").textContent = isMuted ? "🔔" : "🔕";
      el.querySelector(".mute-btn").title = isMuted ? "Unmute" : "Mute (low priority)";
      // Move muted items to the muted-list section.
      const target = isMuted ? document.querySelector(".muted-list") : el.dataset.home && document.querySelector(el.dataset.home);
      if (target && el.parentElement !== target) target.appendChild(el);
      if (isMuted) mutedCount++;
    }});
    const ms = document.querySelector(".muted-section");
    if (ms) ms.style.display = mutedCount > 0 ? "" : "none";
    document.querySelectorAll(".muted-count").forEach(el => el.textContent = mutedCount + " muted");
  }}
  document.addEventListener("click", e => {{
    const btn = e.target.closest(".mute-btn");
    if (!btn) return;
    e.preventDefault();
    e.stopPropagation();
    const row = btn.closest(".pr");
    if (!row) return;
    const n = row.dataset.pr;
    const muted = loadMuted();
    const wasMuted = muted.has(n);
    if (wasMuted) muted.delete(n); else muted.add(n);
    saveMuted(muted);
    refresh();
    if (!wasMuted) {{
      const sec = document.querySelector(".muted-section");
      if (sec) sec.scrollIntoView({{behavior: "smooth", block: "nearest"}});
    }}
  }});
  document.querySelector(".clear-muted")?.addEventListener("click", () => {{
    localStorage.removeItem(MUTE_KEY); refresh();
  }});
  refresh();
  console.log("[rw-pr-nudger] mute handler ready");
</script>
</body></html>"""


def _severity(idle):
    if idle >= 11:
        return "red"
    if idle >= 6:
        return "orange"
    if idle >= 3:
        return "yellow"
    return "green"


def format_html(stale_prs, now):
    generated = now.strftime("%Y-%m-%d %H:%M UTC")

    if not stale_prs:
        body = "<div class='empty'>✅ No active stale PRs. Inbox zero.</div>"
        return HTML_TEMPLATE.format(generated_at=generated, stale=STALE_DAYS, active=ACTIVE_DAYS, body=body)

    sev_counts = {"red": 0, "orange": 0, "yellow": 0, "green": 0}
    for pr, _, _, _ in stale_prs:
        sev_counts[_severity(_age_days(pr["updatedAt"], now))] += 1

    stats_html = (
        "<div class='stats'>"
        f"<div class='stat'><div class='n'>{len(stale_prs)}</div><div class='l'>Total active PRs</div></div>"
        f"<div class='stat sev-red'><div class='n'>{sev_counts['red']}</div><div class='l'>Idle ≥ 11d</div></div>"
        f"<div class='stat sev-orange'><div class='n'>{sev_counts['orange']}</div><div class='l'>Idle 6–10d</div></div>"
        f"<div class='stat sev-yellow'><div class='n'>{sev_counts['yellow']}</div><div class='l'>Idle 3–5d</div></div>"
        f"<div class='stat'><div class='n'>{sev_counts['green']}</div><div class='l'>Idle 0–2d</div></div>"
        "</div>"
    )

    toolbar_html = (
        "<div class='toolbar'>"
        "<span class='label'>🔕 Mute toggle stores priority in your browser. PRs you mute drop to the bottom and stay there next time you load this page.</span>"
        "<span class='grow'></span>"
        "<span class='muted-count'>0 muted</span>"
        "<button class='clear-muted'>Clear all mutes</button>"
        "</div>"
    )

    by_module = {}
    for pr, module, gh_user, slack in stale_prs:
        by_module.setdefault((module, gh_user, slack), []).append(pr)

    def module_max_idle(item):
        return max(_age_days(p["updatedAt"], now) for p in item[1])

    def _row(pr, module_id):
        age = _age_days(pr["createdAt"], now)
        idle = _age_days(pr["updatedAt"], now)
        sev = _severity(idle)
        author = pr["author"]["login"] if pr["author"] else "?"
        return (
            f"<div class='pr sev-{sev}' data-pr='{pr['number']}' data-home='#{module_id} .pr-list'>"
            f"<div class='num'><a href='{html.escape(pr['url'])}'>#{pr['number']}</a></div>"
            f"<div class='body'><div class='title'>{html.escape(pr['title'])}</div>"
            f"<div class='author'>by <code>{html.escape(author)}</code></div></div>"
            f"<div class='badges'>"
            f"<div class='badge'><div class='v'>{age}</div>open d</div>"
            f"<div class='badge sev-{sev}'><div class='v'>{idle}</div>idle d</div>"
            f"</div>"
            f"<button class='mute-btn' title='Mute (low priority)'>🔕</button>"
            f"</div>"
        )

    parts = [stats_html, toolbar_html]
    for i, ((module, gh_user, slack), prs) in enumerate(sorted(by_module.items(), key=module_max_idle, reverse=True)):
        module_id = f"mod-{i}"
        rows = "".join(_row(pr, module_id) for pr in sorted(prs, key=lambda p: p["updatedAt"]))
        parts.append(
            f"<section class='module' id='{module_id}'>"
            f"<div class='module-head'>"
            f"<div class='name'><span class='dot'></span>{html.escape(module)}"
            f"<span class='count'>{len(prs)}</span></div>"
            f"<div class='owner'>→ <b>@{html.escape(slack)}</b> <span style='opacity:.6'>({html.escape(gh_user)})</span></div>"
            f"</div>"
            f"<div class='pr-list'>{rows}</div>"
            f"</section>"
        )

    parts.append(
        "<section class='muted-section' style='display:none'>"
        "<div class='muted-head'>🔕 Muted PRs <span class='muted-count'></span></div>"
        "<div class='muted-list'></div>"
        "</section>"
    )

    return HTML_TEMPLATE.format(generated_at=generated, stale=STALE_DAYS, active=ACTIVE_DAYS, body="".join(parts))


def post_slack(webhook, text):
    body = json.dumps({"text": text}).encode()
    req = urllib.request.Request(
        webhook, data=body,
        headers={"Content-Type": "application/json", "User-Agent": "rw-pr-nudger"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, r.read().decode()


def main():
    token = os.environ.get("GH_TOKEN")
    if not token:
        print("ERROR: GH_TOKEN not set", file=sys.stderr)
        sys.exit(1)

    print(f"Fetching open PRs from {REPO_OWNER}/{REPO_NAME}...", file=sys.stderr)
    prs = fetch_all_open_prs(token)
    print(f"  total open: {len(prs)}", file=sys.stderr)

    now = datetime.now(timezone.utc)
    stale = []
    for pr in prs:
        if not is_stale(pr, now):
            continue
        module, gh_user, slack = classify(pr)
        stale.append((pr, module, gh_user, slack))
    print(f"  active candidates (open>{STALE_DAYS}d, updated<={ACTIVE_DAYS}d, non-draft, non-dependabot, not approved): {len(stale)}", file=sys.stderr)

    text = format_slack(stale, now)
    print(text)

    html_out = os.environ.get("HTML_OUT")
    if html_out:
        with open(html_out, "w") as f:
            f.write(format_html(stale, now))
        print(f"\nHTML written to {html_out}", file=sys.stderr)

    webhook = os.environ.get("SLACK_WEBHOOK")
    if webhook:
        status, body = post_slack(webhook, text)
        print(f"\nSlack post status: {status}", file=sys.stderr)


if __name__ == "__main__":
    main()
