#!/usr/bin/env python3
"""
gfi-finder - find small, easy "good first issues" in active GitHub repos that
are used but not famous. No AI: GitHub's REST/search API + simple heuristics.

Standard library only (Python 3.8+). Works without a token, but a token raises
the API limit from 60 to 5,000 requests/hour, so use one:
    export GITHUB_TOKEN=ghp_...      (or have `gh auth login` done)

Examples:
    python gfi_finder.py                         # Python + Luau, defaults
    python gfi_finder.py --lang Python --deep --html report.html
    python gfi_finder.py --lang JavaScript --min-stars 20 --max-stars 800 --top 40
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API = "https://api.github.com"
__version__ = "1.0.0"
UA = f"gfi-finder/{__version__} (+https://github.com/eitan-campbell/gfi-finder)"
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "gfi-finder")
SEEN_FILE = os.path.join(CACHE_DIR, "seen.json")

DEFAULT_LANGS = ["Python", "Luau"]
DEFAULT_LABELS = [
    "good first issue", "good-first-issue", "easy", "beginner",
    "first-timers-only", "typo", "easy fix", "starter",
]
# title words for the extra "quick fix" search (max 5: GitHub allows 5 OR operators)
QUICKFIX_WORDS = ["typo", "misspelled", "broken link", "deprecated", "docstring"]
W_ISSUE = 0.65  # final score = 65% issue easiness + 35% repo health
EXTERNAL_ASSOC = {"CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE"}
MAINTAINER_ASSOC = {"OWNER", "MEMBER", "COLLABORATOR"}

# ---------------------------------------------------------------- heuristics
LABEL_POS = {
    r"\btypo": 25, r"good.?first": 10, r"first.?timers": 10, r"\beasy\b": 10,
    r"trivial": 12, r"beginner": 8, r"starter": 8, r"\bdocs?\b|documentation": 6,
    r"low.?hanging": 10, r"small": 6,
}
LABEL_NEG = {
    r"\bhard\b|difficult": -20, r"complex": -15, r"needs?.?(design|discussion|decision)": -15,
    r"blocked": -20, r"wontfix|won't fix|invalid|duplicate": -30, r"\bquestion\b": -8,
    r"\bepic\b|tracking|roadmap": -20, r"breaking": -10, r"in.?progress|claimed|assigned": -15,
    r"\bmedium\b": -6, r"enhancement|feature": -8, r"needs.?triage|triage": -3,
}
TEXT_POS = [
    r"\btypo", r"misspel", r"spelling", r"grammar", r"broken link", r"dead link", r"\b404\b",
    r"\brenam", r"\bwrong\b", r"incorrect", r"should be\b", r"instead of\b", r"off.by.one",
    r"missing import", r"deprecat", r"outdated", r"readme", r"docstring",
    r"one.line", r"single line", r"one.liner", r"small fix", r"simple fix", r"quick fix",
    r"easy fix", r"just need", r"simply", r"default value", r"\bconstant\b", r"version bump",
    r"pull requests? (are )?welcome", r"\bpr welcome", r"happy to (accept|review|merge)",
    r"\bwarning\b", r"error message", r"unused", r"whitespace", r"case.sensitiv",
]
TEXT_NEG = [
    r"refactor", r"redesign", r"rewrite", r"architect", r"\bimplement", r"feature request",
    r"add support", r"support for", r"proposal", r"\brfc\b", r"migrat", r"\bepic\b",
    r"roadmap", r"performance", r"investigat", r"\bdesign\b", r"overhaul", r"multiple files",
    r"\bport\b", r"new (api|module|command|backend|feature)", r"rework", r"race condition",
    r"memory leak", r"intermittent", r"flaky", r"cross.platform", r"\bci\b",
    r"write an? (example|tutorial|guide|blog|page|section|test suite)", r"\btranslat",
    r"add (an? )?(example|tutorial|guide|page|section|notebook)", r"\bcrash", r"segfault",
    r"(does not|doesn't|no) support", r"\bvideo\b", r"screenshots?", r"\bui\b|\bux\b", r"dashboard", r"integrat",
]
PINPOINT = re.compile(
    r"(blob/[0-9a-f]{7,40}/\S+#L\d+)|(#L\d+)|(\bline \d+\b)|"
    r"(\b[\w./-]+\.(py|luau|lua|js|ts|tsx|go|rs|rb|java|c|cpp|h|md|toml|ya?ml|json):\d+)",
    re.I,
)
CLAIM_RE = re.compile(
    r"(i('|’)?d like to (work|take|try)|can i (work|take|try)|i('|’)?ll (take|work|fix)|"
    r"assign (it )?(to )?me|working on (this|it)|i('|’)?m on it|opened a pr|submitted a pr|"
    r"i('|’)?ve (made|opened|created) a (pr|pull))",
    re.I,
)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def is_bot(user: dict | None) -> bool:
    if not user:
        return True
    login = (user.get("login") or "").lower()
    return user.get("type") == "Bot" or login.endswith("[bot]") or login.endswith("-bot")


# ---------------------------------------------------------------- GitHub client
class RateLimited(Exception):
    pass


class GitHub:
    def __init__(self, token: str | None, use_cache: bool = True, cache_hours: float = 6.0,
                 verbose: bool = False):
        self.token = token
        self.use_cache = use_cache
        self.cache_secs = cache_hours * 3600
        self.verbose = verbose
        self.calls = 0
        self.lock = threading.Lock()
        self.search_lock = threading.Lock()
        self.last_search = 0.0
        os.makedirs(CACHE_DIR, exist_ok=True)

    def _cache_path(self, url: str) -> str:
        return os.path.join(CACHE_DIR, hashlib.sha1(url.encode()).hexdigest() + ".json")

    def get(self, path: str, params: dict | None = None) -> object:
        url = path if path.startswith("http") else API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        cp = self._cache_path(url)
        cacheable = self.use_cache and "/rate_limit" not in url
        if cacheable and os.path.exists(cp) and time.time() - os.path.getmtime(cp) < self.cache_secs:
            with open(cp, encoding="utf-8") as f:
                return json.load(f)

        is_search = "/search/" in url
        if is_search:  # search API: 30/min with token, 10/min without
            with self.search_lock:
                gap = 2.1 if self.token else 6.1
                wait = self.last_search + gap - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last_search = time.time()

        for attempt in range(4):
            req = urllib.request.Request(url, headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": UA,
                "X-GitHub-Api-Version": "2022-11-28",
                **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
            })
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8"))
                with self.lock:
                    self.calls += 1
                if self.verbose:
                    print(f"  GET {url}", file=sys.stderr)
                if cacheable:
                    with open(cp, "w", encoding="utf-8") as f:
                        json.dump(data, f)
                return data
            except urllib.error.HTTPError as e:
                if e.code == 401 and self.token:
                    print("! Token rejected (401) - continuing without a token.", file=sys.stderr)
                    self.token = None
                    continue
                if e.code in (403, 429):
                    reset = e.headers.get("X-RateLimit-Reset")
                    remaining = e.headers.get("X-RateLimit-Remaining")
                    retry_after = e.headers.get("Retry-After")
                    body = e.read().decode("utf-8", "replace")
                    if remaining != "0" and not retry_after and "rate limit" not in body.lower():
                        raise RuntimeError(f"GitHub refused {url} (HTTP {e.code}): {body[:200]}") from None
                    wait = int(retry_after) if retry_after else (
                        max(0, int(reset) - int(time.time())) + 1 if reset and remaining == "0" else 20)
                    if wait > 75:
                        raise RateLimited(
                            f"GitHub rate limit hit; resets in ~{wait // 60} min. "
                            "Set GITHUB_TOKEN for 5,000 requests/hour.") from None
                    print(f"  rate limited, waiting {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                if e.code in (404, 409, 410, 451):
                    return None
                if e.code >= 500 and attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError):
                if attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        return None


def find_token(cli_token: str | None) -> str | None:
    if cli_token:
        return cli_token
    for var in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(var):
            return os.environ[var]
    try:
        out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
        tok = out.stdout.strip()
        return tok or None
    except (OSError, subprocess.SubprocessError):
        return None


# ---------------------------------------------------------------- steps
def search_issues(gh: GitHub, lang: str, since: dt.date, pages: int, max_comments: int,
                  labels: list[str] | None = None, title_words: list[str] | None = None) -> list[dict]:
    """Label search (any of the labels) or title-keyword search (any of the words)."""
    lang_q = json.dumps(lang) if " " in lang else lang
    q = (f"is:issue is:open no:assignee archived:false -linked:pr language:{lang_q} "
         f"updated:>={since.isoformat()} comments:<={max_comments} ")
    if labels:
        q += "label:" + ",".join(f'"{l}"' for l in labels)
    else:
        q += "in:title " + " OR ".join(f'"{w}"' if " " in w else w for w in title_words[:5])
    found = []
    for page in range(1, pages + 1):
        data = gh.get("/search/issues", {"q": q, "sort": "updated", "order": "desc",
                                         "per_page": 100, "page": page})
        items = (data or {}).get("items", [])
        found.extend(items)
        if len(items) < 100:
            break
    return found


def repo_meta_batch(gh: GitHub, names: list[str]) -> dict[str, dict]:
    """Repo metadata via search/repositories, ~8 repos per call (works in both backends)."""
    out: dict[str, dict] = {}
    chunk: list[str] = []

    def flush():
        if not chunk:
            return
        data = gh.get("/search/repositories", {"q": " ".join(f"repo:{n}" for n in chunk), "per_page": 100})
        for it in (data or {}).get("items", []):
            out[it["full_name"].lower()] = it
        chunk.clear()

    for n in names:
        if len(" ".join(f"repo:{x}" for x in chunk + [n])) > 240:
            flush()
        chunk.append(n)
    flush()
    return out


def base_info(repo: dict) -> dict:
    return {
        "full_name": repo["full_name"],
        "url": repo.get("html_url"),
        "description": repo.get("description") or "",
        "stars": repo.get("stargazers_count", 0),
        "forks": repo.get("forks_count", 0),
        "archived": repo.get("archived", False),
        "fork": repo.get("fork", False),
        "language": repo.get("language"),
        "created_at": repo.get("created_at"),
        "pushed_at": repo.get("pushed_at"),
        "license": (repo.get("license") or {}).get("spdx_id"),
        "open_issues": repo.get("open_issues_count", 0),
        "topics": repo.get("topics", []),
    }


def pr_stats(merged: list[dict], total_merged: int, owner: str) -> dict:
    """merged: dicts with user, author_association, created_at, merged_at.

    GitHub labels org members with private membership as CONTRIBUTOR, so the
    association alone overcounts outsiders. An outside PR here = author is not
    the owner, not a maintainer association, and not a frequent committer
    (>= 3 PRs and >= 15% of merged PRs in the window = core team)."""
    human = [p for p in merged if not is_bot(p.get("user"))]
    counts: dict[str, int] = {}
    for p in human:
        counts[p["user"]["login"]] = counts.get(p["user"]["login"], 0) + 1
    core = {u for u, c in counts.items() if c >= 3 and c >= 0.15 * len(human)}
    core.add(owner.lower())
    external = [p for p in human
                if p["user"]["login"].lower() not in {c.lower() for c in core}
                and p.get("author_association") not in MAINTAINER_ASSOC]
    first = [p for p in external if p.get("author_association") in ("FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER")]
    days = [(parse_ts(p["merged_at"]) - parse_ts(p["created_at"])).total_seconds() / 86400
            for p in (external or human)]
    last = max((parse_ts(p["merged_at"]) for p in merged), default=None)
    # sample is capped at 100: scale the human count up to the true total
    scale = total_merged / len(merged) if merged and total_merged > len(merged) else 1
    return {
        "merged_prs": total_merged,
        "merged_human_prs": round(len(human) * scale),
        "external_merged": len(external),
        "external_authors": len({p["user"]["login"] for p in external}),
        "external_names": sorted({p["user"]["login"] for p in external})[:10],
        "first_timer_merged": len(first),
        "median_merge_days": round(statistics.median(days), 1) if days else None,
        "last_merge": last.isoformat() if last else None,
        "_external_numbers": [p["number"] for p in external][:6] or [p["number"] for p in human][:6],
    }


def reporter_count(issues: list[dict]) -> int:
    return len({i["user"]["login"] for i in issues
                if "pull_request" not in i and not is_bot(i.get("user"))
                and i.get("author_association") not in MAINTAINER_ASSOC})


def enrich_rest(gh: GitHub, info: dict, since: dt.datetime, deep: bool) -> dict:
    """Core REST API: fast with a token (5,000 req/h). 2 calls per repo (+6 with --deep)."""
    full = info["full_name"]
    pulls = gh.get(f"/repos/{full}/pulls", {"state": "closed", "sort": "updated",
                                            "direction": "desc", "per_page": 100}) or []
    merged = [p for p in pulls if p.get("merged_at") and parse_ts(p["merged_at"]) >= since]
    info.update(pr_stats(merged, len(merged), full.split("/")[0]))
    issues = gh.get(f"/repos/{full}/issues", {"state": "all", "per_page": 100,
                                              "since": since.strftime("%Y-%m-%dT%H:%M:%SZ")}) or []
    info["unique_reporters"] = reporter_count(
        [i for i in issues if parse_ts(i["created_at"]) >= since])
    info["small_merged"] = None
    if deep:
        sizes = []
        for n in info["_external_numbers"]:
            d = gh.get(f"/repos/{full}/pulls/{n}")
            if d:
                sizes.append(d.get("additions", 0) + d.get("deletions", 0))
        info["sample_pr_sizes"] = sizes
        info["small_merged"] = sum(1 for s in sizes if s <= 20)
    return info


def enrich_search(gh: GitHub, info: dict, since: dt.datetime, deep: bool) -> dict:
    """Search API only: no token needed (10 searches/min). 2 searches per repo."""
    full = info["full_name"]
    d = since.date().isoformat()
    res = gh.get("/search/issues", {"q": f"repo:{full} is:pr is:merged merged:>={d}",
                                    "sort": "updated", "order": "desc", "per_page": 100}) or {}
    merged = [{**p, "merged_at": (p.get("pull_request") or {}).get("merged_at")}
              for p in res.get("items", [])]
    merged = [p for p in merged if p["merged_at"]]
    info.update(pr_stats(merged, res.get("total_count", len(merged)), full.split("/")[0]))
    res = gh.get("/search/issues", {"q": f"repo:{full} is:issue created:>={d}", "per_page": 100}) or {}
    info["unique_reporters"] = reporter_count(res.get("items", []))
    info["small_merged"] = None
    return info


def repo_score(r: dict) -> float:
    s = 0.0
    s += min(r["merged_human_prs"], 20) / 20 * 25                       # active
    s += min(r["external_authors"], 6) / 6 * 18                         # many outsiders got merged
    s += min(r["external_merged"], 10) / 10 * 7
    s += 5 if r["first_timer_merged"] else 0                            # welcomes newcomers
    md = r["median_merge_days"]
    s += 0 if md is None else 10 if md <= 3 else 7 if md <= 14 else 4 if md <= 45 else 0
    s += min(r["unique_reporters"], 15) / 15 * 20                       # people actually use it
    s += min(math.log10(r["forks"] + 1), 2) / 2 * 5                     # forks = usage too
    if r.get("small_merged") is not None:
        s += min(r["small_merged"], 4) / 4 * 10
    else:
        s += 4  # neutral when not measured
    return round(s, 1)


def issue_score(issue: dict) -> tuple[float, list[str]]:
    why: list[str] = []
    s = 30.0
    labels = [l["name"].lower() for l in issue.get("labels", [])]
    lab_txt = " | ".join(labels)
    for pat, pts in {**LABEL_POS, **LABEL_NEG}.items():
        if pts and re.search(pat, lab_txt):
            s += pts
            hit = re.search(pat, lab_txt).group(0)
            why.append(f"label:{hit}:{pts:+d}")

    title = issue.get("title") or ""
    body = issue.get("body") or ""
    text = f"{title}\n{body}".lower()
    def hits(pats):
        found = []
        for p in pats:
            m = re.search(p, text)
            if m:
                found.append((m.group(0).strip(), bool(re.search(p, title.lower()))))
        return found
    pos, neg = hits(TEXT_POS), hits(TEXT_NEG)
    # a match in the title counts more: titles say what the fix actually is
    pos_pts = min(sum(9 if in_title else 5 for _, in_title in pos), 30)
    neg_pts = min(sum(12 if in_title else 6 for _, in_title in neg), 40)
    s += pos_pts - neg_pts
    if pos:
        why.append(f"easy:{'/'.join(w for w, _ in pos[:4])}:+{pos_pts}")
    if neg:
        why.append(f"hard:{'/'.join(w for w, _ in neg[:4])}:-{neg_pts}")

    if PINPOINT.search(body):
        s += 12
        why.append("points-to-line:+12")
    n = len(body)
    if n == 0:
        s -= 5
    elif n < 600:
        s += 8
    elif n < 1500:
        s += 4
    elif n > 4000:
        s -= 10
    boxes = len(re.findall(r"^\s*[-*] \[[ x]\]", body, re.M))
    if boxes > 3:  # a task list = several steps, not a one-liner
        s -= 10
        why.append("checklist:-10")
    c = issue.get("comments", 0)
    s += 5 if c <= 2 else -8 if c > 6 else 0
    age = (now_utc() - parse_ts(issue["created_at"])).days
    if age > 540:
        s -= 6
        why.append("old:-6")
    if is_bot(issue.get("user")):
        s -= 8
        why.append("bot-filed:-8")
    if issue.get("_claimed"):
        s -= 25
        why.append("someone-claimed:-25")
    return round(max(s, 0), 1), why


def check_claims(gh: GitHub, issue: dict) -> bool:
    if issue.get("comments", 0) == 0:
        return False
    comments = gh.get(issue["comments_url"], {"per_page": 30}) or []
    return any(CLAIM_RE.search(c.get("body") or "") for c in comments)


# ---------------------------------------------------------------- output
def load_seen() -> set[str]:
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def save_seen(urls: set[str]) -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(urls), f, indent=1)


def short(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def print_table(rows: list[dict]) -> None:
    print()
    print(f"{'#':>3} {'SCORE':>5} {'EASY':>4} {'REPO':>4}  {'★':>5}  {'REPO NAME':<34} ISSUE")
    print("-" * 120)
    for i, r in enumerate(rows, 1):
        repo = r["repo"]
        print(f"{i:>3} {r['score']:>5.0f} {r['issue_score']:>4.0f} {r['repo_score']:>4.0f}  "
              f"{repo['stars']:>5}  {short(repo['full_name'], 34):<34} {short(r['title'], 60)}")
        print(f"{'':>26}{r['url']}")
    print()


def write_html(rows: list[dict], path: str, meta: dict) -> None:
    def esc(x):
        return html.escape(str(x if x is not None else ""))
    trs = []
    for i, r in enumerate(rows, 1):
        repo = r["repo"]
        labels = "".join(f'<span class="lbl">{esc(l)}</span>' for l in r["labels"])
        trs.append(f"""<tr>
<td class="n">{i}</td><td class="n strong">{r['score']:.0f}</td>
<td class="n">{r['issue_score']:.0f}</td><td class="n">{r['repo_score']:.0f}</td>
<td><a href="{esc(r['url'])}" target="_blank" rel="noopener">{esc(r['title'])}</a>
  <div class="sub">#{r['number']} · {r['comments']} comments · opened {esc(r['created'][:10])} {labels}</div>
  <div class="why">{esc(', '.join(r['why']))}</div></td>
<td><a href="{esc(repo['url'])}" target="_blank" rel="noopener">{esc(repo['full_name'])}</a>
  <div class="sub">{esc(short(repo['description'], 110))}</div></td>
<td class="n">{repo['stars']}</td><td class="n">{repo['forks']}</td>
<td class="n">{repo['merged_human_prs']}</td><td class="n" title="{esc(', '.join(repo['external_names']))}">{repo['external_authors']}</td>
<td class="n">{esc(repo['median_merge_days'])}</td><td class="n">{repo['unique_reporters']}</td>
<td>{esc(repo['language'])}</td></tr>""")
    doc = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Good first issues - {esc(meta['generated'][:10])}</title>
<style>
:root{{--bg:#fbfaf7;--fg:#1d1d1b;--mut:#6b6a66;--line:#e4e1d9;--acc:#2f6f4f;--chip:#eef3ef}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161615;--fg:#ecebe6;--mut:#9d9b94;--line:#2c2b29;--acc:#7cc39b;--chip:#1f2a23}}}}
body{{font:14px/1.45 ui-sans-serif,system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--fg);margin:0;padding:28px}}
h1{{font-size:22px;margin:0 0 4px}} .meta{{color:var(--mut);margin-bottom:18px}}
input{{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:transparent;color:inherit;width:320px;margin-bottom:12px}}
table{{border-collapse:collapse;width:100%}} th,td{{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left}}
th{{font-size:12px;color:var(--mut);font-weight:600;cursor:pointer;user-select:none;position:sticky;top:0;background:var(--bg)}}
td.n{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}} .strong{{font-weight:700;color:var(--acc)}}
a{{color:var(--fg);text-decoration:none;font-weight:600}} a:hover{{color:var(--acc);text-decoration:underline}}
.sub{{color:var(--mut);font-size:12px;margin-top:2px}} .why{{color:var(--mut);font-size:11px;margin-top:3px;font-family:ui-monospace,monospace}}
.lbl{{display:inline-block;background:var(--chip);color:var(--acc);border-radius:10px;padding:0 7px;margin-left:4px;font-size:11px}}
</style></head><body>
<h1>Good first issues</h1>
<div class="meta">Generated {esc(meta['generated'])} · languages: {esc(', '.join(meta['langs']))} ·
stars {meta['min_stars']}–{meta['max_stars']} · activity window {meta['months']} months · {len(rows)} issues</div>
<input id="q" placeholder="Filter by repo, title or label…">
<table id="t"><thead><tr>
<th>#</th><th>Score</th><th>Easy</th><th>Repo</th><th>Issue</th><th>Repository</th><th>★</th><th>Forks</th>
<th title="Merged PRs (humans) in window">Merged</th><th title="Distinct outside contributors with merged PRs (hover a number for names)">Outsiders</th>
<th title="Median days from PR open to merge">Days→merge</th><th title="Distinct non-maintainer issue authors in window">Reporters</th><th>Lang</th>
</tr></thead><tbody>
{''.join(trs)}
</tbody></table>
<script>
const q=document.getElementById('q'),tb=document.querySelector('#t tbody');
q.addEventListener('input',()=>{{const v=q.value.toLowerCase();for(const r of tb.rows)r.style.display=r.textContent.toLowerCase().includes(v)?'':'none';}});
document.querySelectorAll('#t th').forEach((th,i)=>th.addEventListener('click',()=>{{
 const rows=[...tb.rows],num=rows.every(r=>!isNaN(parseFloat(r.cells[i].textContent))||r.cells[i].textContent.trim()==='');
 const dir=th.dataset.d=th.dataset.d==='a'?'d':'a';
 rows.sort((a,b)=>{{let x=a.cells[i].textContent.trim(),y=b.cells[i].textContent.trim();
  if(num){{x=parseFloat(x)||0;y=parseFloat(y)||0;return dir==='a'?x-y:y-x}}return dir==='a'?x.localeCompare(y):y.localeCompare(x)}});
 rows.forEach(r=>tb.appendChild(r));}}));
</script></body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="Find easy good-first-issues in active, under-the-radar GitHub repos.")
    ap.add_argument("--lang", action="append", help="Language (repeatable). Default: Python and Luau")
    ap.add_argument("--labels", help="Comma-separated issue labels to search (OR). Default: common GFI labels")
    ap.add_argument("--months", type=float, default=6, help="Activity window in months (default 6)")
    ap.add_argument("--min-stars", type=int, default=10)
    ap.add_argument("--max-stars", type=int, default=1500, help="Upper star cap = 'not very popular' (default 1500)")
    ap.add_argument("--min-merged", type=int, default=2, help="Min human PRs merged in window (default 2)")
    ap.add_argument("--min-outside", type=int, default=1, help="Min distinct outside contributors with merged PRs (default 1)")
    ap.add_argument("--min-reporters", type=int, default=1, help="Min distinct outside issue authors in window (default 1)")
    ap.add_argument("--max-comments", type=int, default=6, help="Skip issues with more comments (default 6)")
    ap.add_argument("--pages", type=int, default=3, help="Search pages (100 issues each) per language (default 3)")
    ap.add_argument("--min-age-days", type=int, default=180,
                    help="Skip repos younger than this - established = actually used (default 180)")
    ap.add_argument("--max-repos", type=int, default=0,
                    help="Cap on repos to check in depth (default 80 with rest backend, 25 with search)")
    ap.add_argument("--backend", choices=["auto", "rest", "search"], default="auto",
                    help="rest = fast, needs a token; search = works without a token (default auto)")
    ap.add_argument("--top", type=int, default=25, help="How many results to show")
    ap.add_argument("--min-easy", type=float, default=45, help="Hide issues with an easiness score below this (default 45)")
    ap.add_argument("--per-repo", type=int, default=2, help="Max issues shown per repo (default 2)")
    ap.add_argument("--deep", action="store_true",
                    help="Also measure merged PR sizes and check comments for 'I'll take this' claims (more API calls)")
    ap.add_argument("--no-quickfix", action="store_true",
                    help="Skip the extra search for unlabeled typo/broken-link/deprecation issues")
    ap.add_argument("--hide-seen", action="store_true", help="Skip issues shown in earlier runs")
    ap.add_argument("--html", help="Write an HTML report to this path")
    ap.add_argument("--json", help="Write full results as JSON to this path")
    ap.add_argument("--token", help="GitHub token (else GITHUB_TOKEN / GH_TOKEN / `gh auth token`)")
    ap.add_argument("--no-cache", action="store_true", help="Ignore the 6-hour response cache")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    langs = a.lang or DEFAULT_LANGS
    labels = [l.strip() for l in a.labels.split(",")] if a.labels else DEFAULT_LABELS
    since_dt = now_utc() - dt.timedelta(days=a.months * 30.4)
    gh = GitHub(find_token(a.token), use_cache=not a.no_cache, verbose=a.verbose)
    if gh.token:  # validate once so a stale token doesn't pick the wrong backend
        try:
            gh.get("/rate_limit")
        except urllib.error.HTTPError:
            pass
    backend = a.backend if a.backend != "auto" else ("rest" if gh.token else "search")
    print(f"gfi-finder · {', '.join(langs)} · stars {a.min_stars}-{a.max_stars} · "
          f"last {a.months:g} months · {'token' if gh.token else 'no token'} · {backend} backend",
          file=sys.stderr)

    try:
        # 1. candidate issues
        issues: list[dict] = []
        seen_urls: set[str] = set()
        for lang in langs:
            got = search_issues(gh, lang, since_dt.date(), a.pages, a.max_comments, labels=labels)
            if not a.no_quickfix:
                got += search_issues(gh, lang, since_dt.date(), max(1, a.pages - 1), a.max_comments,
                                     title_words=QUICKFIX_WORDS)
            got = [g for g in got if not (g["html_url"] in seen_urls or seen_urls.add(g["html_url"]))]
            print(f"  {lang}: {len(got)} candidate issues", file=sys.stderr)
            issues.extend(got)
        seen = load_seen()
        if a.hide_seen:
            issues = [i for i in issues if i["html_url"] not in seen]

        by_repo: dict[str, list[dict]] = {}
        for it in issues:
            full = it["repository_url"].split("/repos/", 1)[1]
            by_repo.setdefault(full, []).append(it)

        # 2a. cheap filters from batched metadata (~8 repos per call)
        metas = repo_meta_batch(gh, list(by_repo))
        dropped = {"archived/fork": 0, "stars": 0, "too new": 0, "no recent push": 0,
                   "inactive": 0, "no outside PRs": 0, "no reporters": 0}
        survivors = []
        for full in by_repo:
            m = metas.get(full.lower())
            if not m:
                continue
            info = base_info(m)
            age_days = (now_utc() - parse_ts(info["created_at"])).days
            if info["archived"] or info["fork"]:
                dropped["archived/fork"] += 1
            elif not (a.min_stars <= info["stars"] <= a.max_stars):
                dropped["stars"] += 1
            elif age_days < a.min_age_days:
                dropped["too new"] += 1
            elif parse_ts(info["pushed_at"]) < since_dt:
                dropped["no recent push"] += 1
            else:
                info["_full_key"] = full
                survivors.append(info)

        # 2b. expensive checks on survivors, most candidate issues first
        survivors.sort(key=lambda i: -len(by_repo[i["_full_key"]]))
        max_repos = a.max_repos or (80 if backend == "rest" else 25)
        survivors = survivors[:max_repos]
        print(f"  {len(metas)} repos found, checking activity on {len(survivors)}…", file=sys.stderr)
        enrich = enrich_rest if backend == "rest" else enrich_search
        workers = 3 if backend == "rest" else 1  # GitHub asks clients to keep concurrency low
        with ThreadPoolExecutor(max_workers=workers) as ex:
            enriched = list(ex.map(lambda i: enrich(gh, i, since_dt, a.deep), survivors))

        kept = {}
        for r in enriched:
            if r["merged_human_prs"] < a.min_merged:
                dropped["inactive"] += 1
            elif r["external_authors"] < a.min_outside:
                dropped["no outside PRs"] += 1
            elif r["unique_reporters"] < a.min_reporters:
                dropped["no reporters"] += 1
            else:
                r["score"] = repo_score(r)
                kept[r["_full_key"]] = r
        print(f"  kept {len(kept)} repos (dropped: " +
              ", ".join(f"{k} {v}" for k, v in dropped.items() if v) + ")", file=sys.stderr)

        # 3. score issues
        rows = []
        for full, r in kept.items():
            for it in by_repo[full]:
                s, why = issue_score(it)
                rows.append({"issue": it, "repo": r, "issue_score": s, "why": why})
        rows.sort(key=lambda x: -(x["issue_score"] * W_ISSUE + x["repo"]["score"] * (1 - W_ISSUE)))

        if a.deep:  # check top candidates for people who already claimed them
            pool = rows[: a.top * 2]
            with ThreadPoolExecutor(max_workers=3) as ex:
                claims = list(ex.map(lambda x: check_claims(gh, x["issue"]), pool))
            for x, c in zip(pool, claims):
                if c:
                    x["issue"]["_claimed"] = True
                    x["issue_score"], x["why"] = issue_score(x["issue"])
            rows.sort(key=lambda x: -(x["issue_score"] * W_ISSUE + x["repo"]["score"] * (1 - W_ISSUE)))
    except (RateLimited, RuntimeError) as e:
        print(f"\n! {e}", file=sys.stderr)
        return 2

    # 4. pick top, max N per repo
    out, per = [], {}
    for x in rows:
        if x["issue_score"] < a.min_easy:
            continue
        full = x["repo"]["full_name"]
        if per.get(full, 0) >= a.per_repo:
            continue
        per[full] = per.get(full, 0) + 1
        it = x["issue"]
        out.append({
            "score": round(x["issue_score"] * W_ISSUE + x["repo"]["score"] * (1 - W_ISSUE), 1),
            "issue_score": x["issue_score"], "repo_score": x["repo"]["score"], "why": x["why"],
            "title": it["title"], "url": it["html_url"], "number": it["number"],
            "labels": [l["name"] for l in it.get("labels", [])], "comments": it.get("comments", 0),
            "created": it["created_at"], "updated": it["updated_at"],
            "claimed": bool(it.get("_claimed")), "repo": x["repo"],
        })
        if len(out) >= a.top:
            break

    print_table(out)
    meta = {"generated": now_utc().strftime("%Y-%m-%d %H:%M UTC"), "langs": langs,
            "min_stars": a.min_stars, "max_stars": a.max_stars, "months": a.months}
    if a.html:
        write_html(out, a.html, meta)
        print(f"HTML report: {a.html}", file=sys.stderr)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"meta": meta, "results": out}, f, indent=2)
        print(f"JSON: {a.json}", file=sys.stderr)
    save_seen(seen | {r["url"] for r in out})
    print(f"({gh.calls} API calls)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
