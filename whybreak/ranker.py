"""Transparent weighted-sum ranking for (commit, file) change suspects."""

from __future__ import annotations

import math
from collections import Counter
from typing import Sequence

from whybreak.config import SignalWeights
from whybreak.models import (
    Change,
    ChangeImpact,
    MatchResult,
    SignalBreakdown,
    Suspect,
)

_BLAST_SCALE = 15.0
_SIZE_SCALE = 200.0
_FRAGILITY_SCALE = 5.0
_RECENCY_DECAY = 0.16


def score_recency(change: Change, *, has_working_tree: bool) -> float:
    """Exponential decay by commit index; uncommitted working tree gets 1.0."""
    if change.is_working_tree:
        return 1.0
    offset = 1 if has_working_tree else 0
    dist = max(0, change.commit_index - offset)
    return 0.88 * math.exp(-_RECENCY_DECAY * dist)


def score_blast_radius(impact: ChangeImpact) -> float:
    """Log-scaled dependent file count normalized to [0, 1]."""
    dep_count = len(impact.all_dependents)
    if dep_count <= 0:
        return 0.0
    return min(1.0, math.log1p(dep_count) / math.log1p(_BLAST_SCALE))


def score_size(change: Change) -> float:
    """Log-scaled churn (added + removed) normalized to [0, 1]."""
    if change.is_binary:
        return 0.10
    churn = change.total_churn
    if churn <= 0:
        return 0.05 if change.status == "R" else 0.0
    return min(1.0, math.log1p(churn) / math.log1p(_SIZE_SCALE))


def score_fragility(touch_count: int) -> float:
    """Log-scaled repeat churn frequency in the analyzed commit window."""
    if touch_count <= 1:
        return 0.0
    return min(1.0, math.log1p(touch_count - 1) / math.log1p(_FRAGILITY_SCALE))


def _build_reasons(
    impact: ChangeImpact,
    match: MatchResult,
    *,
    touch_count: int,
    has_working_tree: bool,
) -> tuple[str, ...]:
    reasons: list[str] = []
    ch = impact.change

    # 1. Highest-priority relevance reasons (--error / --test)
    reasons.extend(match.reasons)

    # 2. Changed symbols or file-level change
    if impact.changed_symbols:
        sym_labels: list[str] = []
        for cs in impact.changed_symbols[:3]:
            if cs.note:
                sym_labels.append(f"{cs.symbol.qualname} ({cs.note})")
            elif cs.symbol.kind in ("function", "async_function", "method"):
                sym_labels.append(f"{cs.symbol.qualname}()")
            else:
                sym_labels.append(cs.symbol.qualname)
        extra = len(impact.changed_symbols) - 3
        suffix = f" (+{extra} more)" if extra > 0 else ""
        reasons.append(f"changed {', '.join(sym_labels)}{suffix}")
    elif ch.status == "D":
        reasons.append("deleted file")
    elif ch.status == "R" and ch.old_path:
        reasons.append(f"renamed from {ch.old_path}")
    elif ch.is_binary:
        reasons.append("binary file modified")

    # 3. Blast radius
    dep_count = len(impact.all_dependents)
    if dep_count == 1:
        reasons.append(f"used by 1 file ({impact.all_dependents[0]})")
    elif dep_count > 1:
        reasons.append(f"imported/referenced by {dep_count} files")

    # 4. Recency
    if ch.is_working_tree:
        reasons.append("uncommitted working tree")
    else:
        commits_ago = max(0, ch.commit_index - (1 if has_working_tree else 0))
        if commits_ago == 0:
            reasons.append("latest commit")
        elif commits_ago == 1:
            reasons.append("1 commit ago")
        else:
            reasons.append(f"{commits_ago} commits ago")

    # 5. Fragility
    if touch_count >= 2:
        reasons.append(f"touched {touch_count} times recently")

    return tuple(dict.fromkeys(reasons))


def rank_impacts(
    impacts: Sequence[ChangeImpact],
    matches: Sequence[MatchResult] | None = None,
    *,
    weights: SignalWeights | None = None,
    relevance_active: bool = False,
    top_n: int | None = None,
) -> list[Suspect]:
    """Score and rank ChangeImpact entries using a transparent weighted sum."""
    if not impacts:
        return []

    w = weights or SignalWeights()
    match_list = list(matches) if matches is not None else [MatchResult() for _ in impacts]
    if len(match_list) != len(impacts):
        raise ValueError("matches length must equal impacts length")

    has_working_tree = any(imp.change.is_working_tree for imp in impacts)
    touch_counts = Counter(imp.change.file_path for imp in impacts)

    active_weight_sum = w.recency + w.blast_radius + w.size + w.fragility
    if relevance_active:
        active_weight_sum += w.relevance
    if active_weight_sum <= 0:
        active_weight_sum = 1.0

    suspects: list[Suspect] = []
    for impact, match in zip(impacts, match_list):
        ch = impact.change
        touches = touch_counts[ch.file_path]
        signals = SignalBreakdown(
            recency=score_recency(ch, has_working_tree=has_working_tree),
            blast_radius=score_blast_radius(impact),
            size=score_size(ch),
            relevance=match.score if relevance_active else 0.0,
            fragility=score_fragility(touches),
        )

        raw_sum = (
            w.recency * signals.recency
            + w.blast_radius * signals.blast_radius
            + w.size * signals.size
            + w.fragility * signals.fragility
            + (w.relevance * signals.relevance if relevance_active else 0.0)
        )
        total_score = min(1.0, max(0.0, raw_sum / active_weight_sum))

        reasons = _build_reasons(
            impact,
            match,
            touch_count=touches,
            has_working_tree=has_working_tree,
        )
        suspects.append(
            Suspect(
                impact=impact,
                score=total_score,
                signals=signals,
                match=match,
                reasons=reasons,
                past_commits_touching_file=touches,
            )
        )

    suspects.sort(
        key=lambda s: (
            -round(s.score, 9),
            s.impact.change.commit_index,
            s.impact.change.file_path,
        )
    )
    if top_n is not None:
        return suspects[:top_n]
    return suspects

