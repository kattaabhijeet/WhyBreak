"""Content-addressed JSON cache for extracted static analysis facts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from whybreak.models import FileFacts, ImportRef, Symbol

ANALYZER_VERSION = "1"


def git_blob_hash(data: bytes) -> str:
    """Compute Git's SHA-1 blob object ID for raw file bytes."""
    header = f"blob {len(data)}\x00".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def _is_writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def resolve_cache_dir(git_dir: Path | None = None) -> Path | None:
    """Resolve `<git-dir>/whybreak/` or fall back to XDG/user cache."""
    candidates: list[Path] = []
    if git_dir is not None:
        candidates.append(git_dir / "whybreak")

    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        candidates.append(Path(xdg_cache) / "whybreak")
    else:
        candidates.append(Path.home() / ".cache" / "whybreak")

    for candidate in candidates:
        if _is_writable_dir(candidate):
            return candidate
    return None


class FactCache:
    """JSON cache storing FileFacts keyed by (blob_hash, ANALYZER_VERSION)."""

    def __init__(
        self,
        git_dir: Path | None = None,
        *,
        enabled: bool = True,
        cache_dir: Path | None = None,
    ) -> None:
        self.enabled = enabled
        if not enabled:
            self.cache_dir: Path | None = None
        elif cache_dir is not None:
            self.cache_dir = cache_dir if _is_writable_dir(cache_dir) else None
        else:
            self.cache_dir = resolve_cache_dir(git_dir)

    def _entry_path(self, blob_hash: str) -> Path | None:
        if not self.enabled or self.cache_dir is None:
            return None
        return self.cache_dir / f"{ANALYZER_VERSION}_{blob_hash}.json"

    def get(
        self,
        blob_hash: str,
        *,
        file_path: str,
        expected_language: str,
    ) -> FileFacts | None:
        """Load cached facts for blob_hash, returning None on miss or any error."""
        path = self._entry_path(blob_hash)
        if path is None or not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or payload.get("version") != ANALYZER_VERSION
                or payload.get("blob_hash") != blob_hash
                or payload.get("language") != expected_language
            ):
                return None

            imports = tuple(
                ImportRef(
                    module=item["module"],
                    names=tuple(item.get("names", ())),
                    level=int(item.get("level", 0)),
                )
                for item in payload["imports"]
            )
            symbols = tuple(
                Symbol(
                    name=item["name"],
                    qualname=item["qualname"],
                    kind=item["kind"],
                    file_path=file_path,
                    start_line=int(item["start_line"]),
                    end_line=int(item["end_line"]),
                )
                for item in payload["symbols"]
            )
            references = tuple(str(ref) for ref in payload["references"])
            parse_ok = bool(payload["parse_ok"])
            return FileFacts(
                file_path=file_path,
                language=expected_language,
                imports=imports,
                symbols=symbols,
                references=references,
                parse_ok=parse_ok,
            )
        except Exception:
            return None

    def put(self, blob_hash: str, facts: FileFacts) -> None:
        """Persist extracted facts as JSON, silently ignoring any I/O errors."""
        path = self._entry_path(blob_hash)
        if path is None:
            return
        try:
            payload = {
                "version": ANALYZER_VERSION,
                "blob_hash": blob_hash,
                "language": facts.language,
                "parse_ok": facts.parse_ok,
                "imports": [
                    {
                        "module": imp.module,
                        "names": list(imp.names),
                        "level": imp.level,
                    }
                    for imp in facts.imports
                ],
                "symbols": [
                    {
                        "name": sym.name,
                        "qualname": sym.qualname,
                        "kind": sym.kind,
                        "start_line": sym.start_line,
                        "end_line": sym.end_line,
                    }
                    for sym in facts.symbols
                ],
                "references": list(facts.references),
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            pass

