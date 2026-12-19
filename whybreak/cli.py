"""Command-line entry point for WhyBreak."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from rich.console import Console
from rich.markup import escape

from whybreak import __version__
from whybreak.analyzer.graph import analyze_changes
from whybreak.config import ConfigError, WhyBreakConfig, load_config
from whybreak.git_collector import GitError, collect_changes, discover_repo
from whybreak.matcher import match_impacts
from whybreak.models import Suspect
from whybreak.ranker import rank_impacts
from whybreak.report import render_json_report, render_terminal_report

DEFAULT_COMMIT_LIMIT = 15
DEFAULT_SINCE_COMMIT_LIMIT = 100


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="whybreak",
        description="Rank recent Git changes most likely to have caused a break.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "-n",
        "--commits",
        type=int,
        default=None,
        help=f"Number of recent commits to analyze (default: {DEFAULT_COMMIT_LIMIT}).",
    )
    parser.add_argument(
        "--since",
        default=None,
        help=(
            "Analyze commits since a Git ref or range (e.g. main, HEAD~5; "
            f"capped at {DEFAULT_SINCE_COMMIT_LIMIT} commits unless -n is passed)."
        ),
    )
    parser.add_argument(
        "--include-root",
        action="store_true",
        help="Include changes from parentless root commits even when newer changes exist.",
    )
    parser.add_argument(
        "--test",
        dest="test_name",
        default=None,
        help="Failing test name or file::test nodeid to focus impact ranking.",
    )
    parser.add_argument(
        "--error",
        dest="error_text",
        default=None,
        help="Error text, @path to read from a file, or '-' to read from stdin.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        help="Number of top suspects to display (default: 5).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output the suspect report as JSON.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="Path to the Git repository (default: current directory).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to .whybreak.toml (default: <repo>/.whybreak.toml if present).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable reading and writing the AST fact cache.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored terminal output.",
    )

    subparsers = parser.add_subparsers(dest="command")
    hello_parser = subparsers.add_parser(
        "hello",
        help="Verify installation and print a greeting.",
    )
    hello_parser.add_argument(
        "--name",
        default="developer",
        help="Optional name to greet.",
    )
    return parser


def _make_console(*, no_color: bool = False) -> Console:
    """Create a Rich console that degrades cleanly when stdout is not a TTY."""
    is_tty = sys.stdout.isatty()
    disable_color = no_color or not is_tty
    return Console(
        no_color=disable_color,
        highlight=not disable_color,
        width=None if is_tty else 180,
    )


def cmd_hello(name: str, console: Console | None = None) -> int:
    """Execute the Phase 0 hello check command."""
    out = console or _make_console()
    out.print(f"[bold cyan]whybreak[/bold cyan] v{__version__}: hello, {escape(name)}!")
    return 0


def run_pipeline(
    *,
    repo_path: Path | None = None,
    config_path: Path | None = None,
    commits: int | None = None,
    since: str | None = None,
    test_name: str | None = None,
    error_text: str | None = None,
    top_n: int | None = None,
    use_cache: bool = True,
    include_root: bool = False,
    config: WhyBreakConfig | None = None,
) -> tuple[Path, int, int | None, int, list[Suspect]]:
    """Run the full collect -> analyze -> match -> rank pipeline."""
    repo = discover_repo(repo_path)
    cfg = config if config is not None else load_config(repo.root, config_path=config_path)

    commit_limit = commits
    if commit_limit is None:
        commit_limit = DEFAULT_SINCE_COMMIT_LIMIT if since is not None else cfg.commits
    effective_top_n = top_n if top_n is not None else cfg.top_n

    _, changes = collect_changes(
        repo_path=repo.root,
        commits=commit_limit,
        since=since,
        include_root=include_root,
        repo=repo,
    )
    graph, impacts = analyze_changes(
        repo,
        changes,
        use_cache=use_cache,
        ignore_globs=cfg.ignore_globs,
    )
    relevance_active = bool(test_name or error_text)
    matches = match_impacts(
        impacts,
        graph,
        test_name=test_name,
        error_text=error_text,
        repo_root=repo.root,
    )
    suspects = rank_impacts(
        impacts,
        matches,
        weights=cfg.weights,
        relevance_active=relevance_active,
        top_n=effective_top_n,
    )
    return repo.root, len(impacts), commit_limit, effective_top_n, suspects


def _read_stdin_utf8() -> str:
    """Read stdin as UTF-8 bytes (avoiding Windows cp1252 locale crashes)."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def _resolve_error_input(raw_error: str | None) -> str | None:
    """Resolve --error from literal text, '-' (piped stdin), or '@path'."""
    if raw_error is None:
        return None
    if raw_error == "-":
        if sys.stdin.isatty():
            raise ValueError(
                "--error '-' expects piped or redirected stdin (e.g. pytest 2>&1 | whybreak --error -)."
            )
        text = _read_stdin_utf8()
        if not text.strip():
            raise ValueError("--error '-' received empty input from stdin.")
        return text
    if raw_error.startswith("@"):
        err_path = Path(raw_error[1:])
        if not err_path.is_file():
            raise ValueError(f"--error file not found: {err_path}")
        text = err_path.read_text(encoding="utf-8", errors="replace")
        if not text.strip():
            raise ValueError(f"--error file is empty: {err_path}")
        return text
    return raw_error


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning a process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    console = _make_console(no_color=args.no_color)

    if args.command == "hello":
        return cmd_hello(args.name, console=console)

    if args.commits is not None and args.commits < 0:
        console.print("[red]Error:[/red] --commits must be >= 0.")
        return 2
    if args.top is not None and args.top <= 0:
        console.print("[red]Error:[/red] --top must be >= 1.")
        return 2

    try:
        error_text = _resolve_error_input(args.error_text)
    except (OSError, ValueError) as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        return 2

    try:
        repo_root, total_changes, commit_limit, top_n, suspects = run_pipeline(
            repo_path=args.repo,
            config_path=args.config,
            commits=args.commits,
            since=args.since,
            test_name=args.test_name,
            error_text=error_text,
            top_n=args.top,
            use_cache=not args.no_cache,
            include_root=args.include_root,
        )
    except ConfigError as exc:
        console.print(f"[red]Config error:[/red] {escape(str(exc))}")
        return 2
    except GitError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        return 1

    relevance_active = bool(args.test_name or error_text)
    if args.as_json:
        print(
            render_json_report(
                suspects,
                repo_root=repo_root,
                total_changes=total_changes,
                commits=commit_limit,
                since=args.since,
                test_name=args.test_name,
                error_text=error_text,
                top_n=top_n,
            )
        )
    else:
        render_terminal_report(
            suspects,
            repo_root=repo_root,
            total_changes=total_changes,
            console=console,
            test_name=args.test_name,
            error_text=error_text,
            relevance_active=relevance_active,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
