"""Terminal and JSON reporting for ranked WhyBreak suspects."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from rich.console import Console
from rich.markup import escape

from whybreak import __version__
from whybreak.matcher import strip_ansi
from whybreak.models import Change, Suspect

_MAX_JSON_ERROR_CHARS = 2000


def _quote_arg(value: str) -> str:
    if any(ch in value for ch in (" ", "\t", '"', "'")):
        escaped = value.replace('"', '\\"')
        return f'"{escaped}"'
    return value


def build_inspect_commands(change: Change) -> tuple[str, ...]:
    """Generate ready-to-copy Git commands to inspect a (commit, file) change."""
    qpath = _quote_arg(change.file_path)
    if change.is_working_tree:
        if change.status == "U":
            return (f"git status -- {qpath}",)
        return (f"git diff HEAD -- {qpath}",)
    return (f"git show {change.short_hash} -- {qpath}",)


def format_relative_time(ts: datetime) -> str:
    """Format a commit timestamp relative to current UTC time."""
    now = datetime.now(timezone.utc)
    delta_secs = max(0, int((now - ts.astimezone(timezone.utc)).total_seconds()))
    if delta_secs < 60:
        return "just now"
    if delta_secs < 3600:
        return f"{delta_secs // 60}m ago"
    if delta_secs < 86400:
        return f"{delta_secs // 3600}h ago"
    return f"{delta_secs // 86400}d ago"


def _format_file_label(change: Change) -> str:
    if change.old_path and change.old_path != change.file_path:
        return f"{change.old_path} -> {change.file_path}"
    return change.file_path


def _format_symbols_line(suspect: Suspect) -> str:
    syms = suspect.impact.changed_symbols
    if not syms:
        return "(file-level)"
    labels: list[str] = []
    for cs in syms[:5]:
        label = cs.symbol.qualname
        if cs.symbol.kind in ("function", "async_function", "method"):
            label = f"{label}()"
        if cs.note:
            label = f"{label} [{cs.note}]"
        labels.append(label)
    if len(syms) > 5:
        labels.append(f"+{len(syms) - 5} more")
    return ", ".join(labels)


def _format_dependents_line(suspect: Suspect) -> str:
    deps = suspect.impact.all_dependents
    if not deps:
        return "none"
    preview = ", ".join(deps[:5])
    if len(deps) > 5:
        preview += f" (+{len(deps) - 5} more)"
    return f"{len(deps)} ({preview})"


def _recency_label(suspect: Suspect) -> str:
    ch = suspect.impact.change
    if ch.is_working_tree:
        return "uncommitted"
    for reason in suspect.reasons:
        if reason in ("latest commit", "1 commit ago") or reason.endswith(" commits ago"):
            return reason
    if ch.commit_index == 0:
        return "latest commit"
    if ch.commit_index == 1:
        return "1 commit ago"
    return f"{ch.commit_index} commits ago"


def _blast_label(suspect: Suspect) -> str:
    dep_count = len(suspect.impact.all_dependents)
    if dep_count == 0:
        return "none (0 files)"
    unit = "file" if dep_count == 1 else "files"
    if dep_count <= 2:
        level = "low"
    elif dep_count <= 7:
        level = "medium"
    else:
        level = "high"
    return f"{level} ({dep_count} {unit})"


def _size_label(suspect: Suspect) -> str:
    ch = suspect.impact.change
    if ch.is_binary:
        return "binary"
    churn = ch.total_churn
    if churn == 0:
        return "0 lines"
    unit = "line" if churn == 1 else "lines"
    if churn <= 15:
        level = "small"
    elif churn <= 60:
        level = "medium"
    else:
        level = "large"
    return f"{level} ({churn} {unit})"


def _fragility_label(suspect: Suspect) -> str:
    touches = suspect.past_commits_touching_file
    unit = "edit" if touches == 1 else "edits"
    if touches <= 1:
        level = "low"
    elif touches <= 3:
        level = "moderate"
    else:
        level = "high"
    return f"{level} ({touches} {unit})"


def _relevance_label(suspect: Suspect) -> str:
    score = suspect.match.score
    if score >= 0.90:
        return "direct match"
    if score >= 0.60:
        return "strong match"
    if score > 0.0:
        return "partial match"
    return "none"


def _format_signals_line(suspect: Suspect, *, relevance_active: bool) -> str:
    parts = [
        f"recency={_recency_label(suspect)}",
        f"blast={_blast_label(suspect)}",
        f"size={_size_label(suspect)}",
        f"fragility={_fragility_label(suspect)}",
    ]
    if relevance_active:
        parts.append(f"relevance={_relevance_label(suspect)}")
    return " | ".join(parts)


def _summarize_error_preview(error_text: str) -> str:
    cleaned = strip_ansi(error_text)
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith("E   "):
            return ln[4:].strip()[:60]
    for ln in lines:
        if not (ln.startswith("===") or ln.startswith("---") or ln.startswith("___")):
            return ln[:60]
    return (lines[0][:60] if lines else "")


def render_terminal_report(
    suspects: Sequence[Suspect],
    *,
    repo_root: Path,
    total_changes: int,
    console: Console,
    test_name: str | None = None,
    error_text: str | None = None,
    relevance_active: bool = False,
) -> None:
    """Render a clean, readable report of top suspects with copy-ready commands."""
    if not suspects:
        console.print(f"No recent changes found in {repo_root}.", markup=False)
        return

    filters: list[str] = []
    if test_name:
        filters.append(f"test={test_name}")
    if error_text:
        preview = _summarize_error_preview(error_text)
        filters.append(f"error={preview!r}")
    filter_suffix = f" | {', '.join(filters)}" if filters else ""

    console.print(
        f"[bold]whybreak[/bold] ({escape(str(repo_root))}) — top {len(suspects)} of {total_changes} "
        f"recent changes{escape(filter_suffix)}"
    )
    if relevance_active and not any(s.match.score > 0.0 for s in suspects):
        console.print(
            "[yellow]Note:[/yellow] no --test/--error matches found; showing default ranking."
        )
    console.print()

    for rank, suspect in enumerate(suspects, start=1):
        ch = suspect.impact.change
        file_label = _format_file_label(ch)
        churn = "bin" if ch.is_binary else f"+{ch.added}/-{ch.removed}"
        when = "now" if ch.is_working_tree else format_relative_time(ch.timestamp)
        commit_tag = "Working tree" if ch.is_working_tree else f"{ch.short_hash} by {ch.author}"
        merge_tag = " [merge]" if ch.is_merge else ""

        score_badge = escape(f"[{suspect.score:.2f}]")
        status_badge = escape(f"[{ch.status} {churn}]")
        console.print(
            f"[bold cyan]#{rank}[/bold cyan] [bold green]{score_badge}[/bold green] "
            f"[bold]{escape(file_label)}[/bold]  {status_badge}"
        )
        console.print(
            f"   Commit:  {commit_tag} ({when}){merge_tag} — {ch.commit_message}",
            markup=False,
        )
        console.print(f"   Why:     {', '.join(suspect.reasons)}", markup=False)
        console.print(f"   Symbols: {_format_symbols_line(suspect)}", markup=False)
        console.print(f"   Affects: {_format_dependents_line(suspect)}", markup=False)
        console.print(
            f"   Signals: {_format_signals_line(suspect, relevance_active=relevance_active)}",
            markup=False,
        )
        for cmd in build_inspect_commands(ch):
            console.print(f"   Inspect: [dim]{escape(cmd)}[/dim]")
        console.print()


def build_json_report(
    suspects: Sequence[Suspect],
    *,
    repo_root: Path,
    total_changes: int,
    commits: int | None,
    since: str | None,
    test_name: str | None,
    error_text: str | None,
    top_n: int,
) -> dict[str, Any]:
    """Build a JSON-serializable report dictionary."""
    items: list[dict[str, Any]] = []
    for rank, suspect in enumerate(suspects, start=1):
        impact = suspect.impact
        ch = impact.change
        sig = suspect.signals
        items.append(
            {
                "rank": rank,
                "score": round(suspect.score, 4),
                "commit": {
                    "hash": ch.commit_hash,
                    "short_hash": ch.short_hash,
                    "message": ch.commit_message,
                    "author": ch.author,
                    "timestamp": ch.timestamp.isoformat(),
                    "commit_index": ch.commit_index,
                    "is_working_tree": ch.is_working_tree,
                    "is_merge": ch.is_merge,
                },
                "file": {
                    "path": ch.file_path,
                    "old_path": ch.old_path,
                    "status": ch.status,
                    "added": ch.added,
                    "removed": ch.removed,
                    "is_binary": ch.is_binary,
                    "changed_ranges": [
                        {"start": r.start, "count": r.count} for r in ch.changed_ranges
                    ],
                },
                "symbols": [
                    {
                        "name": cs.symbol.name,
                        "qualname": cs.symbol.qualname,
                        "kind": cs.symbol.kind,
                        "start_line": cs.symbol.start_line,
                        "end_line": cs.symbol.end_line,
                        "exists_in_current": cs.exists_in_current,
                        "note": cs.note,
                    }
                    for cs in impact.changed_symbols
                ],
                "dependents": {
                    "file_dependents": list(impact.file_dependents),
                    "symbol_dependents": {
                        k: list(v) for k, v in impact.symbol_dependents.items()
                    },
                    "all_dependents": list(impact.all_dependents),
                    "used_file_fallback": impact.used_file_fallback,
                },
                "signals": {
                    "recency": round(sig.recency, 4),
                    "blast_radius": round(sig.blast_radius, 4),
                    "size": round(sig.size, 4),
                    "fragility": round(sig.fragility, 4),
                    "relevance": round(sig.relevance, 4),
                },
                "match": {
                    "score": round(suspect.match.score, 4),
                    "matched_test_hops": suspect.match.matched_test_hops,
                    "matched_symbols": list(suspect.match.matched_symbols),
                    "matched_stack_frames": list(suspect.match.matched_stack_frames),
                },
                "past_commits_touching_file": suspect.past_commits_touching_file,
                "reason": ", ".join(suspect.reasons),
                "reasons": list(suspect.reasons),
                "inspect_commands": list(build_inspect_commands(ch)),
            }
        )

    relevance_active = bool(test_name or error_text)
    relevance_matched = any(s.match.score > 0.0 for s in suspects) if relevance_active else None
    note = (
        "no --test/--error matches found; showing default ranking."
        if relevance_active and not relevance_matched
        else None
    )

    truncated_error = error_text
    if error_text is not None and len(error_text) > _MAX_JSON_ERROR_CHARS:
        truncated_error = error_text[:_MAX_JSON_ERROR_CHARS] + "... [truncated]"

    return {
        "version": __version__,
        "repo_root": str(repo_root),
        "query": {
            "commits": commits,
            "since": since,
            "test": test_name,
            "error": truncated_error,
            "top_n": top_n,
        },
        "relevance_matched": relevance_matched,
        "note": note,
        "total_changes_analyzed": total_changes,
        "suspects": items,
    }


def render_json_report(
    suspects: Sequence[Suspect],
    *,
    repo_root: Path,
    total_changes: int,
    commits: int | None,
    since: str | None,
    test_name: str | None,
    error_text: str | None,
    top_n: int,
) -> str:
    """Serialize the suspect report to formatted JSON."""
    payload = build_json_report(
        suspects,
        repo_root=repo_root,
        total_changes=total_changes,
        commits=commits,
        since=since,
        test_name=test_name,
        error_text=error_text,
        top_n=top_n,
    )
    return json.dumps(payload, indent=2)

