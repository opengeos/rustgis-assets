# Review sweep: collect the review threads of a release

`collect_review_threads.py` gathers the bot and human review threads of every pull request merged
into `main` in a release range, and sorts each thread into a triage bucket. It is the first step
of the post-release sweep described in
[opengeos/RustGIS discussion #4620](https://github.com/opengeos/RustGIS/discussions/4620).
The agents that read the candidates and check them on `main` come after it.

## Requirements

- Python 3.9 or newer, standard library only.
- `gh` signed in with read access to the repository. Only the REST API is used.
- A RustGIS checkout. The script imports `.github/scripts/review-deferrals.py` from it, so
  categories, outcomes and deferrals are read exactly as CI's Preflight check reads them. If that
  script's parser changes shape, this one stops and says so.

## Run

```bash
git -C /path/to/RustGIS fetch --unshallow --tags   # full history: the range is then cut by ancestry
python3 collect_review_threads.py --from v0.11.0 --to v0.12.0 --out sweep-0.12 --git-dir /path/to/RustGIS
```

Options:

| Option | What it does |
|---|---|
| `--to` | Where the range ends. The default is `now`. A tag, commit or ISO time all work. |
| `--pr N` (repeatable) | Restricts the run to the given PRs. |
| `--jobs` | Number of parallel downloads. The default is 4. |
| `--refresh` | Downloads PRs again even when they are cached. |

Raw API answers are cached in `OUT/raw/`, so a rerun only downloads what is new. Without full
history, the range is cut by merge time alone, and the script says so. About 320 PRs take two
minutes and about 1,500 API calls.

## Output (in `--out`)

| File | What it holds |
|---|---|
| `summary.md` | Threads per bucket and reviewer, adoption of `Review outcome:` (before and after #4649), and the PRs with the most threads to read. |
| `candidates.csv` | The threads to read, most important bucket first, with the opening finding and the last answer. |
| `threads.jsonl` | Every inline thread with all its comments, its bucket and flags. This is the input for the reading agents. |
| `notes.jsonl`, `notes.csv` | Claude review summaries, CodeRabbit review bodies (where "Outside diff range" comments live) and human comments. The CSV keeps only those with a hint of something left outside the PR. |
| `prs.jsonl` | The merged PRs. |

## Buckets

The table lists the buckets in reading order. "Defect" means a Claude finding whose category is
`bug` or `agents-md`. A formal outcome is a `Review outcome:` line, as documented in
`docs/maintaining.md#review-outcomes`. An informal answer is a reply that starts with
"Fixed in …", "No change: …" or similar, without that line. The latest answer wins.

| Bucket | Meaning |
|---|---|
| `defect-deferred` | A defect acknowledged and left: "out of scope", "follow-up", or the quality-pass marker. This is what the first sweep found most. |
| `deferral-uncategorized` | The quality-pass marker in a thread without a category, mostly CodeRabbit. CI doesn't check these. |
| `deferred-no-outcome` | A thread without a defect category that was called out of scope or a follow-up. |
| `defect-no-reply`, `defect-no-outcome` | A defect nobody answered, or answered without a clear fix or rejection. |
| `tracked-bad`, `fixed-no-evidence`, `rejected-no-reason` | A malformed formal outcome. |
| `uncategorized` | A CodeRabbit or human thread with no answer. |
| `*-said-rejected`, `rejected` | Rejected, informally or formally. Check the reason on a sample. |
| `*-said-fixed`, `fixed` | Fixed, informally or formally, or marked "Addressed" by CodeRabbit. Do a short check on main. |
| `tracked`, `quality-deferred`, `quality` | Not read. |
| `security-private` | Not read. These are counted only: they go to private vulnerability reporting, never to a public issue. |

## Limits

- REST gives no comment editor. A finding changed more than a minute after it was posted counts
  as edited by someone else, which errs the way CI's check does.
- `resolved` and `outdated` come from a route that exists only in Claude Code cloud sessions
  (`pulls/N/ccr/review_threads`). Elsewhere these columns are empty.
- Informal answers are recognised by patterns. A wrong sort moves a thread between buckets, never
  out of the output.
