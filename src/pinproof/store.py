"""One SQLite file per package version: exact lookups plus full-text search."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from packaging.utils import canonicalize_name

from pinproof.indexer import build_index
from pinproof.model import ApiObject, Kind, PackageIndex, Param, Verdict
from pinproof.pypi import PyPIClient

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE objects (
  rowid INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, public_path TEXT,
  signature TEXT, doc TEXT, deprecated TEXT, params TEXT, result TEXT, dynamic TEXT,
  instance_dynamic INTEGER, binding TEXT);
CREATE INDEX objects_public ON objects(public_path);
CREATE TABLE members (parent TEXT, name TEXT, child TEXT, inherited INTEGER,
  PRIMARY KEY (parent, name)) WITHOUT ROWID;
CREATE TABLE literals (word TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE VIRTUAL TABLE docs USING fts5(
  name, path, signature, summary, doc, content='', tokenize='porter unicode61');
"""


# Reasons for doubt that the package's own strings can settle.
SPELLED_OUT = {"module defines __getattr__", "class is changed after it is defined"}


def split_identifier(text: str) -> str:
    """`readCsv_file` -> `read csv file`, so prose can match code names."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return re.sub(r"[_\W]+", " ", spaced).strip()


def summary_line(obj: ApiObject) -> str:
    """First paragraph of the docstring, on one line."""
    first = re.split(r"\n\s*\n", obj.doc.strip(), maxsplit=1)[0]
    return " ".join(first.split())[:240]


@dataclass(frozen=True)
class Lookup:
    verdict: Verdict
    obj: ApiObject | None = None
    # Where resolution stopped, and why it cannot be certain.
    parent: ApiObject | None = None
    missing: str = ""
    reason: str = ""


class PackageStore:
    """Read access to one indexed package version. Safe to share between threads."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()
        self._cache: dict[str, ApiObject | None] = {}
        meta = dict(self.db.execute("SELECT key, value FROM meta").fetchall())
        self.name: str = meta["name"]
        self.version: str = meta["version"]
        self.import_names: list[str] = json.loads(meta["import_names"])

    @property
    def db(self) -> sqlite3.Connection:
        if not hasattr(self._local, "db"):
            self._local.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        db: sqlite3.Connection = self._local.db
        return db

    def get(self, oid: str) -> ApiObject | None:
        if oid not in self._cache:
            row = self.db.execute(
                "SELECT id, kind, public_path, signature, doc, deprecated, params, result, "
                "dynamic, instance_dynamic, binding FROM objects WHERE id = ?",
                (oid,),
            ).fetchone()
            self._cache[oid] = self._object(row) if row else None
        return self._cache[oid]

    @staticmethod
    def _object(row: tuple[object, ...]) -> ApiObject:
        values = list(row)
        values[1] = Kind(str(row[1]))
        values[6] = None if row[6] is None else [Param(*p) for p in json.loads(str(row[6]))]
        values[9] = bool(row[9])
        return ApiObject(*values)  # type: ignore[arg-type]

    def by_rowid(self, rowid: int) -> ApiObject:
        row = self.db.execute("SELECT id FROM objects WHERE rowid = ?", (rowid,)).fetchone()
        found = self.get(row[0])
        assert found is not None  # noqa: S101 - rowids come from this database
        return found

    def member_names(self, oid: str) -> list[str]:
        rows = self.db.execute("SELECT name FROM members WHERE parent = ?", (oid,))
        return [r[0] for r in rows]

    def member(self, parent: ApiObject, name: str, *, on_instance: bool = False) -> Lookup:
        """Does `parent.name` exist? Says UNKNOWN whenever static analysis cannot be sure."""
        row = self.db.execute(
            "SELECT child FROM members WHERE parent = ? AND name = ?", (parent.id, name)
        ).fetchone()
        if row:
            return Lookup(Verdict.EXISTS, self.get(row[0]), parent)
        if name.startswith("__") and name.endswith("__"):
            return Lookup(Verdict.UNKNOWN, None, parent, name, "special names are not checked")
        reason = parent.dynamic
        if parent.kind in (Kind.EXTERNAL, Kind.ATTRIBUTE, Kind.FUNCTION):
            reason = "its type is not known"
        if on_instance and parent.instance_dynamic:
            reason = "class defines __getattr__"
        if reason in SPELLED_OUT and not self._mentioned(name):
            reason = ""  # a generated name is written down somewhere, and this one is not
        verdict = Verdict.UNKNOWN if reason else Verdict.MISSING
        return Lookup(verdict, None, parent, name, reason)

    def _mentioned(self, word: str) -> bool:
        return bool(self.db.execute("SELECT 1 FROM literals WHERE word = ?", (word,)).fetchone())

    def lookup(self, dotted: str) -> Lookup:
        """Resolve a dotted path such as `pandas.DataFrame.append`."""
        head, *rest = dotted.split(".")
        current = self.get(head) if head in self.import_names else None
        if current is None:
            return Lookup(Verdict.MISSING, None, None, head)
        for name in rest:
            step = self.member(current, name)
            if step.verdict is not Verdict.EXISTS:
                return step
            if step.obj is None:
                return Lookup(Verdict.UNKNOWN, None, current, name, "its type is not known")
            current = step.obj
        return Lookup(Verdict.EXISTS, current)

    def public_api(self) -> dict[str, ApiObject]:
        rows = self.db.execute("SELECT public_path, id FROM objects WHERE public_path IS NOT NULL")
        return {path: obj for path, oid in rows if (obj := self.get(oid))}


def write_index(index: PackageIndex, path: Path) -> None:
    """Build next to the final file and rename, so readers never see a partial index."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")
    partial.unlink(missing_ok=True)
    db = sqlite3.connect(partial)
    try:
        db.executescript(SCHEMA)
        db.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [
                ("name", index.name),
                ("version", index.version),
                ("import_names", json.dumps(index.import_names)),
            ],
        )
        for rowid, obj in enumerate(index.objects.values(), 1):
            params = (
                None
                if obj.params is None
                else json.dumps([[p.name, p.kind, p.required] for p in obj.params])
            )
            db.execute(
                "INSERT INTO objects VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (rowid, obj.id, obj.kind, obj.public_path, obj.signature, obj.doc, obj.deprecated,
                 params, obj.result, obj.dynamic, obj.instance_dynamic, obj.binding),
            )  # fmt: skip
            if obj.public_path and (obj.doc or obj.kind in (Kind.CLASS, Kind.FUNCTION)):
                name = obj.public_path.rsplit(".", 1)[-1]
                db.execute(
                    "INSERT INTO docs(rowid, name, path, signature, summary, doc) "
                    "VALUES (?,?,?,?,?,?)",
                    (rowid, f"{name} {split_identifier(name)}", split_identifier(obj.public_path),
                     split_identifier(obj.signature), summary_line(obj), obj.doc),
                )  # fmt: skip
        db.executemany(
            "INSERT OR IGNORE INTO members VALUES (?,?,?,?)",
            [(m.parent, m.name, m.child, m.inherited) for m in index.members],
        )
        db.executemany("INSERT INTO literals VALUES (?)", [(w,) for w in index.literals])
        db.commit()
    finally:
        db.close()
    partial.replace(path)


class Library:
    """Opens package versions, indexing each one the first time it is asked for."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        client: PyPIClient | None = None,
        builder: Callable[[str, str, PyPIClient], PackageIndex] = build_index,
    ) -> None:
        default = Path(os.environ.get("PINPROOF_CACHE", Path.home() / ".cache" / "pinproof"))
        self.cache_dir = cache_dir or default
        self.client = client or PyPIClient()
        self._builder = builder
        self._open: dict[tuple[str, str], PackageStore] = {}
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        self._guard = threading.Lock()

    def open(self, name: str, version: str) -> PackageStore:
        key = (canonicalize_name(name), version)
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:  # two callers asking for the same package build it once
            if key not in self._open:
                path = self.cache_dir / f"v{SCHEMA_VERSION}" / f"{key[0]}-{version}.sqlite"
                if not path.exists():
                    write_index(self._builder(key[0], version, self.client), path)
                self._open[key] = PackageStore(path)
            return self._open[key]

    def open_all(self, pins: Iterable[tuple[str, str]]) -> list[PackageStore]:
        return [self.open(name, version) for name, version in pins]
