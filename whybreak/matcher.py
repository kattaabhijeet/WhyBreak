"""Match recent changes against failing tests (--test) and error output (--error)."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Sequence

from whybreak.analyzer.generic import detect_language
from whybreak.analyzer.graph import DependencyGraph, resolve_import
from whybreak.analyzer.python_ast import _PythonFactVisitor
from whybreak.models import ChangeImpact, ImportRef, LineRange, MatchResult, Symbol

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
)
_PY_TRACE_RE = re.compile(
    r"""File\s+(?:["']([^"']+)["']|([^\s,"']+)),\s+line\s+(\d+)(?:,\s+in\s+([A-Za-z_][\w.<>]*))?"""
)
# The start-boundary lookbehind and the length cap keep matching linear on long unbroken
# lines (minified output, base64 blobs); without them the lazy quantifier is quadratic.
_PYTEST_FRAME_RE = re.compile(
    r"""(?<![^\s"'<>|])([^\s"'<>|]{1,400}?\.(?:py|pyi)):(\d+):(?:\s+in\s+([A-Za-z_][\w.<>]*))?"""
)
_JS_TRACE_RE = re.compile(
    r"""at\s+(?:([A-Za-z_$][\w$.<>]*)\s+\()?([^()\s]+?\.[A-Za-z]{1,6}):(\d+)(?::\d+)?\)?"""
)
_JAVA_TRACE_RE = re.compile(
    r"""at\s+([A-Za-z_][\w$.]*)\.([A-Za-z_][\w$<>]*)\(([^():]+\.java):(\d+)\)"""
)
_GENERIC_FRAME_RE = re.compile(
    r"""(?<![A-Za-z0-9_./\\-])((?:[A-Za-z]:[\\/])?[A-Za-z0-9_./\\-]{1,400}\.(?:py|pyi|js|jsx|ts|tsx|java|go|rs|rb|cs|cpp|c)):(\d+)"""
)

_LIBRARY_PATH_MARKERS = frozenset(
    {
        "site-packages",
        "dist-packages",
        ".venv",
        "venv",
        "__pypackages__",
        "node_modules",
    }
)

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_./\\-]*")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")

_ERROR_STOPWORDS = frozenset(
    {
        "error",
        "exception",
        "traceback",
        "most",
        "recent",
        "call",
        "last",
        "file",
        "line",
        "in",
        "at",
        "on",
        "of",
        "to",
        "the",
        "and",
        "or",
        "is",
        "was",
        "not",
        "none",
        "null",
        "undefined",
        "true",
        "false",
        "with",
        "from",
        "for",
        "by",
        "expected",
        "got",
        "failed",
        "failure",
        "assert",
        "assertion",
        "module",
        "object",
        "type",
        "value",
        "attribute",
        "name",
        "key",
        "index",
        "runtime",
        "internal",
        "src",
        "app",
        "lib",
        "pkg",
        "test",
        "tests",
        "main",
        "self",
        "cls",
        "def",
        "class",
        "return",
        "import",
        "pass",
        "raise",
        "except",
        "yield",
        "lambda",
        "pytest",
        "platform",
        "rootdir",
        "configfile",
        "plugins",
        "collected",
        "selected",
        "deselected",
        "passed",
        "session",
        "starts",
    }
)


@dataclass(frozen=True)
class StackFrame:
    """Normalized stack-trace frame extracted from error text."""

    raw_path: str
    line: int | None
    func_name: str | None = None


@dataclass(frozen=True)
class TestNeighborhood:
    """0/1/2-hop neighborhood around a failing test."""

    query: str
    found: bool
    test_files: frozenset[str]
    hop1_files: frozenset[str]
    hop1_symbols: frozenset[str]
    hop2_files: frozenset[str]
    hop2_symbols: frozenset[str]
    fallback_tokens: frozenset[str]
    file_specificity: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class ErrorQuery:
    """Parsed stack frames and keywords from --error text."""

    frames: tuple[StackFrame, ...]
    keywords: frozenset[str]


def _extract_python_symbol_refs(
    repo_root: Path | None,
    file_path: str,
    target_symbol: Symbol,
) -> tuple[set[str], set[str]] | None:
    """Extract (references, locally_defined_names) scoped to a Python function/method."""
    if repo_root is None:
        return None
    full_path = repo_root / file_path
    if not full_path.is_file():
        return None
    try:
        source = full_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=file_path)
    except (OSError, SyntaxError, ValueError):
        return None

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name == target_symbol.name
            and node.lineno <= target_symbol.end_line
            and (getattr(node, "end_lineno", node.lineno) >= target_symbol.start_line)
        ):
            visitor = _PythonFactVisitor(file_path)
            visitor.visit(node)
            local_defs = {sym.name for sym in visitor.symbols}
            return visitor.references, local_defs
    return None


def _is_test_file(path: str) -> bool:
    posix = PurePosixPath(path)
    return (
        "tests" in posix.parts
        or "test" in posix.parts
        or posix.name.startswith("test_")
        or posix.name.endswith("_test.py")
    )


def _import_used_by_symbols(
    imp: ImportRef,
    symbols: set[str],
) -> bool:
    """Return True if an import could be referenced by the scoped test symbols."""
    if not symbols:
        return True
    if "*" in imp.names:
        return True
    if any(name in symbols for name in imp.names):
        return True
    if imp.module:
        leaf = imp.module.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
        if leaf in symbols:
            return True
    return False


def _parse_test_query(test_name: str) -> tuple[str | None, str]:
    cleaned = test_name.strip()
    if "::" in cleaned:
        parts = [p for p in cleaned.split("::") if p]
        file_hint = parts[0].replace("\\", "/") if "/" in parts[0] or parts[0].endswith(".py") else None
        return file_hint, parts[-1]
    return None, cleaned


def _find_matching_tests(
    graph: DependencyGraph,
    test_name: str,
) -> tuple[list[tuple[str, Symbol]], set[str]]:
    file_hint, sym_target = _parse_test_query(test_name)
    norm_target = sym_target.replace("\\", "/")

    # Direct file path match (e.g. --test tests/test_orders.py)
    if norm_target in graph.files:
        return [], {norm_target}
    suffix_files = {
        path
        for path in graph.files
        if file_hint is None and (path.endswith(f"/{norm_target}") or PurePosixPath(path).name == norm_target)
    }
    if suffix_files and "." in norm_target:
        return [], suffix_files

    matches: list[tuple[str, Symbol]] = []
    for path, facts in graph.files.items():
        if file_hint and not (path == file_hint or path.endswith(f"/{file_hint}")):
            continue
        for sym in facts.symbols:
            if sym.name == sym_target or sym.qualname == sym_target:
                matches.append((path, sym))

    if not matches and file_hint is None:
        lowered = sym_target.lower()
        for path, facts in graph.files.items():
            for sym in facts.symbols:
                if lowered in sym.qualname.lower():
                    matches.append((path, sym))

    # Prefer test files over non-test files if ambiguous
    test_path_matches = [
        item for item in matches if "test" in PurePosixPath(item[0]).name.lower()
    ]
    chosen = test_path_matches or matches
    return chosen, {path for path, _ in chosen}


def _expand_init_reexports(
    seed_files: set[str],
    graph: DependencyGraph,
    repo_files_set: set[str],
    *,
    has_src_root: bool,
    java_files: list[str],
) -> set[str]:
    """Expand `__init__.py` package re-exports at zero hop cost."""
    expanded = set(seed_files)
    queue = [f for f in seed_files if PurePosixPath(f).name == "__init__.py"]
    visited_inits = set(queue)

    while queue:
        init_file = queue.pop(0)
        facts = graph.files.get(init_file)
        if facts is None:
            continue
        for imp in facts.imports:
            targets = resolve_import(
                init_file,
                imp,
                facts.language,
                repo_files_set,
                has_src_root=has_src_root,
                java_files=java_files,
            )
            for target in targets:
                expanded.add(target)
                if PurePosixPath(target).name == "__init__.py" and target not in visited_inits:
                    visited_inits.add(target)
                    queue.append(target)
    return expanded


def build_test_neighborhood(
    graph: DependencyGraph,
    test_name: str,
    *,
    repo_root: Path | None = None,
) -> TestNeighborhood:
    """Walk 1 and 2 forward hops from a test function or test file."""
    matched_syms, test_files = _find_matching_tests(graph, test_name)
    if not test_files:
        _, sym_target = _parse_test_query(test_name)
        tokens = {
            tok.lower()
            for tok in re.findall(r"[A-Za-z0-9]+", sym_target)
            if len(tok) >= 3 and tok.lower() not in {"test", "spec"}
        }
        return TestNeighborhood(
            query=test_name,
            found=False,
            test_files=frozenset(),
            hop1_files=frozenset(),
            hop1_symbols=frozenset(),
            hop2_files=frozenset(),
            hop2_symbols=frozenset(),
            fallback_tokens=frozenset(tokens),
        )

    repo_files_set = set(graph.files.keys())
    has_src_root = any(p.startswith("src/") for p in repo_files_set)
    java_files = [p for p in repo_files_set if p.endswith(".java")]

    hop1_symbols: set[str] = set()
    hop1_files: set[str] = set()
    local_defs: set[str] = set()
    file_specificity: dict[str, float] = {}

    def _record_specificity(path: str, weight: float) -> None:
        prev = file_specificity.get(path, 0.0)
        if weight > prev:
            file_specificity[path] = weight

    if matched_syms:
        for file_path, sym in matched_syms:
            scoped = (
                _extract_python_symbol_refs(repo_root, file_path, sym)
                if detect_language(file_path) == "python"
                else None
            )
            if scoped is not None:
                refs, inner_defs = scoped
                hop1_symbols.update(refs)
                local_defs.update(inner_defs)
            else:
                hop1_symbols.update(graph.files[file_path].references)
    else:
        for file_path in test_files:
            hop1_symbols.update(graph.files[file_path].references)

    for file_path in test_files:
        facts = graph.files[file_path]
        for imp in facts.imports:
            if matched_syms and not _import_used_by_symbols(imp, hop1_symbols):
                continue
            for target in resolve_import(
                file_path,
                imp,
                facts.language,
                repo_files_set,
                has_src_root=has_src_root,
                java_files=java_files,
            ):
                hop1_files.add(target)
                _record_specificity(target, 1.0)

    # Zero-cost pass-through for __init__.py re-exports
    expanded_h1 = _expand_init_reexports(
        hop1_files,
        graph,
        repo_files_set,
        has_src_root=has_src_root,
        java_files=java_files,
    )
    for target in expanded_h1 - hop1_files:
        _record_specificity(target, 1.0)
    hop1_files = expanded_h1

    for ref_name in hop1_symbols:
        if ref_name in local_defs:
            continue
        non_test_defs = [
            sym_def
            for sym_def in graph.defined_symbols.get(ref_name, ())
            if sym_def.file_path not in test_files and not _is_test_file(sym_def.file_path)
        ]
        if not non_test_defs:
            continue
        # Down-weight symbols duplicated across >3 files instead of dropping them.
        spec = 1.0 if len(non_test_defs) <= 3 else max(0.45, 3.0 / len(non_test_defs))
        for sym_def in non_test_defs:
            hop1_files.add(sym_def.file_path)
            _record_specificity(sym_def.file_path, spec)

    hop1_files -= test_files

    hop2_symbols: set[str] = set()
    hop2_files: set[str] = set()
    for f1 in hop1_files:
        facts = graph.files.get(f1)
        if facts is None:
            continue
        f1_spec = file_specificity.get(f1, 1.0)
        for imp in facts.imports:
            for target in resolve_import(
                f1,
                imp,
                facts.language,
                repo_files_set,
                has_src_root=has_src_root,
                java_files=java_files,
            ):
                hop2_files.add(target)
                _record_specificity(target, f1_spec)
        for ref_name in facts.references:
            non_test_defs = [
                sym_def
                for sym_def in graph.defined_symbols.get(ref_name, ())
                if not _is_test_file(sym_def.file_path)
            ]
            if not non_test_defs:
                continue
            spec = 1.0 if len(non_test_defs) <= 3 else max(0.45, 3.0 / len(non_test_defs))
            if len(non_test_defs) <= 3:
                hop2_symbols.add(ref_name)
            for sym_def in non_test_defs:
                hop2_files.add(sym_def.file_path)
                _record_specificity(sym_def.file_path, min(f1_spec, spec))

    expanded_h2 = _expand_init_reexports(
        hop2_files,
        graph,
        repo_files_set,
        has_src_root=has_src_root,
        java_files=java_files,
    )
    for target in expanded_h2 - hop2_files:
        _record_specificity(target, 1.0)
    hop2_files = expanded_h2

    hop1_symbols -= local_defs
    hop2_files -= test_files | hop1_files
    hop2_symbols -= hop1_symbols | local_defs

    return TestNeighborhood(
        query=test_name,
        found=True,
        test_files=frozenset(test_files),
        hop1_files=frozenset(hop1_files),
        hop1_symbols=frozenset(hop1_symbols),
        hop2_files=frozenset(hop2_files),
        hop2_symbols=frozenset(hop2_symbols),
        fallback_tokens=frozenset(),
        file_specificity=file_specificity,
    )


def match_test(impact: ChangeImpact, neighborhood: TestNeighborhood) -> MatchResult:
    """Score a ChangeImpact against a TestNeighborhood."""
    ch = impact.change
    changed_names = {cs.symbol.name for cs in impact.changed_symbols}

    if not neighborhood.found:
        if not neighborhood.fallback_tokens:
            return MatchResult()
        haystack = " ".join(
            [ch.file_path.lower(), *(n.lower() for n in changed_names)]
        )
        hits = [tok for tok in sorted(neighborhood.fallback_tokens) if tok in haystack]
        if not hits:
            return MatchResult()
        score = min(0.40, 0.20 * len(hits))
        return MatchResult(
            score=score,
            reasons=(f"name overlaps test query '{neighborhood.query}'",),
        )

    spec = neighborhood.file_specificity.get(ch.file_path, 1.0)

    if ch.file_path in neighborhood.hop1_files:
        direct_syms = sorted(changed_names & neighborhood.hop1_symbols)
        if direct_syms:
            return MatchResult(
                score=1.0 * spec,
                reasons=(
                    f"{', '.join(direct_syms)} referenced directly by {neighborhood.query}",
                ),
                matched_test_hops=1,
                matched_symbols=tuple(direct_syms),
            )
        return MatchResult(
            score=0.80 * spec,
            reasons=(f"1 hop from {neighborhood.query}",),
            matched_test_hops=1,
        )

    # Even if file import wasn't resolved, a matching changed symbol name in hop1 gets a boost
    direct_name_hits = sorted(changed_names & neighborhood.hop1_symbols)
    if direct_name_hits:
        return MatchResult(
            score=0.85,
            reasons=(
                f"symbol {', '.join(direct_name_hits)} referenced by {neighborhood.query}",
            ),
            matched_test_hops=1,
            matched_symbols=tuple(direct_name_hits),
        )

    if ch.file_path in neighborhood.test_files:
        return MatchResult(
            score=0.75,
            reasons=(f"modifies test file for {neighborhood.query}",),
            matched_test_hops=0,
        )

    if ch.file_path in neighborhood.hop2_files:
        hop2_syms = sorted(changed_names & neighborhood.hop2_symbols)
        if hop2_syms:
            return MatchResult(
                score=0.65 * spec,
                reasons=(
                    f"{', '.join(hop2_syms)} is 2 hops from {neighborhood.query}",
                ),
                matched_test_hops=2,
                matched_symbols=tuple(hop2_syms),
            )
        return MatchResult(
            score=0.45 * spec,
            reasons=(f"2 hops from {neighborhood.query}",),
            matched_test_hops=2,
        )

    return MatchResult()


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI/OSC color and cursor escape sequences."""
    return _ANSI_ESCAPE_RE.sub("", text)


def _normalize_frame_path(raw_path: str, repo_root: Path | None) -> str:
    norm = raw_path.replace("\\", "/").strip()
    if repo_root is not None:
        root_norm = repo_root.resolve().as_posix().rstrip("/") + "/"
        if norm.lower().startswith(root_norm.lower()):
            norm = norm[len(root_norm) :]
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_library_frame(norm_path: str) -> bool:
    parts = {part.lower() for part in PurePosixPath(norm_path).parts}
    return bool(parts & _LIBRARY_PATH_MARKERS)


def parse_error_query(
    error_text: str,
    *,
    repo_root: Path | None = None,
) -> ErrorQuery:
    """Extract stack-trace frames and keywords from --error text."""
    cleaned_error = strip_ansi(error_text)
    frames: list[StackFrame] = []
    seen_frames: set[tuple[str, int | None, str | None]] = set()

    def _add_frame(raw_path: str, line_str: str | None, func: str | None) -> None:
        norm = _normalize_frame_path(raw_path, repo_root)
        if _is_library_frame(norm):
            return
        line_no = int(line_str) if line_str and line_str.isdigit() else None
        key = (norm, line_no, func)
        if key not in seen_frames:
            seen_frames.add(key)
            frames.append(StackFrame(raw_path=norm, line=line_no, func_name=func))

    for m in _PY_TRACE_RE.finditer(cleaned_error):
        raw_p = m.group(1) or m.group(2)
        if raw_p:
            _add_frame(raw_p, m.group(3), m.group(4))
    for m in _PYTEST_FRAME_RE.finditer(cleaned_error):
        _add_frame(m.group(1), m.group(2), m.group(3))
    for m in _JAVA_TRACE_RE.finditer(cleaned_error):
        cls_path = m.group(1).replace(".", "/")
        file_name = m.group(3)
        raw = f"{cls_path.rsplit('/', 1)[0]}/{file_name}" if "/" in cls_path else file_name
        _add_frame(raw, m.group(4), m.group(2))
    for m in _JS_TRACE_RE.finditer(cleaned_error):
        fn = m.group(1).rsplit(".", 1)[-1] if m.group(1) else None
        _add_frame(m.group(2), m.group(3), fn)
    for m in _GENERIC_FRAME_RE.finditer(cleaned_error):
        _add_frame(m.group(1), m.group(2), None)

    # Filter out library frame lines when extracting keywords so site-packages paths don't add noise.
    filtered_lines = [
        line
        for line in cleaned_error.splitlines()
        if not any(marker in line.replace("\\", "/").lower() for marker in _LIBRARY_PATH_MARKERS)
    ]
    keyword_text = "\n".join(filtered_lines)

    keywords: set[str] = set()
    for token in _IDENT_RE.findall(keyword_text):
        # Split paths/dotted chains into segments
        segments = [seg for seg in re.split(r"[./\\-]+", token) if seg]
        for seg in segments:
            low = seg.lower()
            if len(low) >= 3 and low not in _ERROR_STOPWORDS:
                keywords.add(low)
            for part in _CAMEL_SPLIT_RE.findall(seg):
                plow = part.lower()
                if len(plow) >= 3 and plow not in _ERROR_STOPWORDS:
                    keywords.add(plow)

    return ErrorQuery(frames=tuple(frames), keywords=frozenset(keywords))


def _frame_matches_path(frame_path: str, repo_file_path: str) -> bool:
    fp = frame_path.replace("\\", "/").lower()
    rp = repo_file_path.replace("\\", "/").lower()
    if fp == rp:
        return True
    if fp.endswith(f"/{rp}") or rp.endswith(f"/{fp}"):
        return True
    return False


def _line_near_ranges(
    line_no: int,
    ranges: tuple[LineRange, ...],
    tolerance: int = 5,
) -> bool:
    for rng in ranges:
        start = max(1, rng.start - tolerance)
        end = rng.end + tolerance
        if start <= line_no <= end:
            return True
    return False


def match_error(impact: ChangeImpact, query: ErrorQuery) -> MatchResult:
    """Score a ChangeImpact against parsed stack-trace frames and keywords."""
    ch = impact.change
    reasons: list[str] = []
    matched_frames: list[str] = []
    matched_syms: set[str] = set()

    frame_score = 0.0
    changed_names = {cs.symbol.name for cs in impact.changed_symbols}
    changed_names_lower = {name.lower(): name for name in changed_names}

    for frame in query.frames:
        if not _frame_matches_path(frame.raw_path, ch.file_path):
            continue
        frame_label = (
            f"{ch.file_path}:{frame.line}" if frame.line is not None else ch.file_path
        )
        matched_frames.append(frame_label)

        in_changed_symbol = False
        if frame.line is not None:
            for cs in impact.changed_symbols:
                if cs.symbol.start_line <= frame.line <= cs.symbol.end_line:
                    in_changed_symbol = True
                    matched_syms.add(cs.symbol.name)

        if frame.line is not None and (
            _line_near_ranges(frame.line, ch.changed_ranges) or in_changed_symbol
        ):
            frame_score = max(frame_score, 1.0)
            reasons.append(f"stack trace line matches edit at {frame_label}")
        elif frame.func_name and frame.func_name.lower() in changed_names_lower:
            sym_name = changed_names_lower[frame.func_name.lower()]
            matched_syms.add(sym_name)
            frame_score = max(frame_score, 0.95)
            reasons.append(f"stack trace function {sym_name}() changed at {frame_label}")
        else:
            frame_score = max(frame_score, 0.75)
            reasons.append(f"file appears in stack trace ({frame_label})")

    kw_score = 0.0
    if query.keywords:
        # Exact symbol/qualname matches are much stronger than partial sub-token hits.
        exact_sym_hits = [
            cs.symbol.name
            for cs in impact.changed_symbols
            if cs.symbol.name.lower() in query.keywords
            or cs.symbol.qualname.lower() in query.keywords
        ]
        partial_sym_hits = [
            cs.symbol.name
            for cs in impact.changed_symbols
            if cs.symbol.name not in exact_sym_hits
            and (
                any(
                    part.lower() in query.keywords
                    for part in _CAMEL_SPLIT_RE.findall(cs.symbol.name)
                    if len(part) >= 3
                )
                or any(
                    part.lower() in query.keywords
                    for part in cs.symbol.name.split("_")
                    if len(part) >= 3
                )
            )
        ]
        if exact_sym_hits:
            matched_syms.update(exact_sym_hits)
            kw_score = max(kw_score, min(0.90, 0.80 + 0.05 * len(exact_sym_hits)))
            reasons.append(
                f"changed symbol matches error: {', '.join(dict.fromkeys(exact_sym_hits))}"
            )
        elif partial_sym_hits:
            matched_syms.update(partial_sym_hits)
            kw_score = max(kw_score, 0.45)
            reasons.append(
                f"changed symbol partially matches error: {', '.join(dict.fromkeys(partial_sym_hits))}"
            )

        # Check file path stem / name
        stem_tokens = {
            tok.lower()
            for tok in re.findall(r"[A-Za-z0-9]+", PurePosixPath(ch.file_path).stem)
            if len(tok) >= 3 and tok.lower() not in _ERROR_STOPWORDS
        }
        path_hits = sorted(stem_tokens & query.keywords)
        if path_hits:
            kw_score = max(kw_score, 0.55)
            reasons.append(f"file path matches error keywords ({', '.join(path_hits)})")

        # Check added/removed diff lines
        diff_text = "\n".join((*ch.added_lines, *ch.removed_lines)).lower()
        if diff_text:
            sym_name_tokens = {
                part.lower()
                for cs in impact.changed_symbols
                if cs.symbol.name in exact_sym_hits
                for seg in (cs.symbol.name, cs.symbol.qualname, *cs.symbol.qualname.split("."), *cs.symbol.name.split("_"))
                for part in (seg, *_CAMEL_SPLIT_RE.findall(seg))
            }
            diff_hits = sorted(kw for kw in query.keywords if kw in diff_text)
            extra_diff_hits = [kw for kw in diff_hits if kw not in sym_name_tokens]
            if diff_hits:
                ratio = len(diff_hits) / max(1, min(len(query.keywords), 4))
                diff_score = min(0.65, 0.25 + 0.40 * ratio)
                if kw_score >= 0.55 and extra_diff_hits:
                    kw_score = min(0.95, kw_score + 0.10)
                elif kw_score < diff_score:
                    kw_score = diff_score
                reasons.append(
                    f"diff lines mention {', '.join(diff_hits[:3])}"
                )

    combined = min(1.0, max(frame_score, kw_score))
    if frame_score > 0 and kw_score > 0 and frame_score < 1.0:
        combined = min(1.0, frame_score + 0.15 * kw_score)

    return MatchResult(
        score=combined,
        reasons=tuple(dict.fromkeys(reasons)),
        matched_symbols=tuple(sorted(matched_syms)),
        matched_stack_frames=tuple(dict.fromkeys(matched_frames)),
    )


def match_impacts(
    impacts: Sequence[ChangeImpact],
    graph: DependencyGraph,
    *,
    test_name: str | None = None,
    error_text: str | None = None,
    repo_root: Path | None = None,
) -> list[MatchResult]:
    """Evaluate --test and/or --error relevance for each ChangeImpact."""
    test_hood = (
        build_test_neighborhood(graph, test_name, repo_root=repo_root)
        if test_name
        else None
    )
    error_query = (
        parse_error_query(error_text, repo_root=repo_root)
        if error_text
        else None
    )

    results: list[MatchResult] = []
    for impact in impacts:
        if test_hood is None and error_query is None:
            results.append(MatchResult())
            continue

        t_res = match_test(impact, test_hood) if test_hood is not None else None
        e_res = match_error(impact, error_query) if error_query is not None else None

        if t_res is not None and e_res is not None:
            hi = max(t_res.score, e_res.score)
            lo = min(t_res.score, e_res.score)
            score = min(1.0, hi + 0.25 * lo) if hi > 0 else 0.0
            reasons = tuple(dict.fromkeys((*e_res.reasons, *t_res.reasons)))
            syms = tuple(sorted(set(t_res.matched_symbols) | set(e_res.matched_symbols)))
            results.append(
                MatchResult(
                    score=score,
                    reasons=reasons,
                    matched_test_hops=t_res.matched_test_hops,
                    matched_symbols=syms,
                    matched_stack_frames=e_res.matched_stack_frames,
                )
            )
        elif t_res is not None:
            results.append(t_res)
        elif e_res is not None:
            results.append(e_res)

    return results

