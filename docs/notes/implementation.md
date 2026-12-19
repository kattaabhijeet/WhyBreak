Language: Python 3.10+. The stdlib ast module makes Python analysis easy, and subprocess is enough for Git.
Languages analyzed in MVP: Python first, with a generic regex fallback for JS/TS/Java so the tool degrades gracefully instead of failing.
Dependencies: minimal (typer or argparse for the CLI, rich for output). No Git libraries; shell out to git.
Packaging: pip install -e . with a whybreak entry point, later pipx-installable.
Architecture
whybreak/
├── cli.py          # arg parsing, orchestration
├── config.py       # flags + .whybreak.toml
├── git_collector.py# commits, diffs, working tree
├── models.py       # Change, Symbol, Suspect dataclasses
├── analyzer/
│   ├── python_ast.py   # imports, defs, references
│   ├── generic.py      # regex fallback
│   └── graph.py        # reverse-dependency graph
├── ranker.py       # scoring heuristics
├── matcher.py      # --test / --error matching
└── report.py       # terminal output
tests/              # fixture repos built on the fly

Pipeline: collect → analyze → graph → match → score → report. Each stage is a pure function over dataclasses, so each is testable on its own.

Phased plan (~14 days)

Phase 0: Setup (Day 1)

Repo, pyproject.toml, entry point, pytest, a "hello" command.
Test helper that creates throwaway Git repos with scripted commits. You'll rely on this all project long.

Phase 1: Git collection (Days 2–3)

git log -n N --numstat --format=... for hash, message, author, time, and per-file add/remove counts.
git diff HEAD (staged and unstaged) plus untracked files, modeled as a pseudo-commit called "Working tree".
Parse unified diffs to get changed line ranges per file. You need these to map changes to specific symbols.
Handle edge cases: not a repo, no commits, merge commits, renames, binary files.
Done when: whybreak prints a raw list of changes on a real repo.

Phase 2: Static analysis (Days 4–7)

Python AST extraction: imports, top-level and nested defs/classes/methods, and name references (ast.Name, ast.Attribute, ast.Call).
Resolve imports to repo files (relative imports, package.module, __init__.py).
Build a reverse graph: file → files that import it, and symbol → files that reference it. Match by name only, which is imprecise but good enough for the MVP.
Map diff line ranges to changed symbols, so you know which function changed, not just which file.
Regex fallback for other languages (import/require/def/class/function patterns).
Cache parsed results by file hash to hit the 5–10 second target.
Done when: for a changed function, you can list its dependents.

Phase 3: Ranking (Days 8–9)
Keep it a transparent weighted sum, with every component normalized to 0–1:

Signal	Idea
Recency	Exponential decay by commit index or age. Uncommitted changes get a boost.
Blast radius	Number of dependent files/symbols (log-scaled).
Size	Lines added + removed (log-scaled, so a 5000-line vendor change doesn't dominate).
Test/error relevance	Overlap with --test/--error matches (see below).
Fragility (optional)	Past churn: how often the file changed in the last N commits. Cheap and answers your "was this area already fragile?" question.
Store weights in config. Each suspect keeps its per-signal scores so the report can explain why it ranked high.
--test <name>: find the test function by name, collect the symbols it references, then walk the graph one or two hops. Changes touching those files or symbols get boosted.
--error <text>: extract keywords (class names, function names, file paths, and stack-trace frames if present), then match against added/removed diff lines and changed symbol names. Stack-trace file paths and line numbers are your strongest signal here; support them explicitly.

Phase 4: Report (Day 10)

Top 3–5 suspects, each with score, commit, author and time, files and symbols, a one-line reason ("changed process_order(), imported by 6 files, 2 commits ago"), and ready-to-copy commands (git show <hash> -- <file>, git diff).
--json flag. It costs almost nothing and makes the tool scriptable and easier to test.
Clean no-color fallback when output isn't a TTY.

Phase 5: Config, polish, dogfooding (Days 11–14)

-n/--commits, plus an optional .whybreak.toml (commits, weights, ignore globs such as *.lock, dist/).
Default ignores for lockfiles, generated files, and vendored dirs.
Evaluate for real: build a small benchmark of 10–15 "bug injection" cases (take an open-source repo, introduce a known break, see where the culprit ranks). This is how you verify your success criterion of "top 3 in most cases." Tune weights against it.
README with a demo GIF, packaging, and a timing check.