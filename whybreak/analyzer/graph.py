"""Import resolution, reverse-dependency graph, and change impact analysis."""

from __future__ import annotations

import posixpath
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Sequence

from whybreak.analyzer import ANALYZABLE_LANGUAGES, analyze_blob, map_ranges_to_symbols
from whybreak.analyzer.cache import FactCache
from whybreak.analyzer.generic import detect_language
from whybreak.config import should_ignore_path
from whybreak.models import (
    Change,
    ChangedSymbol,
    ChangeImpact,
    FileFacts,
    ImportRef,
    RepoInfo,
    Symbol,
)

_JS_EXTS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_JS_INDEX_FILES = ("/index.ts", "/index.tsx", "/index.js", "/index.jsx")


@dataclass(frozen=True)
class DependencyGraph:
    """Reverse-dependency graph over the current working-tree repository."""

    files: dict[str, FileFacts]
    file_importers: dict[str, tuple[str, ...]]
    symbol_referencers: dict[str, tuple[str, ...]]
    defined_symbols: dict[str, tuple[Symbol, ...]]

    def dependents_for_file(self, file_path: str) -> tuple[str, ...]:
        """Return repo files that import ``file_path``."""
        return self.file_importers.get(file_path, ())

    def dependents_for_symbol(
        self,
        symbol_name: str,
        *,
        exclude_file: str | None = None,
    ) -> tuple[str, ...]:
        """Return repo files referencing ``symbol_name`` (excluding ``exclude_file``)."""
        refs = self.symbol_referencers.get(symbol_name, ())
        if exclude_file is None:
            return refs
        return tuple(p for p in refs if p != exclude_file)


def list_repo_files(
    repo: RepoInfo,
    *,
    ignore_globs: Sequence[str] = (),
) -> list[str]:
    """List existing tracked and non-ignored untracked analyzable files."""
    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.quotepath=false",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
        ],
        cwd=repo.root,
        capture_output=True,
        check=True,
    )
    seen: set[str] = set()
    files: list[str] = []
    for raw_path in proc.stdout.split(b"\x00"):
        if not raw_path:
            continue
        rel_path = raw_path.decode("utf-8", errors="replace")
        if rel_path in seen:
            continue
        if should_ignore_path(rel_path, ignore_globs):
            continue
        if detect_language(rel_path) not in ANALYZABLE_LANGUAGES:
            continue
        if not (repo.root / rel_path).is_file():
            continue
        seen.add(rel_path)
        files.append(rel_path)
    files.sort()
    return files


def _first_existing(candidates: Sequence[str], repo_files: set[str]) -> str | None:
    for cand in candidates:
        if cand in repo_files:
            return cand
    return None


def _resolve_python_import(
    source_file: str,
    imp: ImportRef,
    repo_files: set[str],
    *,
    has_src_root: bool,
) -> tuple[str, ...]:
    resolved: list[str] = []
    if imp.level > 0:
        parent_parts = PurePosixPath(source_file).parent.parts
        up = imp.level - 1
        if up > len(parent_parts):
            return ()
        base_parts = parent_parts[: len(parent_parts) - up]
        if imp.module:
            mod_parts = tuple(imp.module.split("."))
            target_prefix = "/".join((*base_parts, *mod_parts))
            hit = _first_existing(
                (f"{target_prefix}.py", f"{target_prefix}/__init__.py"),
                repo_files,
            )
            if hit:
                resolved.append(hit)
            for name in imp.names:
                if name == "*":
                    continue
                sub_prefix = f"{target_prefix}/{name}"
                sub_hit = _first_existing(
                    (f"{sub_prefix}.py", f"{sub_prefix}/__init__.py"),
                    repo_files,
                )
                if sub_hit:
                    resolved.append(sub_hit)
        else:
            for name in imp.names:
                if name == "*":
                    continue
                target_prefix = "/".join((*base_parts, name))
                hit = _first_existing(
                    (f"{target_prefix}.py", f"{target_prefix}/__init__.py"),
                    repo_files,
                )
                if hit:
                    resolved.append(hit)
    elif imp.module:
        mod_path = imp.module.replace(".", "/")
        prefixes = ("", "src/") if has_src_root else ("",)
        for prefix in prefixes:
            base = f"{prefix}{mod_path}"
            hit = _first_existing((f"{base}.py", f"{base}/__init__.py"), repo_files)
            if hit:
                resolved.append(hit)
            for name in imp.names:
                if name == "*":
                    continue
                sub_base = f"{base}/{name}"
                sub_hit = _first_existing(
                    (f"{sub_base}.py", f"{sub_base}/__init__.py"),
                    repo_files,
                )
                if sub_hit:
                    resolved.append(sub_hit)

    return tuple(dict.fromkeys(resolved))


def _resolve_js_import(
    source_file: str,
    imp: ImportRef,
    repo_files: set[str],
) -> tuple[str, ...]:
    if not imp.module or not (imp.module.startswith("./") or imp.module.startswith("../")):
        return ()
    parent = PurePosixPath(source_file).parent.as_posix()
    joined = imp.module if parent in ("", ".") else f"{parent}/{imp.module}"
    norm = posixpath.normpath(joined)
    if norm.startswith(".."):
        return ()
    candidates = [f"{norm}{ext}" for ext in _JS_EXTS] + [
        f"{norm}{idx}" for idx in _JS_INDEX_FILES
    ]
    hit = _first_existing(candidates, repo_files)
    return (hit,) if hit else ()


def _resolve_java_import(
    imp: ImportRef,
    java_files: Sequence[str],
) -> tuple[str, ...]:
    if not imp.module:
        return ()
    if imp.module.endswith(".*"):
        pkg_dir = imp.module[:-2].replace(".", "/") + "/"
        return tuple(
            path
            for path in java_files
            if path.startswith(pkg_dir) and "/" not in path[len(pkg_dir) :]
            or (f"/{pkg_dir}" in path and "/" not in path.split(f"/{pkg_dir}", 1)[1])
        )
    suffix = imp.module.replace(".", "/") + ".java"
    return tuple(
        path for path in java_files if path == suffix or path.endswith(f"/{suffix}")
    )


def resolve_import(
    source_file: str,
    imp: ImportRef,
    language: str,
    repo_files: set[str],
    *,
    has_src_root: bool = False,
    java_files: Sequence[str] = (),
) -> tuple[str, ...]:
    """Resolve an ImportRef to matching repository file paths."""
    if language == "python":
        return _resolve_python_import(
            source_file, imp, repo_files, has_src_root=has_src_root
        )
    if language in ("js", "ts"):
        return _resolve_js_import(source_file, imp, repo_files)
    if language == "java":
        return _resolve_java_import(imp, java_files)
    return ()


def build_dependency_graph(
    repo: RepoInfo,
    *,
    cache: FactCache | None = None,
    ignore_globs: Sequence[str] = (),
) -> DependencyGraph:
    """Parse current working-tree files and construct the reverse-dependency graph."""
    repo_file_list = list_repo_files(repo, ignore_globs=ignore_globs)
    repo_files_set = set(repo_file_list)
    has_src_root = any(path.startswith("src/") for path in repo_file_list)
    java_files = [path for path in repo_file_list if path.endswith(".java")]

    files: dict[str, FileFacts] = {}
    for rel_path in repo_file_list:
        try:
            raw = (repo.root / rel_path).read_bytes()
        except OSError:
            continue
        files[rel_path] = analyze_blob(rel_path, raw, cache=cache)

    importers_map: dict[str, set[str]] = defaultdict(set)
    referencers_map: dict[str, set[str]] = defaultdict(set)
    symbols_map: dict[str, list[Symbol]] = defaultdict(list)

    for rel_path, facts in files.items():
        for sym in facts.symbols:
            symbols_map[sym.name].append(sym)
        for ref_name in facts.references:
            referencers_map[ref_name].add(rel_path)
        for imp in facts.imports:
            targets = resolve_import(
                rel_path,
                imp,
                facts.language,
                repo_files_set,
                has_src_root=has_src_root,
                java_files=java_files,
            )
            for target in targets:
                if target != rel_path:
                    importers_map[target].add(rel_path)

    return DependencyGraph(
        files=files,
        file_importers={k: tuple(sorted(v)) for k, v in importers_map.items()},
        symbol_referencers={k: tuple(sorted(v)) for k, v in referencers_map.items()},
        defined_symbols={k: tuple(v) for k, v in symbols_map.items()},
    )


def read_historical_blobs(
    repo: RepoInfo,
    specs: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], tuple[str, bytes]]:
    """Batch-read `(commit_hash, file_path)` blobs via `git cat-file --batch`."""
    unique_specs = list(dict.fromkeys(specs))
    if not unique_specs:
        return {}

    stdin_bytes = "".join(f"{commit}:{path}\n" for commit, path in unique_specs).encode(
        "utf-8"
    )
    proc = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=repo.root,
        input=stdin_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return {}

    data = proc.stdout
    results: dict[tuple[str, str], tuple[str, bytes]] = {}
    pos = 0
    total = len(data)
    for spec in unique_specs:
        if pos >= total:
            break
        nl = data.find(b"\n", pos)
        if nl == -1:
            break
        header = data[pos:nl].decode("utf-8", errors="replace").rstrip("\r")
        pos = nl + 1
        parts = header.rsplit(" ", 2)
        if (
            len(parts) != 3
            or parts[1] not in ("blob", "tree", "commit", "tag")
            or not parts[2].isdigit()
        ):
            continue
        oid, obj_type, size = parts[0], parts[1], int(parts[2])
        content = data[pos : pos + size]
        pos += size
        if data[pos : pos + 1] == b"\n":
            pos += 1
        elif data[pos : pos + 2] == b"\r\n":
            pos += 2
        if obj_type == "blob":
            results[spec] = (oid, content)
    return results


def _facts_for_change(
    repo: RepoInfo,
    change: Change,
    *,
    graph: DependencyGraph,
    historical_blobs: dict[tuple[str, str], tuple[str, bytes]],
    cache: FactCache,
) -> FileFacts | None:
    if change.is_binary or change.status == "D":
        return None
    if detect_language(change.file_path) not in ANALYZABLE_LANGUAGES:
        return None

    if change.is_working_tree:
        if change.file_path in graph.files:
            return graph.files[change.file_path]
        full_path = repo.root / change.file_path
        if not full_path.is_file():
            return None
        try:
            return analyze_blob(change.file_path, full_path.read_bytes(), cache=cache)
        except OSError:
            return None

    blob_entry = historical_blobs.get((change.commit_hash, change.file_path))
    if blob_entry is None:
        return None
    oid, raw_bytes = blob_entry
    return analyze_blob(change.file_path, raw_bytes, blob_hash=oid, cache=cache)


def analyze_changes(
    repo: RepoInfo,
    changes: Sequence[Change],
    *,
    use_cache: bool = True,
    graph: DependencyGraph | None = None,
    ignore_globs: Sequence[str] = (),
) -> tuple[DependencyGraph, list[ChangeImpact]]:
    """Analyze changed symbols per (commit, file) and map current-tree dependents."""
    cache = FactCache(repo.git_dir, enabled=use_cache)
    dep_graph = (
        graph
        if graph is not None
        else build_dependency_graph(repo, cache=cache, ignore_globs=ignore_globs)
    )
    filtered_changes = [
        ch for ch in changes if not should_ignore_path(ch.file_path, ignore_globs)
    ]

    historical_specs = [
        (ch.commit_hash, ch.file_path)
        for ch in filtered_changes
        if not ch.is_working_tree
        and not ch.is_binary
        and ch.status != "D"
        and detect_language(ch.file_path) in ANALYZABLE_LANGUAGES
    ]
    historical_blobs = read_historical_blobs(repo, historical_specs)

    impacts: list[ChangeImpact] = []
    for ch in filtered_changes:
        file_deps = dep_graph.dependents_for_file(ch.file_path)
        blob_facts = _facts_for_change(
            repo,
            ch,
            graph=dep_graph,
            historical_blobs=historical_blobs,
            cache=cache,
        )

        if blob_facts is None or not blob_facts.parse_ok:
            impacts.append(
                ChangeImpact(
                    change=ch,
                    changed_symbols=(),
                    file_dependents=file_deps,
                    symbol_dependents={},
                    used_file_fallback=True,
                    all_dependents=file_deps,
                )
            )
            continue

        matched_symbols = map_ranges_to_symbols(blob_facts.symbols, ch.changed_ranges)
        current_file_facts = dep_graph.files.get(ch.file_path)
        current_names = (
            {sym.name for sym in current_file_facts.symbols}
            if current_file_facts is not None
            else set()
        )

        changed_syms: list[ChangedSymbol] = []
        sym_deps: dict[str, tuple[str, ...]] = {}
        has_removed = False
        combined_deps: set[str] = set(file_deps)

        for sym in matched_symbols:
            exists_now = sym.name in current_names
            if exists_now:
                changed_syms.append(ChangedSymbol(symbol=sym, exists_in_current=True))
                refs = dep_graph.dependents_for_symbol(
                    sym.name, exclude_file=ch.file_path
                )
                sym_deps[sym.name] = refs
                combined_deps.update(refs)
            else:
                has_removed = True
                changed_syms.append(
                    ChangedSymbol(
                        symbol=sym,
                        exists_in_current=False,
                        note="since removed/renamed",
                    )
                )

        combined_deps.discard(ch.file_path)
        used_fallback = (len(changed_syms) == 0) or has_removed
        impacts.append(
            ChangeImpact(
                change=ch,
                changed_symbols=tuple(changed_syms),
                file_dependents=file_deps,
                symbol_dependents=sym_deps,
                used_file_fallback=used_fallback,
                all_dependents=tuple(sorted(combined_deps)),
            )
        )

    return dep_graph, impacts
