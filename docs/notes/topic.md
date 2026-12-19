# **1. Problem Statement** 

When something breaks (failing test, runtime error, unexpected behavior), developers spend significant time answering: 

- Which of my recent changes could have caused this? 

- What else does this change affect? 

- Was this area already fragile? 

Existing tools are either too heavy (enterprise static analysis, CodeScene, full SonarQube setups) or too basic (plain git blame, git log, or simple diff). 

There is no lightweight, local-first, terminal-native tool that a normal developer can run immediately after a failure and get a clear, ranked list of the most likely suspect changes with reasons. 

# **2. Solution Overview** 

**WhyBreak** is a simple CLI tool that analyzes recent Git changes and produces a ranked impact report. 

You run it when something breaks: 

whybreak 

whybreak --test "test_payment_flow" 

whybreak --error "NullPointerException in OrderService" 

It returns a short, readable report of the most likely changes that could have caused the issue, along with why they are suspects. 

The tool is: 

- Local-first (no cloud, no accounts) 

- Fast to run 

- Designed for daily personal use 

- Intentionally limited in scope so it can be built and maintained by one person 

# **3. Goals of the MVP** 

- Reduce time spent manually tracing “what did I change that could have broken this” 

- Give a clear, ranked list of suspect changes with simple reasoning 

- Be usable in real daily work (not just a demo) 

- Stay simple enough to finish properly in ~2 weeks 

# **Non-goals (explicitly out of scope for MVP):** 

- Fancy web UI or dashboard 

- Machine learning / AI ranking 

- Deep whole-program analysis 

- Monorepo / multi-repo intelligence 

- IDE plugins 

- Cross-language advanced call graphs 

- Automatic fixing or suggestions beyond ranking 

# **4. Core Features (What We Are Building)** 

# **4.1 Detect Recent Changes** 

- Collect recent Git commits (configurable, default last 10–20 commits or since a reference point) 

- Include uncommitted / staged / unstaged changes 

- Capture: 

   - Commit hash / message 

   - Author & time 

   - Changed files 

   - Diff summary (added/removed lines) 

# **4.2 Simple Static Impact Analysis** 

- For each changed file, extract: 

   - Imported modules / files 

   - Exported / defined functions, classes, methods 

   - Basic references (function/class names appearing in other files) 

- Build a lightweight impact graph: 

   - Which files import the changed file 

   - Which functions call or reference the changed symbols 

- Keep the analysis simple and fast (AST-based or regex + basic parsing). No full typeaware analysis required for MVP. 

# **4.3 Ranking of Suspects** 

- Score changes using simple, transparent heuristics, for example: 

   - How recently the change was made 

   - Number of files/functions that depend on the changed code 

   - Whether the change touches the same file or related modules as the failing test/error 

   - Size of the change (large changes rank higher) 

- Produce a ranked list of the top 3–5 most likely suspects. 

# **4.4 Clear Terminal Report** 

- Print a clean, readable report containing: 

   - Top ranked suspect changes 

   - Short reason why each is ranked high 

   - Key files and symbols involved 

   - Useful Git commands to inspect further (git show, git diff, etc.) 

- Support basic filtering: 

   - --test <name> → focus on changes related to that test 

   - --error <text> → simple keyword matching against changed content 

   - Default mode → overall recent impact ranking 

# **4.5 Basic Configuration** 

- Simple config file or flags for: 

   - How many recent commits to consider 

# **5. High-Level Workflow** 

1. User runs whybreak (optionally with --test or --error) 

2. Tool reads Git history + working tree 

3. Parses changed files and builds a simple dependency/impact view 

4. Scores and ranks the changes 

5. Prints a focused terminal report 

6. User uses the report to quickly inspect the highest-ranked suspects 

# **6. Success Criteria for MVP** 

The tool is considered successful if: 

- A developer can run it in under 5–10 seconds on a normal project 

- The report correctly surfaces the actual breaking change in the top 3 in most real cases 

- The output is clear enough that the developer does not need to read documentation to understand it 

- The developer actually uses it more than once after the first try 

# **7. Target User** 

- Individual software engineers and students 

- People who work primarily in the terminal + Git 

- Developers who frequently debug failing tests or production-like errors after making changes 

# **9. Future Possible Extensions (Not in current scope)** 

These are recorded only for later consideration: 

- Run the failing test under coverage (`coverage.py`) to capture the exact executed files and lines (highest-value extension; solves dynamic-dispatch misses directly)

- Better multi-language support 

- Integration with test runners (automatically detect last failed test) 

- Simple HTML report export 

- IDE status-bar integration 

- More advanced static analysis 

