"""The operations every interface (MCP, HTTP, CLI, agent) shares."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from pinproof.checker import Report, check_code
from pinproof.errors import PinproofError
from pinproof.model import ApiObject, Verdict
from pinproof.requirements import parse_pins
from pinproof.search import Searcher
from pinproof.store import Library, PackageStore


class Service:
    def __init__(self, library: Library | None = None, searcher: Searcher | None = None) -> None:
        self.library = library or Library()
        self.searcher = searcher or Searcher()

    def _pins(self, requirements: str) -> dict[str, str]:
        pins = parse_pins(requirements, self.library.client)
        if not pins:
            raise PinproofError("No packages found in the requirements")
        return pins

    def check(self, code: str, requirements: str) -> dict[str, Any]:
        """Check code against pinned versions. Only packages the code imports are indexed."""
        pins = self._pins(requirements)
        stores, skipped = [], []
        for name, version in pins.items():
            if not _might_import(code, name):
                continue
            try:
                stores.append(self.library.open(name, version))
            except PinproofError as exc:
                skipped.append(f"{name}=={version}: {exc}")
        report: Report = check_code(code, stores)
        return {
            "ok": report.ok,
            "checked_against": {s.name: s.version for s in stores},
            "names_checked": report.names_checked,
            "findings": [asdict(f) for f in report.findings],
            "unverified": report.unverified + skipped,
        }

    def search(self, query: str, package: str, version: str, limit: int = 5) -> dict[str, Any]:
        store = self.library.open(package, version)
        hits = self.searcher.search(store, query[:500], max(1, min(limit, 20)))
        return {"package": f"{store.name}=={store.version}", "hits": [asdict(h) for h in hits]}

    def symbol(self, path: str, package: str, version: str) -> dict[str, Any]:
        store = self.library.open(package, version)
        found = store.lookup(path)
        answer: dict[str, Any] = {
            "path": path, "package": f"{store.name}=={store.version}",
            "verdict": found.verdict.value,
        }  # fmt: skip
        if found.verdict is Verdict.EXISTS and found.obj:
            obj = found.obj
            answer |= {
                "kind": obj.kind.value, "signature": obj.signature, "doc": obj.doc,
                "deprecated": obj.deprecated, "defined_at": obj.id,
            }  # fmt: skip
        else:
            answer |= {"missing_part": found.missing, "why_unknown": found.reason}
        return answer

    def compare(
        self, package: str, old: str, new: str, prefix: str = "", limit: int = 100
    ) -> dict[str, Any]:
        """Public API differences between two versions."""
        before, after = self.library.open(package, old), self.library.open(package, new)
        old_api = {p: o for p, o in before.public_api().items() if p.startswith(prefix)}
        new_api = {p: o for p, o in after.public_api().items() if p.startswith(prefix)}
        removed = [p for p in old_api if after.lookup(p).verdict is Verdict.MISSING]
        added = [p for p in new_api if before.lookup(p).verdict is Verdict.MISSING]
        changed = {
            p: change
            for p, obj in old_api.items()
            if (now := new_api.get(p)) and (change := _parameter_change(obj, now))
        }
        uncertain = [p for p in old_api if after.lookup(p).verdict is Verdict.UNKNOWN]
        # When a class disappears, listing each of its methods adds nothing.
        removed = _outermost(removed)
        added = _outermost(added)
        return {
            "package": before.name, "old": old, "new": new,
            "counts": {"removed": len(removed), "added": len(added), "changed": len(changed)},
            "removed": removed[:limit], "added": added[:limit],
            "possibly_removed": _outermost(uncertain)[:limit],
            "changed_parameters": dict(list(changed.items())[:limit]),
        }  # fmt: skip

    def warm(self, requirements: str) -> list[PackageStore]:
        return self.library.open_all(self._pins(requirements).items())


def _might_import(code: str, distribution: str) -> bool:
    """Cheap filter so that a long lock file does not index hundreds of packages."""
    known = {
        "scikit-learn": "sklearn", "beautifulsoup4": "bs4", "pyyaml": "yaml", "pillow": "PIL",
        "opencv-python": "cv2", "python-dateutil": "dateutil", "pyjwt": "jwt",
    }  # fmt: skip
    guess = known.get(distribution, distribution.replace("-", "_"))
    parts = {guess, guess.split("_")[0], guess.removeprefix("python_")}
    return any(part and part.lower() in code.lower() for part in parts)


def _parameter_change(old: ApiObject, new: ApiObject) -> dict[str, list[str]] | None:
    if old.params is None or new.params is None:
        return None
    before, after = {p.name for p in old.params}, {p.name for p in new.params}
    if before == after:
        return None
    return {"removed": sorted(before - after), "added": sorted(after - before)}


def _outermost(paths: list[str]) -> list[str]:
    kept: set[str] = set()
    for path in sorted(paths, key=lambda p: p.count(".")):
        parts = path.split(".")
        if not any(".".join(parts[:i]) in kept for i in range(1, len(parts))):
            kept.add(path)
    return sorted(kept)
