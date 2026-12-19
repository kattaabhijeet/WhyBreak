"""Static analysis dispatch and diff-to-symbol mapping."""

from __future__ import annotations

from whybreak.analyzer.cache import FactCache, git_blob_hash
from whybreak.analyzer.generic import analyze_generic, detect_language
from whybreak.analyzer.python_ast import analyze_python
from whybreak.models import FileFacts, LineRange, Symbol

ANALYZABLE_LANGUAGES = frozenset({"python", "js", "ts", "java", "generic"})


def analyze_source(file_path: str, source: str) -> FileFacts:
    """Analyze source text using Python AST or regex fallback."""
    language = detect_language(file_path)
    if language == "python":
        return analyze_python(file_path, source)
    return analyze_generic(file_path, source)


def analyze_blob(
    file_path: str,
    raw_bytes: bytes,
    *,
    blob_hash: str | None = None,
    cache: FactCache | None = None,
) -> FileFacts:
    """Analyze raw file bytes with optional content-addressed JSON fact caching."""
    language = detect_language(file_path)
    if language not in ANALYZABLE_LANGUAGES:
        return FileFacts(
            file_path=file_path,
            language=language,
            imports=(),
            symbols=(),
            references=(),
            parse_ok=False,
        )

    oid = blob_hash or git_blob_hash(raw_bytes)
    if cache is not None:
        cached = cache.get(oid, file_path=file_path, expected_language=language)
        if cached is not None:
            return cached

    if b"\x00" in raw_bytes[:8192]:
        facts = FileFacts(
            file_path=file_path,
            language=language,
            imports=(),
            symbols=(),
            references=(),
            parse_ok=False,
        )
    else:
        source = raw_bytes.decode("utf-8", errors="replace")
        facts = analyze_source(file_path, source)

    if cache is not None:
        cache.put(oid, facts)
    return facts


def _is_strictly_inside(inner: Symbol, outer: Symbol) -> bool:
    return (
        outer.start_line <= inner.start_line
        and inner.end_line <= outer.end_line
        and (inner.start_line, inner.end_line) != (outer.start_line, outer.end_line)
    )


def map_ranges_to_symbols(
    symbols: tuple[Symbol, ...],
    ranges: tuple[LineRange, ...],
) -> tuple[Symbol, ...]:
    """Map diff line ranges to the innermost overlapping definitions."""
    if not symbols or not ranges:
        return ()

    matched: list[Symbol] = []
    seen: set[tuple[str, int, int]] = set()
    for rng in ranges:
        overlapping = [s for s in symbols if rng.overlaps(s.start_line, s.end_line)]
        for candidate in overlapping:
            has_overlapping_child = any(
                other is not candidate and _is_strictly_inside(other, candidate)
                for other in overlapping
            )
            if has_overlapping_child:
                continue
            key = (candidate.qualname, candidate.start_line, candidate.end_line)
            if key not in seen:
                seen.add(key)
                matched.append(candidate)

    return tuple(matched)

