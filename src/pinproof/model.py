"""Data types shared by the indexer, the store and the checker."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class Kind(StrEnum):
    MODULE = "module"
    CLASS = "class"
    FUNCTION = "function"
    ATTRIBUTE = "attribute"
    EXTERNAL = "external"  # re-exported from another distribution


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # positional-only | positional or keyword | keyword-only | variadic ...
    required: bool


@dataclass
class ApiObject:
    """One module, class, function or attribute, identified by where it is defined."""

    id: str
    kind: Kind
    public_path: str | None = None
    signature: str = ""
    doc: str = ""
    deprecated: str = ""
    # None means the parameters cannot be trusted (unknown decorator, compiled code, ...).
    params: list[Param] | None = None
    # Id of the class that a function returns or an attribute holds, when it is annotated.
    result: str | None = None
    # Why members that are absent from the index might still exist at runtime.
    dynamic: str = ""
    # The class defines __getattr__, so its instances can have attributes the index lacks.
    instance_dynamic: bool = False
    # How the first parameter is bound: "", "instance", "class" or "property".
    binding: str = ""

    def to_row(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Member:
    parent: str
    name: str
    child: str
    inherited: bool = False


@dataclass
class PackageIndex:
    name: str
    version: str
    import_names: list[str]
    objects: dict[str, ApiObject] = field(default_factory=dict)
    members: list[Member] = field(default_factory=list)
    # String literals found next to a module-level __getattr__, used to judge lazy names.
    literals: set[str] = field(default_factory=set)


class Verdict(StrEnum):
    EXISTS = "exists"
    MISSING = "missing"
    UNKNOWN = "unknown"
