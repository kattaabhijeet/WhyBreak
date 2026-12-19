"""Regex fallback analyzer for JS/TS, Java, and other source languages."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from whybreak.models import FileFacts, ImportRef, Symbol

JS_TS_EXTENSIONS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
JAVA_EXTENSIONS = frozenset({".java"})
OTHER_CODE_EXTENSIONS = frozenset(
    {".go", ".rs", ".rb", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".php", ".kt", ".swift", ".scala"}
)

_JS_IMPORT_FROM_RE = re.compile(
    r"""(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?)\s+from\s+['"]([^'"]+)['"]"""
)
_JS_IMPORT_BARE_RE = re.compile(r"""^\s*import\s+['"]([^'"]+)['"]""", re.MULTILINE)
_JS_REQUIRE_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_JAVA_IMPORT_RE = re.compile(r"""^\s*import\s+(?:static\s+)?([A-Za-z_][\w.*]*)\s*;""", re.MULTILINE)

_JS_CLASS_RE = re.compile(
    r"""^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"""
)
_JS_FUNC_RE = re.compile(
    r"""^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*)\s*\("""
)
_JS_ARROW_RE = re.compile(
    r"""^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"""
)
_JS_METHOD_RE = re.compile(
    r"""^\s+(?:async\s+|static\s+|public\s+|private\s+|protected\s+|readonly\s+|override\s+)*(?:get\s+|set\s+)?([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*(?::\s*[\w<>\[\]\s|&?]+)?\{"""
)

_JAVA_TYPE_RE = re.compile(
    r"""^\s*(?:public|private|protected|abstract|final|static|\s)*(?:class|interface|enum|record)\s+([A-Za-z_][\w]*)"""
)
_JAVA_METHOD_RE = re.compile(
    r"""^\s+(?:public|private|protected|static|final|synchronized|abstract|default|\s)+[\w<>\[\],.?@\s]+\s+([A-Za-z_][\w]*)\s*\([^;]*\)\s*(?:throws\s+[\w.,\s]+)?\{"""
)

_GENERIC_DEF_RE = re.compile(
    r"""^\s*(?:pub\s+)?(?:async\s+)?(?:def|fn|func|function|class|struct|interface)\s+([A-Za-z_][\w]*)"""
)

_IDENT_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\b")
_CONTROL_KEYWORDS = frozenset(
    {
        "if",
        "else",
        "for",
        "while",
        "do",
        "switch",
        "case",
        "catch",
        "finally",
        "try",
        "return",
        "throw",
        "new",
        "const",
        "let",
        "var",
        "function",
        "class",
        "interface",
        "enum",
        "import",
        "export",
        "from",
        "default",
        "async",
        "await",
        "public",
        "private",
        "protected",
        "static",
        "final",
        "void",
        "int",
        "long",
        "double",
        "float",
        "boolean",
        "string",
        "true",
        "false",
        "null",
        "undefined",
        "this",
        "super",
        "extends",
        "implements",
        "typeof",
        "instanceof",
        "def",
        "fn",
        "func",
        "struct",
        "package",
    }
)


def detect_language(file_path: str) -> str:
    """Classify a file path into an analyzer language tag."""
    suffix = PurePosixPath(file_path).suffix.lower()
    if suffix in (".py", ".pyi"):
        return "python"
    if suffix in (".ts", ".tsx"):
        return "ts"
    if suffix in JS_TS_EXTENSIONS:
        return "js"
    if suffix in JAVA_EXTENSIONS:
        return "java"
    if suffix in OTHER_CODE_EXTENSIONS:
        return "generic"
    return "unknown"


def _brace_block_end(lines: list[str], start_idx: int) -> int:
    """Find the 1-based closing brace line for a definition starting at start_idx."""
    depth = 0
    seen_open = False
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        for ch in line:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
    return len(lines)


def _extract_brace_language(
    file_path: str,
    source: str,
    *,
    language: str,
    imports: tuple[ImportRef, ...],
    symbol_patterns: tuple[tuple[str, re.Pattern[str]], ...],
) -> FileFacts:
    lines = source.splitlines()
    symbols: list[Symbol] = []
    for idx, line in enumerate(lines):
        line_no = idx + 1
        for kind, pattern in symbol_patterns:
            match = pattern.match(line)
            if match:
                name = match.group(1)
                if name in _CONTROL_KEYWORDS:
                    break
                end_line = _brace_block_end(lines, idx) if "{" in line else line_no
                symbols.append(
                    Symbol(
                        name=name,
                        qualname=name,
                        kind=kind,
                        file_path=file_path,
                        start_line=line_no,
                        end_line=end_line,
                    )
                )
                break

    refs = sorted(
        tok for tok in set(_IDENT_RE.findall(source)) if tok not in _CONTROL_KEYWORDS
    )
    return FileFacts(
        file_path=file_path,
        language=language,
        imports=imports,
        symbols=tuple(symbols),
        references=tuple(refs),
        parse_ok=True,
    )


def _extract_js_ts(file_path: str, source: str, language: str) -> FileFacts:
    imports: list[ImportRef] = []
    seen_imports: set[str] = set()
    for pattern in (_JS_IMPORT_FROM_RE, _JS_IMPORT_BARE_RE, _JS_REQUIRE_RE):
        for match in pattern.finditer(source):
            mod = match.group(1)
            if mod not in seen_imports:
                seen_imports.add(mod)
                imports.append(ImportRef(module=mod))

    return _extract_brace_language(
        file_path,
        source,
        language=language,
        imports=tuple(imports),
        symbol_patterns=(
            ("class", _JS_CLASS_RE),
            ("function", _JS_FUNC_RE),
            ("function", _JS_ARROW_RE),
            ("method", _JS_METHOD_RE),
        ),
    )


def _extract_java(file_path: str, source: str) -> FileFacts:
    imports = tuple(
        ImportRef(module=m.group(1)) for m in _JAVA_IMPORT_RE.finditer(source)
    )
    return _extract_brace_language(
        file_path,
        source,
        language="java",
        imports=imports,
        symbol_patterns=(
            ("class", _JAVA_TYPE_RE),
            ("method", _JAVA_METHOD_RE),
        ),
    )


def _extract_generic(file_path: str, source: str) -> FileFacts:
    lines = source.splitlines()
    raw_defs: list[tuple[str, int]] = []
    for idx, line in enumerate(lines):
        match = _GENERIC_DEF_RE.match(line)
        if match:
            name = match.group(1)
            if name not in _CONTROL_KEYWORDS:
                raw_defs.append((name, idx + 1))

    symbols: list[Symbol] = []
    for i, (name, start_line) in enumerate(raw_defs):
        if "{" in lines[start_line - 1]:
            end_line = _brace_block_end(lines, start_line - 1)
        elif i + 1 < len(raw_defs):
            end_line = max(start_line, raw_defs[i + 1][1] - 1)
        else:
            end_line = len(lines)
        symbols.append(
            Symbol(
                name=name,
                qualname=name,
                kind="function",
                file_path=file_path,
                start_line=start_line,
                end_line=end_line,
            )
        )

    refs = sorted(
        tok for tok in set(_IDENT_RE.findall(source)) if tok not in _CONTROL_KEYWORDS
    )
    return FileFacts(
        file_path=file_path,
        language="generic",
        imports=(),
        symbols=tuple(symbols),
        references=tuple(refs),
        parse_ok=True,
    )


def analyze_generic(file_path: str, source: str) -> FileFacts:
    """Regex-based static fact extraction for non-Python source files."""
    language = detect_language(file_path)
    if language in ("js", "ts"):
        return _extract_js_ts(file_path, source, language)
    if language == "java":
        return _extract_java(file_path, source)
    if language == "generic":
        return _extract_generic(file_path, source)
    return FileFacts(
        file_path=file_path,
        language="unknown",
        imports=(),
        symbols=(),
        references=(),
        parse_ok=False,
    )
