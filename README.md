# gfi-finder 🔍

[![tests](https://github.com/eitan-campbell/gfi-finder/actions/workflows/test.yml/badge.svg)](https://github.com/eitan-campbell/gfi-finder/actions/workflows/test.yml)

Finds **small, easy "good first issues"** in GitHub repos that are **active** (merging PRs from
outsiders in the last 6 months) and **used but not famous**. No AI: just the GitHub API plus
transparent scoring rules. Single file, Python standard library only.

## Install

```bash
pipx install git+https://github.com/eitan-campbell/gfi-finder   # gives you a `gfi-finder` command
# or just download gfi_finder.py and run it with python (3.8+)
```

## Quick start

```bash
# optional but recommended: 5,000 API calls/hour instead of 60
gh auth login            # or: export GITHUB_TOKEN=ghp_xxx (a token with no scopes is enough)

python gfi_finder.py                                  # Python + Luau, sensible defaults
python gfi_finder.py --html report.html               # also write a sortable, filterable report
python gfi_finder.py --lang Luau --max-stars 800      # just Luau, smaller repos
python gfi_finder.py --deep --hide-seen               # extra checks, skip issues you've already seen
```

It takes about 30 s with a token. Without one it switches to the search-only backend, which needs
no token but runs slower (about 3 min).

## How it decides

**1. Candidate issues** (GitHub search): open, unassigned, no linked PR, updated in the window,
≤ 6 comments, in your languages, with any of these labels: `good first issue`, `easy`, `beginner`,
`typo`, `first-timers-only`… It also runs a second search for **unlabeled quick fixes**: titles that
mention *typo, misspelled, broken link, deprecated, docstring*.

**2. Repo filters** (cheap ones run first, to save API calls):
| Filter | Default | Why |
|---|---|---|
| Stars between | 10–1500 | used, but not famous |
| Created at least | 180 days ago | established, not a weekend project |
| Last push within | the window (6 months) | alive |
| Human PRs merged in window | ≥ 2 | maintainers are active |
| Distinct **outside** contributors merged | ≥ 1 | they actually merge strangers' PRs |
| Distinct outside issue reporters | ≥ 1 | real people use it |

"Outside" means the author isn't the owner and isn't a frequent committer (core team). Bots like
Dependabot are ignored everywhere.

**3. Repo score (0–100):** merge activity, number of outside contributors merged, first-timer PRs
merged, median days to merge, issue reporters, forks, and (with `--deep`) how many merged PRs were
≤ 20 lines changed.

**4. Easiness score (0–100):** starts at 30, then:
- `+` labels like typo/easy/good first issue/docs; title or body words like *typo, should be,
  instead of, deprecated, broken link, docstring, rename, warning*; a link to an exact file line;
  a short body; few comments
- `−` labels like hard/needs design/epic/enhancement; words like *refactor, implement, add support,
  redesign, translate, write an example*; task checklists; old issues; bot-filed issues;
  (with `--deep`) a comment where someone already claimed it ("can I work on this", "I'll take it")

Final score = 65% easiness + 35% repo health. Issues with easiness under 45 are hidden
(`--min-easy`). Each result shows *why* it scored that way, so you can tune the word lists at the
top of the file.

## All options

```
--lang X            language, repeatable (default Python, Luau)
--labels "a,b"      labels to search (any of them)
--months 6          activity window
--min-stars 10 / --max-stars 1500
--min-age-days 180  --min-merged 2  --min-outside 1  --min-reporters 1
--max-comments 6    --min-easy 45   --per-repo 2   --top 25
--pages 3           search pages of 100 issues per language
--max-repos N       repos checked in depth (default 80 with token, 25 without)
--backend auto|rest|search
--deep              PR sizes + "already claimed" check (more API calls)
--no-quickfix       skip the unlabeled typo/deprecated/broken-link search
--hide-seen         skip issues shown in previous runs
--html FILE / --json FILE
--no-cache          ignore the 6-hour response cache (~/.cache/gfi-finder)
```

See [`docs/example-report.html`](docs/example-report.html) for a sample report (download it and
open it in a browser).

## Use it responsibly 🤝

This tool only **reads** public data through GitHub's official API. It never comments, opens PRs
or stars anything. What you do with the results is on you, so please:

- **Use your own token.** Don't build a service around one shared token: GitHub's Terms of Service
  forbid sharing API tokens to get past rate limits.
- **Don't mass-produce pull requests.** The goal is to find a few issues you'll actually
  understand, fix and test. Bursts of low-effort or auto-generated PRs burden maintainers and can
  break GitHub's rules on spam and inauthentic activity.
- **Check the issue first.** Comment "I'd like to take this" before starting, since some
  maintainers assign issues before they accept PRs. Read `CONTRIBUTING.md`, and look at one or two
  recently merged outside PRs to copy their style.
- **If you used AI to help write the fix,** review it yourself and follow the repo's AI policy if
  it has one.

## Development

```bash
python -m unittest discover tests -v    # offline tests, no token needed
```

The scoring word lists (`TEXT_POS`, `TEXT_NEG`, `LABEL_POS`, `LABEL_NEG`) and weights sit at the
top of `gfi_finder.py`. PRs to tune them are welcome.

## License

MIT. See [LICENSE](LICENSE).
