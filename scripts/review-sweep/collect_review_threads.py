#!/usr/bin/env python3
"""Collect the review threads of the pull requests merged in a release range.

For the post-release review sweep (opengeos/RustGIS discussion #4620). For every pull request
merged into main in the range, it downloads the inline review comments, the reviews and the
general comments through the GitHub REST API (`gh api`). It rebuilds the review threads and sorts
each one into a triage bucket. The sort uses the parser of CI's review-deferral check
(.github/scripts/review-deferrals.py in a RustGIS checkout), so categories, outcomes and deferrals
are read exactly as Preflight reads them.

Only the REST API is used, so it also runs where GraphQL is refused. Raw responses are cached in
OUT/raw/: a rerun, or a range widened later, fetches only the pull requests it doesn't have yet.

Example (from a RustGIS checkout with full history):

    python3 collect_review_threads.py --from v0.11.0 --to v0.12.0 --out sweep-0.12 \
        --git-dir /path/to/RustGIS

Outputs in OUT/:
    prs.jsonl         one merged pull request per line
    threads.jsonl     one inline review thread per line, with its bucket and every comment
    notes.jsonl       review bodies and general comments (Claude summaries, CodeRabbit reviews,
                      human comments), with a hint when they talk about something outside the PR
    candidates.csv    the threads to read, one row each, most important buckets first
    notes.csv         the notes with a scope hint
    summary.md        counts per bucket and reviewer, and how the review outcomes were adopted

Limits of the REST API, said in the output too:
    - A comment's editor isn't given; a comment changed more than a minute after it was posted
      counts as edited by someone else, as CI's check would err.
    - Whether a thread is resolved or outdated comes from a route only Claude Code cloud sessions
      have (pulls/N/ccr/review_threads); elsewhere those columns stay empty.
"""

import argparse
import concurrent.futures
import csv
import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

CACHE_VERSION = 1
UTC = dt.timezone.utc

# Buckets in reading order: the first ones are where bugs left behind are most likely.
BUCKETS = [
    ("defect-deferred", "bug or agents-md finding acknowledged and left (out of scope, follow-up, quality-pass marker) with no outcome"),
    ("deferral-uncategorized", "left for the quality pass in a thread with no category (CodeRabbit, a person, an older review)"),
    ("deferred-no-outcome", "a thread with no defect category that a maintainer or the author called out of scope / follow-up, with no outcome"),
    ("defect-no-reply", "bug or agents-md finding nobody answered"),
    ("defect-no-outcome", "bug or agents-md finding answered without a clear fix or rejection"),
    ("tracked-bad", "tracked outcome whose link isn't an issue of the repository"),
    ("fixed-no-evidence", "fixed outcome with no evidence"),
    ("rejected-no-reason", "rejected outcome with no reason"),
    ("uncategorized", "a thread with no category and no answer (CodeRabbit, a person, an older review): read it"),
    ("defect-said-rejected", "bug or agents-md finding answered 'no change' / 'not a bug' without the outcome line"),
    ("rejected", "rejected with a reason: check the reason, on a sample"),
    ("uncategorized-said-rejected", "a thread with no category answered 'no change' / 'not a bug'"),
    ("defect-said-fixed", "bug or agents-md finding answered 'fixed in ...' without the outcome line: check on main"),
    ("fixed", "fixed with evidence: a short check on main"),
    ("uncategorized-said-fixed", "a thread with no category answered 'fixed', or marked addressed by CodeRabbit"),
    ("defect-said-tracked", "bug or agents-md finding moved to an existing issue named in the answer, without the outcome line"),
    ("other-said-tracked", "a thread with no defect category moved to an existing issue named in the answer"),
    ("tracked", "tracked in an existing issue: skip"),
    ("quality-deferred", "quality or performance point left for the release quality pass"),
    ("quality", "quality or performance point"),
    ("security-private", "security finding: private reporting only, never a public issue"),
]
NOT_READ = {"tracked", "quality-deferred", "quality", "security-private"}
TO_READ = [b for b, _ in BUCKETS if b not in NOT_READ]

# Hints that a review body or comment points at something the pull request didn't fix.
SCOPE_HINT = re.compile(
    r"outside (?:of )?(?:the |this )?(?:diff|pr\b|pull request|change)|outside diff range|out of scope"
    r"|pre-?existing|not introduced (?:by|in) this|separate issue|follow[- ]up|twin path"
    r"|same (?:bug|problem|issue|pattern) (?:in|exists|also)|also (?:affects|happens)",
    re.I,
)


# Informal answers, read from the start of the latest reply by the author or a maintainer.
SAID_FIXED = re.compile(
    r"^\W*(?:real|confirmed|good catch|agreed|valid|right|true)?[;,.:!\s]*(?:and\s+)?(?:now\s+)?"
    r"(?:fixed|addressed|done|handled)\b"
    r"|\b(?:fixed|addressed|changed|done) in (?:[0-9a-f]{7,40}|the next push|this push|the latest push)\b",
    re.I,
)
SAID_REJECTED = re.compile(
    r"^\W*(?:no[,.:;]\s|there is no|false positive)"
    r"|\b(?:no change|not changing|kept as is|left as is|not a bug|not an issue|not applicable|won'?t fix|wontfix"
    r"|is intended|by design|is deliberate|on purpose|works as intended|not changed|left as (?:on|it is|is)"
    r"|leaves? it as it is|does(?:n't| not) hold|not a regression)\b",
    re.I,
)
# An answer that moves the point elsewhere; with an issue named, it is tracked informally.
MOVED = re.compile(r"\bmoved (?:out|to|into)\b|\btracked (?:in|by|as|at)\b|\bfiled (?:as|in)\b|\bopened #", re.I)
ISSUE_REF = re.compile(r"(?:github\.com/[\w.-]+/[\w.-]+/issues/|(?<![\w/&])#)([1-9][0-9]{2,6})\b")
ADDRESSED = re.compile(r"Addressed in commits?", re.I)  # CodeRabbit's mark on its own finding


class ApiError(RuntimeError):
    pass


def log(message):
    print(message, file=sys.stderr, flush=True)


def parse_time(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def api(path, missing_ok=False):
    """One `gh api` GET, retried with backoff on network errors and rate limits."""
    delay = 5
    for attempt in range(6):
        run = subprocess.run(
            ["gh", "api", "-H", "Accept: application/vnd.github+json", path],
            capture_output=True, text=True,
        )
        if run.returncode == 0:
            return json.loads(run.stdout) if run.stdout.strip() else None
        error = (run.stderr or run.stdout).strip()
        if missing_ok and ("HTTP 404" in error or "HTTP 410" in error):
            return None
        limited = "rate limit" in error.lower() or "HTTP 429" in error or "secondary" in error.lower()
        transient = limited or any(code in error for code in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504")) \
            or "timeout" in error.lower() or "connection" in error.lower()
        if not transient or attempt == 5:
            raise ApiError(f"gh api {path}: {error[:500]}")
        wait = 60 if limited else delay
        log(f"  {path}: {error[:120]}; retrying in {wait} s")
        time.sleep(wait)
        delay *= 2
    raise ApiError(f"gh api {path}: gave up")


def paginate(path):
    sep = "&" if "?" in path else "?"
    items, page = [], 1
    while True:
        batch = api(f"{path}{sep}per_page=100&page={page}") or []
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def load_deferrals(path):
    """Imports CI's review-deferrals.py, so threads are read as Preflight reads them."""
    spec = importlib.util.spec_from_file_location("review_deferrals", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"can't load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("category", "is_reviewer", "edited_by_someone_else", "approved", "outcome_text",
                 "OUTCOME", "DEFERRED", "DEFER", "MAINTAINERS", "MUST_FIX", "MAY_WAIT"):
        if not hasattr(module, name):
            raise SystemExit(f"{path} has no {name}: its parser changed; update this script")
    return module


def find_deferrals(arg, git_dir):
    candidates = [arg] if arg else []
    if git_dir:
        candidates.append(os.path.join(git_dir, ".github/scripts/review-deferrals.py"))
    candidates.append(".github/scripts/review-deferrals.py")
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise SystemExit("can't find .github/scripts/review-deferrals.py: pass --deferrals or --git-dir")


def resolve_point(repo, ref, now):
    """A tag, branch or commit becomes a time and a sha; an ISO date stays a time.

    For a commit a pull request merged (a release tag is usually one), the time is that pull
    request's merged_at, which the range compares with. The commit's own date can be minutes
    earlier when the merge queue rebuilds it, which would put a pull request on the wrong side.
    """
    if ref in (None, "now"):
        return now, None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ][\d:]+(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?", ref):
        moment = dt.datetime.fromisoformat(ref.replace("Z", "+00:00"))
        return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC), None
    commit = api(f"repos/{repo}/commits/{ref}")
    sha = commit["sha"]
    for pr in api(f"repos/{repo}/commits/{sha}/pulls", missing_ok=True) or []:
        if pr.get("merge_commit_sha") == sha and pr.get("merged_at"):
            return parse_time(pr["merged_at"]), sha
    return parse_time(commit["commit"]["committer"]["date"]), sha


def merged_prs(repo, base, since, until):
    """Merged pull requests into base with since < merged_at <= until: the pull request at the
    start of the range belongs to the release before it, the one at the end to this one."""
    found, page = [], 1
    while True:
        batch = api(f"repos/{repo}/pulls?state=closed&base={base}&sort=updated&direction=desc&per_page=100&page={page}") or []
        for pr in batch:
            merged = pr.get("merged_at")
            if merged and since < parse_time(merged) <= until:
                found.append({
                    "number": pr["number"],
                    "title": pr.get("title") or "",
                    "author": (pr.get("user") or {}).get("login"),
                    "author_type": (pr.get("user") or {}).get("type"),
                    "merged_at": merged,
                    "merge_commit_sha": pr.get("merge_commit_sha"),
                    "url": pr.get("html_url"),
                    "labels": [label.get("name") for label in pr.get("labels") or []],
                    "body": pr.get("body") or "",
                })
        # merged_at <= updated_at, so once a page ends before the range nothing later is in it.
        if len(batch) < 100 or parse_time(batch[-1]["updated_at"]) < since:
            break
        page += 1
    return sorted(found, key=lambda pr: pr["merged_at"])


def git_range(git_dir, start_sha, end_sha):
    """The commits reachable from end but not start, when the checkout has full history."""
    shallow = subprocess.run(["git", "-C", git_dir, "rev-parse", "--is-shallow-repository"],
                             capture_output=True, text=True)
    if shallow.stdout.strip() == "true":
        log(f"{git_dir} is a shallow clone: the range is cut by merge time only (git fetch --unshallow to fix)")
        return None
    run = subprocess.run(["git", "-C", git_dir, "rev-list", f"{start_sha}..{end_sha}"], capture_output=True, text=True)
    if run.returncode != 0:
        log(f"git rev-list failed ({run.stderr.strip()[:200]}): the range is cut by merge time only; git fetch the tags first")
        return None
    return set(run.stdout.split())


class ThreadsRoute:
    """pulls/N/ccr/review_threads (resolved, outdated) exists only in Claude Code cloud sessions."""

    def __init__(self, enabled):
        self.enabled = enabled

    def get(self, repo, number):
        if not self.enabled:
            return None
        try:
            return api(f"repos/{repo}/pulls/{number}/ccr/review_threads")
        except ApiError as error:
            log(f"thread resolution unavailable ({str(error)[:120]}); continuing without it")
            self.enabled = False
            return None


def fetch_pr(repo, pr, raw_dir, refresh, threads_route):
    path = os.path.join(raw_dir, f"{pr['number']}.json")
    if not refresh and os.path.exists(path):
        with open(path, encoding="utf-8") as cached:
            data = json.load(cached)
        if data.get("version") == CACHE_VERSION:
            return data
    number = pr["number"]
    data = {
        "version": CACHE_VERSION,
        "fetched_at": iso(dt.datetime.now(UTC)),
        "review_comments": paginate(f"repos/{repo}/pulls/{number}/comments"),
        "reviews": paginate(f"repos/{repo}/pulls/{number}/reviews"),
        "issue_comments": paginate(f"repos/{repo}/issues/{number}/comments"),
        "threads": threads_route.get(repo, number),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as out:
        json.dump(data, out)
    os.replace(tmp, path)
    return data


def shaped(comment):
    """A REST comment in the GraphQL shape review-deferrals.py reads."""
    user = comment.get("user") or {}
    login = user.get("login") or "ghost"
    bot = user.get("type") == "Bot"
    if bot and login.endswith("[bot]"):
        login = login[: -len("[bot]")]
    edited = None
    created, updated = comment.get("created_at"), comment.get("updated_at")
    if created and updated and (parse_time(updated) - parse_time(created)).total_seconds() > 60:
        edited = updated  # REST gives no editor: count it as edited by someone else, as CI errs
    return {
        "id": comment.get("id"),
        "url": comment.get("html_url"),
        "body": comment.get("body") or "",
        "authorAssociation": comment.get("author_association"),
        "lastEditedAt": edited,
        "author": {"login": login, "__typename": "Bot" if bot else "User"},
        "editor": None,
        "createdAt": created,
        "path": comment.get("path"),
        "line": comment.get("line") or comment.get("original_line"),
        "in_reply_to_id": comment.get("in_reply_to_id"),
    }


def build_threads(pr, raw):
    comments = sorted((shaped(c) for c in raw.get("review_comments") or []),
                      key=lambda c: (c["createdAt"] or "", c["id"] or 0))
    by_id = {c["id"]: c for c in comments}
    roots, replies = [], {}
    for comment in comments:
        parent = comment["in_reply_to_id"]
        if parent is None:
            roots.append(comment)
        elif parent in by_id:
            replies.setdefault(parent, []).append(comment)
        else:
            roots.append(dict(comment, orphan=True))  # its opening comment was deleted
    state = {}
    for thread in raw.get("threads") or []:
        ids = thread.get("comment_ids") or []
        if ids:
            state[ids[0]] = thread
    threads = []
    for root in roots:
        info = state.get(root["id"]) or {}
        threads.append({
            "path": root["path"],
            "line": root["line"],
            "pr_author": pr["author"],
            "comments": [root] + replies.get(root["id"], []),
            "resolved": info.get("resolved"),
            "outdated": info.get("outdated"),
            "orphan": bool(root.get("orphan")),
        })
    return threads


def reviewer_of(D, opening):
    login = (opening.get("author") or {}).get("login")
    if D.is_reviewer(opening):
        return "claude"
    if login == "coderabbitai":
        return "coderabbit"
    if (opening.get("author") or {}).get("__typename") == "User":
        return "human"
    return f"bot:{login}"


def classify(D, thread):
    opening, replies = thread["comments"][0], thread["comments"][1:]
    kind = D.category(opening)
    human = [r for r in replies
             if (r.get("author") or {}).get("__typename") == "User"
             and (r.get("authorAssociation") in D.MAINTAINERS
                  or (thread.get("pr_author") and (r.get("author") or {}).get("login") == thread["pr_author"]))]
    outcomes = [(r, m) for r in human for m in D.OUTCOME.finditer(D.outcome_text(r.get("body") or ""))]
    deferral = any(D.DEFER in (r.get("body") or "") for r in replies)
    deferred_words = any(D.DEFERRED.search(D.outcome_text(r.get("body") or "")) for r in human)
    outcome, detail = (None, None)
    if outcomes:
        outcome, detail = outcomes[-1][1].groups()
        detail = (detail or "").strip()
    # The latest answer wins: a finding first called a follow-up and then fixed counts as fixed.
    latest = D.outcome_text(human[-1].get("body") or "")[:300] if human else ""
    if SAID_FIXED.search(latest):
        informal = "said-fixed"
    elif SAID_REJECTED.search(latest):
        informal = "said-rejected"
    elif deferred_words or deferral or MOVED.search(latest):
        informal = "deferred"
    else:
        informal = None
    addressed = reviewer_of(D, opening) == "coderabbit" and bool(ADDRESSED.search(opening.get("body") or ""))
    if kind == "security":
        bucket = "security-private"
    elif outcome == "tracked":
        bucket = "tracked"
    elif outcome == "fixed":
        bucket = "fixed" if detail else "fixed-no-evidence"
    elif outcome == "rejected":
        bucket = "rejected" if detail else "rejected-no-reason"
    elif kind in D.MUST_FIX:
        if informal == "deferred":
            bucket = "defect-deferred"
        elif informal == "said-fixed":
            bucket = "defect-said-fixed"
        elif informal == "said-rejected":
            bucket = "defect-said-rejected"
        else:
            bucket = "defect-no-outcome" if human else "defect-no-reply"
    elif deferral and kind is None:
        bucket = "deferral-uncategorized"
    elif kind in D.MAY_WAIT and deferral:
        bucket = "quality-deferred"  # the quality pass is this point's outcome, as CI accepts
    elif informal == "deferred":
        bucket = "deferred-no-outcome"
    elif kind in D.MAY_WAIT:
        bucket = "quality-deferred" if deferral else "quality"
    elif informal == "said-fixed" or addressed:
        bucket = "uncategorized-said-fixed"
    elif informal == "said-rejected":
        bucket = "uncategorized-said-rejected"
    else:
        bucket = "uncategorized"
    return {
        "category": kind,
        "reviewer": reviewer_of(D, opening),
        "outcome": outcome,
        "outcome_detail": detail,
        "deferral": deferral,
        "deferral_approved": bool(D.approved(replies)),
        "deferred_words": deferred_words,
        "edited": bool(D.is_reviewer(opening) and D.edited_by_someone_else(opening)),
        "bucket": bucket,
        "human_replies": len(human),
        "informal_answer": informal,
        "said_refs": sorted({int(n) for n in ISSUE_REF.findall(latest)}),
        "coderabbit_addressed": addressed,
    }


def notes_of(pr, raw):
    """Review bodies and general comments worth reading next to the threads."""
    notes = []
    sources = [("review", r) for r in raw.get("reviews") or []] + [("comment", c) for c in raw.get("issue_comments") or []]
    for source, item in sources:
        body = item.get("body") or ""
        if not body.strip() or "<!-- docs-preview -->" in body:
            continue
        user = item.get("user") or {}
        login, bot = user.get("login") or "ghost", user.get("type") == "Bot"
        if login == "github-actions[bot]" and body.lstrip().startswith("## Code review"):
            kind = "claude-summary"
        elif login == "coderabbitai[bot]":
            kind = "coderabbit-review" if source == "review" else "coderabbit-summary"
        elif bot:
            continue  # other bot comments: previews, CI reports, autofix notices
        else:
            kind = "human-review" if source == "review" else "human-comment"
        hints = sorted({m.group(0).lower() for m in SCOPE_HINT.finditer(body)})
        notes.append({
            "pr": pr["number"],
            "kind": kind,
            "author": login,
            "association": item.get("author_association"),
            "url": item.get("html_url"),
            "created_at": item.get("submitted_at") or item.get("created_at"),
            "state": item.get("state"),
            "scope_hints": hints,
            "has_outcome_line": "Review outcome:" in body,
            "body": body,
        })
    return notes


def verify_tracked(repo, numbers, cache_path):
    cache = {}
    if os.path.exists(cache_path):
        with open(cache_path, encoding="utf-8") as cached:
            cache = {int(k): v for k, v in json.load(cached).items()}
    for number in sorted(set(numbers) - set(cache)):
        issue = api(f"repos/{repo}/issues/{number}", missing_ok=True)
        cache[number] = None if issue is None or issue.get("pull_request") else issue.get("state")
    with open(cache_path, "w", encoding="utf-8") as out:
        json.dump(cache, out)
    return cache


def excerpt(text, limit=240):
    lines = [line.strip() for line in (text or "").splitlines()
             if line.strip() and not line.strip().startswith(("<!--", "<", "```", "|"))]
    joined = " ".join(lines)
    return joined if len(joined) <= limit else joined[: limit - 1] + "…"


def pct(part, whole):
    return f"{100 * part / whole:.0f} %" if whole else "n/a"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default="opengeos/RustGIS")
    parser.add_argument("--base", default="main")
    parser.add_argument("--from", dest="start", required=True, help="tag, commit or ISO time the range starts after")
    parser.add_argument("--to", dest="end", default="now", help="tag, commit or ISO time the range ends at (default: now)")
    parser.add_argument("--out", required=True)
    parser.add_argument("--git-dir", help="RustGIS checkout with full history: cut the range by ancestry, not only by time")
    parser.add_argument("--deferrals", help="path to .github/scripts/review-deferrals.py (default: from --git-dir or the current folder)")
    parser.add_argument("--outcome-check-pr", type=int, default=4649,
                        help="the PR that added the review-outcome advisory; PRs merged before it are marked (default: 4649)")
    parser.add_argument("--pr", type=int, action="append", help="only these PRs (repeatable), still inside the range")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--refresh", action="store_true", help="fetch again the PRs already cached")
    parser.add_argument("--no-thread-state", action="store_true", help="don't ask for resolved/outdated")
    args = parser.parse_args()

    D = load_deferrals(find_deferrals(args.deferrals, args.git_dir))
    os.makedirs(os.path.join(args.out, "raw"), exist_ok=True)
    now = dt.datetime.now(UTC)
    since, start_sha = resolve_point(args.repo, args.start, now)
    until, end_sha = resolve_point(args.repo, args.end, now)
    log(f"range: {args.start} ({iso(since)}) .. {args.end} ({iso(until)})")

    dropped, added, by_ancestry = [], [], False
    inside = git_range(args.git_dir, start_sha, end_sha or f"origin/{args.base}") if args.git_dir and start_sha else None
    if inside is None:
        prs = merged_prs(args.repo, args.base, since, until)
    else:
        # Ancestry decides; the time window only bounds the listing, with a margin either side.
        by_ancestry = True
        margin = dt.timedelta(days=2)
        listed = merged_prs(args.repo, args.base, since - margin, until + margin)
        prs = [pr for pr in listed if pr["merge_commit_sha"] in inside]
        in_window = {pr["number"] for pr in listed if since < parse_time(pr["merged_at"]) <= until}
        dropped = sorted(in_window - {pr["number"] for pr in prs})
        added = sorted({pr["number"] for pr in prs} - in_window)
        if len(prs) != len(inside):
            log(f"{len(inside)} commits in the range but {len(prs)} merged pull requests match them "
                "(direct pushes, or merges outside the listing window)")
        if dropped or added:
            log(f"ancestry differs from merge time: left out {dropped}, taken in {added}")
    if args.pr:
        prs = [pr for pr in prs if pr["number"] in set(args.pr)]
    log(f"{len(prs)} merged pull requests" + (" (cut by ancestry)" if by_ancestry else " (cut by merge time)"))

    cutoff = None
    if args.outcome_check_pr:
        check_pr = api(f"repos/{args.repo}/pulls/{args.outcome_check_pr}", missing_ok=True)
        if check_pr and check_pr.get("merged_at"):
            cutoff = parse_time(check_pr["merged_at"])

    route = ThreadsRoute(not args.no_thread_state)
    raw_dir = os.path.join(args.out, "raw")
    raws, failed = {}, []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {pool.submit(fetch_pr, args.repo, pr, raw_dir, args.refresh, route): pr for pr in prs}
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            pr = futures[future]
            try:
                raws[pr["number"]] = future.result()
            except ApiError as error:
                failed.append(pr["number"])
                log(f"  #{pr['number']}: {error}")
            if done % 25 == 0 or done == len(futures):
                log(f"  fetched {done}/{len(futures)}")

    threads, notes = [], []
    for pr in prs:
        raw = raws.get(pr["number"])
        if raw is None:
            continue
        pr["before_outcome_check"] = bool(cutoff and parse_time(pr["merged_at"]) < cutoff)
        for thread in build_threads(pr, raw):
            sort = classify(D, thread)
            opening = thread["comments"][0]
            threads.append({
                "pr": pr["number"], "pr_title": pr["title"], "pr_author": pr["author"], "merged_at": pr["merged_at"],
                "before_outcome_check": pr["before_outcome_check"],
                "url": opening["url"], "path": thread["path"], "line": thread["line"],
                "resolved": thread["resolved"], "outdated": thread["outdated"], "orphan": thread["orphan"],
                **sort,
                "comments": [{k: c[k] for k in ("url", "createdAt", "authorAssociation", "lastEditedAt", "body")}
                             | {"author": c["author"]["login"], "bot": c["author"]["__typename"] == "Bot"}
                             for c in thread["comments"]],
            })
        notes.extend(notes_of(pr, raw))

    # A tracked outcome must name an existing issue of the repository, as CI checks.
    issue_url = re.compile(r"https://github\.com/" + re.escape(args.repo) + r"/issues/([1-9][0-9]{0,9})", re.I)
    wanted = {}
    for thread in threads:
        if thread["bucket"] == "tracked":
            match = issue_url.fullmatch(thread["outcome_detail"] or "")
            if match is None:
                thread["bucket"] = "tracked-bad"
            else:
                thread["tracked_issue"] = int(match[1])
                wanted.setdefault(int(match[1]), []).append(thread)
    # An answer that left the point for later and names an issue that exists is tracked informally.
    moved = [t for t in threads if t["bucket"] in ("defect-deferred", "deferred-no-outcome") and t["said_refs"]]
    refs = set(wanted) | {n for t in moved for n in t["said_refs"]}
    if refs:
        states = verify_tracked(args.repo, sorted(refs), os.path.join(args.out, "issues.json"))
        for number, holders in wanted.items():
            for thread in holders:
                thread["tracked_state"] = states.get(number)
                if states.get(number) is None:
                    thread["bucket"] = "tracked-bad"
        for thread in moved:
            live = [n for n in thread["said_refs"] if states.get(n) is not None]
            if live:
                thread["said_tracked_issues"] = live
                thread["bucket"] = "defect-said-tracked" if thread["bucket"] == "defect-deferred" else "other-said-tracked"

    def dump(name, rows):
        with open(os.path.join(args.out, name), "w", encoding="utf-8") as out:
            for row in rows:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")

    dump("prs.jsonl", prs)
    dump("threads.jsonl", threads)
    dump("notes.jsonl", notes)

    order = {b: i for i, (b, _) in enumerate(BUCKETS)}
    to_read = sorted((t for t in threads if t["bucket"] in TO_READ), key=lambda t: (order[t["bucket"]], t["pr"]))
    with open(os.path.join(args.out, "candidates.csv"), "w", newline="", encoding="utf-8") as out:
        writer = csv.writer(out)
        writer.writerow(["bucket", "pr", "pr_title", "merged_at", "reviewer", "category", "path", "line",
                         "resolved", "outdated", "edited", "outcome", "outcome_detail", "url", "finding", "last_human_reply"])
        for t in to_read:
            human = [c for c in t["comments"][1:] if not c["bot"]]
            writer.writerow([t["bucket"], t["pr"], t["pr_title"], t["merged_at"], t["reviewer"], t["category"] or "",
                             t["path"], t["line"], t["resolved"], t["outdated"], t["edited"], t["outcome"] or "",
                             t["outcome_detail"] or "", t["url"], excerpt(t["comments"][0]["body"]),
                             excerpt(human[-1]["body"]) if human else ""])
    with open(os.path.join(args.out, "notes.csv"), "w", newline="", encoding="utf-8") as out:
        writer = csv.writer(out)
        writer.writerow(["pr", "kind", "author", "url", "scope_hints", "excerpt"])
        for n in notes:
            if n["scope_hints"]:
                writer.writerow([n["pr"], n["kind"], n["author"], n["url"], "; ".join(n["scope_hints"]), excerpt(n["body"])])

    # Summary
    count = {}
    for t in threads:
        count.setdefault(t["bucket"], {}).setdefault(t["reviewer"], 0)
        count[t["bucket"]][t["reviewer"]] += 1
    reviewers = sorted({t["reviewer"] for t in threads})
    defects = [t for t in threads if t["category"] in D.MUST_FIX and t["category"] != "security"]

    def adoption(rows):
        done = sum(1 for t in rows if t["outcome"])
        return f"{done} of {len(rows)} ({pct(done, len(rows))})"

    lines = [
        f"# Review threads, {args.repo}, {args.start} .. {args.end}",
        "",
        f"Range: merged into `{args.base}` from {iso(since)} to {iso(until)}"
        + (f"; by ancestry, which left out {', '.join(f'#{n}' for n in dropped) or 'none'} and took in "
           f"{', '.join(f'#{n}' for n in added) or 'none'} against merge time" if by_ancestry else "") + ".",
        f"Collected {iso(now)}. {len(prs)} pull requests, {len(threads)} inline threads, {len(notes)} review bodies and comments."
        + (f" **Failed to fetch:** {', '.join(f'#{n}' for n in failed)}." if failed else ""),
        "",
        "## Threads by bucket",
        "",
        "| Bucket | Meaning | " + " | ".join(reviewers) + " | Total |",
        "|---|---|" + "---:|" * (len(reviewers) + 1),
    ]
    for bucket, meaning in BUCKETS:
        row = count.get(bucket, {})
        lines.append(f"| `{bucket}` | {meaning} | " + " | ".join(str(row.get(r, 0)) for r in reviewers)
                     + f" | {sum(row.values())} |")
    lines += [
        "",
        f"Threads to read (`candidates.csv`): **{len(to_read)}**. Notes with a scope hint (`notes.csv`): "
        f"**{sum(1 for n in notes if n['scope_hints'])}**.",
        "",
        "## Review outcomes",
        "",
        f"- bug and agents-md findings with an explicit outcome: {adoption(defects)}",
    ]
    if cutoff:
        before = [t for t in defects if t["before_outcome_check"]]
        after = [t for t in defects if not t["before_outcome_check"]]
        lines += [f"  - merged before #{args.outcome_check_pr} ({iso(cutoff)}): {adoption(before)}",
                  f"  - merged after it: {adoption(after)}"]
    unc_defer = [t for t in threads if t["bucket"] == "deferral-uncategorized"]
    lines += [
        f"- the same, counting informal answers ('Fixed in …', 'No change: …', out of scope): "
        f"{sum(1 for t in defects if t['outcome'] or t['informal_answer'])} of {len(defects)}",
        f"- quality-pass deferrals in threads with no category (not checked by CI): {len(unc_defer)}, in "
        f"{len({t['pr'] for t in unc_defer})} PRs",
        f"- outcomes recorded: " + ", ".join(f"{k} {sum(1 for t in threads if t['outcome'] == k)}"
                                              for k in ("fixed", "rejected", "tracked")),
        f"- findings edited after posting (approximate, see below): {sum(1 for t in threads if t['edited'])}",
        "",
        "## Most threads to read, by PR",
        "",
        "| PR | Title | To read | Of which no outcome on a defect |",
        "|---|---|---:|---:|",
    ]
    per_pr = {}
    for t in to_read:
        entry = per_pr.setdefault(t["pr"], [t["pr_title"], 0, 0])
        entry[1] += 1
        entry[2] += t["bucket"] == "defect-no-outcome"
    for number, (title, total, defect) in sorted(per_pr.items(), key=lambda kv: (-kv[1][2], -kv[1][1]))[:25]:
        lines.append(f"| #{number} | {title.replace('|', '/')} | {total} | {defect} |")
    lines += [
        "",
        "## Limits",
        "",
        "- REST gives no comment editor: a finding changed more than a minute after posting counts as edited by "
        "someone else, as CI's check errs.",
        "- `resolved` and `outdated` come from the Claude Code cloud route; elsewhere they are empty.",
        "- Security findings are counted but never listed in `candidates.csv`: they go to private reporting.",
        "- The range is cut by merge time" + (" and by ancestry." if by_ancestry else " only."),
    ]
    with open(os.path.join(args.out, "summary.md"), "w", encoding="utf-8") as out:
        out.write("\n".join(lines) + "\n")
    log(f"wrote {args.out}/summary.md, candidates.csv ({len(to_read)} threads), notes.csv, *.jsonl")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
