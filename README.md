# WhyBreak

A lightweight, local-first CLI tool that analyzes recent Git changes and ranks the `(commit, file)` changes most likely to have caused a break.

![WhyBreak terminal demo](docs/demo.gif)

## Installation

Requires Python 3.10+ and Git.

```bash
pip install -e .
```

Or install globally with `pipx`:

```bash
pipx install .
```

## Usage

Run `whybreak` inside any Git repository right after a test failure or runtime error:

```bash
# Overall recent impact ranking (last 15 commits + working tree)
whybreak

# Focus on a failing test (1–2 hop graph walk from the test function)
whybreak --test test_payment_flow
whybreak --test tests/test_orders.py::test_payment_flow

# Focus on an error message, stack trace, @file, or piped test output
whybreak --error "ZeroDivisionError in billing/orders.py:42"
whybreak --error @error.log
pytest tests/test_orders.py 2>&1 | whybreak --error -

# Control commit window, result count, or output format
whybreak -n 20 --top 3
whybreak --since main           # capped at 100 commits unless -n is passed
whybreak --include-root         # include parentless initial commit changes
whybreak --json
whybreak --no-cache --no-color
```

### Example Output

Real output from running `whybreak --test test_payment_flow --top 2` on the demo repo built by `docs/setup_demo_repo.py`:

```text
whybreak (demo-repo) — top 2 of 2 recent changes | test=test_payment_flow

#1 [0.52] billing/invoice.py  [M +1/-0]
   Commit:  ae5a9cc by Alice (just now) — Refactor invoice unit calculation
   Why:     build_line_items is 2 hops from test_payment_flow, changed build_line_items(), used by 1 file (billing/orders.py), 1 commit ago
   Symbols: build_line_items()
   Affects: 1 (billing/orders.py)
   Signals: recency=1 commit ago | blast=low (1 file) | size=small (1 line) | fragility=low (1 edit) | relevance=strong match
   Inspect: git show ae5a9cc -- billing/invoice.py

#2 [0.23] ui/views.py  [M +1/-1]
   Commit:  edac507 by Alice (just now) — Update storefront banner
   Why:     changed banner(), latest commit
   Symbols: banner()
   Affects: none
   Signals: recency=latest commit | blast=none (0 files) | size=small (2 lines) | fragility=low (1 edit) | relevance=none
   Inspect: git show edac507 -- ui/views.py
```

### Output Screenshots

Sample runs on `pallets/click` (full set in [`output_screenshots/`](output_screenshots/)):

**Default history ranking (`python -m whybreak.cli -n 20 --top 5`)**

![Default ranking output on click](output_screenshots/Screenshot%202026-12-19%20222045.png)

**Focusing on a specific test (`--test tests/test_options.py::test_show_envvar_empty`)**

![Test-focused output on click](output_screenshots/Screenshot%202026-12-19%20222357.png)

**Focusing on a test file (`--test tests/test_formatting.py`)**

![Test-file output on click](output_screenshots/Screenshot%202026-12-19%20222515.png)

## Configuration (`.whybreak.toml`)

Place an optional `.whybreak.toml` in the repository root (or pass `--config <path>`):

```toml
commits = 15
top_n = 5
use_default_ignores = true
ignore = ["docs/**", "*.snap"]

[weights]
recency = 0.35
blast_radius = 0.25
size = 0.10
fragility = 0.10
relevance = 0.65
```

By default, lockfiles (`*.lock`, `package-lock.json`, `poetry.lock`, etc.), minified/generated files (`*.min.js`, `*.map`), and vendored/build directories (`dist/`, `build/`, `node_modules/`, `.venv/`, `vendor/`) are ignored.

## How Ranking Works

Each `(commit, file)` change is scored as a normalized weighted sum across five `[0, 1]` signals:

- **Recency**: exponential decay by commit distance, with uncommitted working-tree edits boosted to `1.0`.
- **Blast radius**: log-scaled count of repository files importing the changed file or referencing its changed symbols.
- **Size**: log-scaled line churn (`added + removed`) so large generated diffs do not dominate.
- **Fragility**: log-scaled repeat-touch frequency within the analyzed commit window.
- **Relevance**: overlap with `--test` (1–2 hop dependency walk) and `--error` (stack-trace frames and keywords).

Static analysis facts are cached as JSON keyed by Git blob hash and analyzer version under `<git-dir>/whybreak/` (falling back to `$XDG_CACHE_HOME/whybreak` or `~/.cache/whybreak`).

## Measured Accuracy

**Method:** For each test case, only the `src/` change of a real bugfix commit was reverted on a detached worktree with a neutral commit message, then buried behind subsequent real commits from that repository. We ran a single-signal ablation on an 11-case dev set (`click`, `requests`, `jinja`, plus 1 injected `click` bug), and tested candidate weights against a held-out 10-case set (`flask`, `werkzeug`, `rich`) across burying depths `0`, `2`, and `5`.

- **Dev set (`click`, `requests`, `jinja`, 10 revert-a-fix cases, depth 2):** `8/10` Top-3 in both default and `--test` modes (`5/10` Top-1 in `--test`). Over the 11-case ablation, `blast_radius` and `recency` carried most of the signal (zeroing either dropped default MRR from `0.657` to `0.241` and `0.383`). Zeroing `fragility` lowered default MRR (`0.657 → 0.613`) while slightly improving `--test` MRR (`0.638 → 0.641`). A lower-`size`/lower-`fragility` candidate (`0.03`) scored better on the dev set, but performed worse across every metric on the held-out 10 cases, so we kept the original weights (`0.35, 0.25, 0.10, 0.10, 0.65`).
- **Held-out set (`flask`, `werkzeug`, `rich`, 10 revert-a-fix cases, shipped weights):**

| Burying depth | Default Top-1 / Top-3 / Top-5 (MRR) | `--test` Top-1 / Top-3 / Top-5 (MRR) |
|---|---|---|
| `0` (latest commit) | `10/10` / `10/10` / `10/10` (`1.000`) | `9/10` / `10/10` / `10/10` (`0.950`) |
| `2` (behind 2 real commits) | `5/10` / `10/10` / `10/10` (`0.717`) | `5/10` / `9/10` / `10/10` (`0.708`) |
| `5` (behind 5 real commits) | `1/10` / `3/10` / `5/10` (`0.275`) | `4/10` / `7/10` / `7/10` (`0.561`) |

- **Takeaway:** Default mode is for bugs from the last couple of commits (`10/10` Top-3 at depth 2, dropping to `3/10` at depth 5); `--test` or `--error` is what finds older ones (`7/10` Top-3 at depth 5).
- **Self-contained synthetic benchmark (`python -m benchmarks.bug_injection`):** `12/12` Top-1, `12/12` Top-3 (`MRR 1.000`) with root commits skipped by default (pass `--include-root` to include them).
- **Known limits:** Dynamic dispatch beyond 2 static hops without a stack trace or keyword match (for example, CLI runner tests failing deep inside a formatter) will not match `--test` or bare exception messages. When `--test` or `--error` finds no match, `whybreak` prints `Note: no --test/--error matches found; showing default ranking.`

## Future Extensions

- **Run failing test under coverage (highest-value post-MVP extension):** Running `--test` under `coverage.py` records the exact files and lines executed by that test, directly solving dynamic-dispatch misses (such as `CliRunner.invoke` -> `formatting.py`) without needing deeper static call graphs.

## Development & Benchmark

```bash
pytest -v
python -m benchmarks.bug_injection
```

`docs/demo.gif` is rendered as a 3-frame terminal image from real `whybreak` output on `docs/setup_demo_repo.py` (since `vhs` is not installed in the build environment). To record an animated terminal GIF with [VHS](https://github.com/charmbracelet/vhs):

```bash
vhs docs/demo.tape
```

