"""Download wheels from PyPI and unpack only the source files.

Package code is never imported or executed. A wheel is an untrusted zip, so its hash is checked
against PyPI, member paths are validated, and sizes are capped before anything is written.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from pinproof.errors import PackageNotFound, PinproofError, UnsupportedPackage

PYPI = "https://pypi.org/pypi"
MAX_WHEEL_BYTES = 80 * 1024 * 1024
MAX_SOURCE_BYTES = 200 * 1024 * 1024
SOURCE_SUFFIXES = {".py", ".pyi"}
BINARY_SUFFIXES = {".so", ".pyd"}


@dataclass(frozen=True)
class Unpacked:
    """What a wheel contains, after its sources were written to disk."""

    import_names: list[str]
    compiled_modules: list[str]


class PyPIClient:
    def __init__(self, client: httpx.Client | None = None) -> None:
        self._http = client or httpx.Client(timeout=60, follow_redirects=True)

    def _json(self, path: str) -> dict[str, Any]:
        try:
            response = self._http.get(f"{PYPI}/{path}/json")
        except httpx.HTTPError as exc:
            raise PinproofError(f"Could not reach PyPI: {type(exc).__name__}") from exc
        if response.status_code == 404:
            raise PackageNotFound(f"{path.replace('/', '==')} is not on PyPI")
        if response.status_code != 200:
            raise PinproofError(f"PyPI answered {response.status_code} for {path}")
        data: dict[str, Any] = response.json()
        return data

    def resolve(self, name: str, specifier: str = "") -> str:
        """Newest non-yanked release of `name` that satisfies `specifier`."""
        try:
            wanted = SpecifierSet(specifier)
        except InvalidSpecifier as exc:
            raise PinproofError(f"Invalid version specifier: {specifier}") from exc
        releases = self._json(canonicalize_name(name))["releases"]
        available = []
        for raw, files in releases.items():
            try:
                version = Version(raw)
            except InvalidVersion:
                continue
            if files and not all(f["yanked"] for f in files):
                available.append(version)
        matching = list(wanted.filter(available))
        if not matching:
            raise PackageNotFound(f"No release of {name} satisfies '{specifier}'")
        return str(max(matching))

    def download_wheel(self, name: str, version: str) -> bytes:
        files = self._json(f"{canonicalize_name(name)}/{version}")["urls"]
        wheels = [f for f in files if f["packagetype"] == "bdist_wheel"]
        if not wheels:
            raise UnsupportedPackage(f"{name}=={version} has no wheel on PyPI")
        # Pure wheels first, then Linux ones; newest interpreter tag breaks ties.
        chosen = max(
            wheels,
            key=lambda f: (
                f["filename"].endswith("-none-any.whl"),
                "manylinux" in f["filename"] and "x86_64" in f["filename"],
                f["filename"],
            ),
        )
        if chosen["size"] > MAX_WHEEL_BYTES:
            raise UnsupportedPackage(
                f"{name}=={version} is {chosen['size'] >> 20} MB; the limit is "
                f"{MAX_WHEEL_BYTES >> 20} MB"
            )
        try:
            blob = self._http.get(chosen["url"]).raise_for_status().content
        except httpx.HTTPError as exc:
            raise PinproofError(f"Download of {chosen['filename']} failed") from exc
        if hashlib.sha256(blob).hexdigest() != chosen["digests"]["sha256"]:
            raise PinproofError(f"Hash mismatch for {chosen['filename']}")
        return blob


def unpack_sources(blob: bytes, target: Path) -> Unpacked:
    """Write the .py/.pyi members of a wheel under `target`; only record compiled ones."""
    import_names: set[str] = set()
    compiled: set[str] = set()
    written = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for info in archive.infolist():
            path = PurePosixPath(info.filename)
            if info.is_dir() or path.is_absolute() or ".." in path.parts or "\\" in info.filename:
                continue
            top = path.parts[0]
            if top.endswith((".dist-info", ".data")):
                continue
            if path.suffix not in SOURCE_SUFFIXES | BINARY_SUFFIXES:
                continue
            module = path.name.split(".")[0]
            root = module if len(path.parts) == 1 else top
            if not root.isidentifier():
                continue
            import_names.add(root)
            if path.suffix in BINARY_SUFFIXES:
                compiled.add(".".join([*path.parts[:-1], module]))
                continue
            written += info.file_size
            if written > MAX_SOURCE_BYTES:
                raise UnsupportedPackage("The wheel holds too much source to index")
            destination = target.joinpath(*path.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(archive.read(info))
    if not import_names:
        raise UnsupportedPackage("The wheel holds no importable Python modules")
    return Unpacked(sorted(import_names), sorted(compiled))
