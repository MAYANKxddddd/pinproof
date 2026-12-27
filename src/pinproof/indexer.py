"""Turn unpacked sources into a PackageIndex by static analysis only."""

from __future__ import annotations

import abc
import builtins
import collections
import collections.abc
import datetime
import enum
import io
import json
import logging
import re
import string
import tempfile
import threading
import typing
import warnings
from collections import deque
from pathlib import Path

import griffe

from pinproof.model import ApiObject, Kind, Member, PackageIndex, Param
from pinproof.pypi import PyPIClient, Unpacked, unpack_sources
from pinproof.surface import Surface, scan

# Decorators that leave the call signature alone.
TRANSPARENT_DECORATORS = {
    "Appender", "Substitution", "abstractmethod", "array_function_dispatch", "cache",
    "cached_property", "classmethod", "contextmanager", "deprecated", "doc", "final", "lru_cache",
    "overload", "override", "property", "set_module", "setter", "staticmethod", "validate_params",
}  # fmt: skip
# Bases outside the package that add no public attributes of their own.
INERT_BASES = {
    "ABC", "Generic", "Protocol", "object",
}  # fmt: skip
# Standard library modules whose classes may be inspected directly. The list is short and fixed so
# that indexing never imports anything a package asks for.
STDLIB = {
    m.__name__: m
    for m in (abc, builtins, collections, collections.abc, datetime, enum, io, json, logging,
              string, threading, typing, warnings)
}  # fmt: skip
DEPRECATED_DOC = re.compile(r"\.\. deprecated::\s*(.+)")
TEST_MODULES = {"tests", "testing", "conftest"}
MAX_DOC = 6000


def _base_path(base: object) -> str:
    """Absolute dotted path of a base class expression such as `mod.Base[T]`."""
    if isinstance(base, griffe.ExprSubscript):
        base = base.left
    return base.canonical_path if isinstance(base, griffe.Expr) else str(base)


class Indexer:
    def __init__(self, name: str, version: str, unpacked: Unpacked, root: Path) -> None:
        self.root = root
        self.compiled = set(unpacked.compiled_modules)
        self.index = PackageIndex(name, version, unpacked.import_names)
        self._surfaces: dict[Path, Surface] = {}

    def run(self) -> PackageIndex:
        loader = griffe.GriffeLoader(search_paths=[str(self.root)], allow_inspection=False)
        roots: list[griffe.Object] = []
        for name in self.index.import_names:
            try:
                loaded = loader.load(name)
            except (ImportError, griffe.GriffeError, SyntaxError, UnicodeDecodeError):
                self._add_compiled(name)
                continue
            if isinstance(loaded, griffe.Object):
                self._restore_runtime(loaded)
                roots.append(loaded)
        loader.resolve_aliases(implicit=True, external=False)
        for obj in roots:
            self._walk(obj)
        for module in sorted(self.compiled):
            self._attach_compiled(module)
        for surface in self._surfaces.values():
            self.index.literals |= surface.words
        self._assign_public_paths()
        return self.index

    def _restore_runtime(self, obj: griffe.Object) -> None:
        """Griffe also hides names from the `else` of `if TYPE_CHECKING:`; those are real."""
        hidden = self._surface(obj).hidden_names
        for name, member in obj.members.items():
            if not member.runtime and name not in hidden:
                member.runtime = True
            if isinstance(member, griffe.Module | griffe.Class):
                self._restore_runtime(member)

    # -- walking -----------------------------------------------------------------------------

    def _walk(self, root: griffe.Object) -> None:
        queue: deque[griffe.Object] = deque([root])
        while queue:
            obj = queue.popleft()
            oid = obj.canonical_path
            if oid in self.index.objects:
                continue
            self.index.objects[oid] = self._describe(obj)
            if not isinstance(obj, griffe.Module | griffe.Class):
                continue
            inherited = self._inherited(obj)
            surface = self._surface(obj)
            is_module = isinstance(obj, griffe.Module)
            lazy = is_module and "__getattr__" in obj.members
            starred = self._star_members(obj, set()) if isinstance(obj, griffe.Module) else {}
            for name, member in {**starred, **inherited, **obj.members}.items():
                # Names imported under `if TYPE_CHECKING:` do not exist at runtime, unless the
                # module declares them there for type checkers and serves them lazily (PEP 562).
                if is_module and not lazy and name in obj.members and name in surface.hidden_names:
                    continue
                child = self._target(member)
                if isinstance(child, str):
                    self.index.objects.setdefault(child, ApiObject(child, Kind.EXTERNAL))
                    child_id = child
                else:
                    child_id = child.canonical_path
                    queue.append(child)
                is_inherited = name in inherited and name not in obj.members
                self.index.members.append(Member(oid, name, child_id, is_inherited))
            self._add_overload_only(obj)
            if isinstance(obj, griffe.Class):
                self._add_stdlib_members(obj)
                self._add_attached_members(obj, surface)

    def _star_members(
        self, module: griffe.Module, seen: set[str]
    ) -> dict[str, griffe.Object | griffe.Alias]:
        """Names that `from x import *` brings in, resolved from what each source exports."""
        found: dict[str, griffe.Object | griffe.Alias] = {}
        seen.add(module.path)
        for level, name in self._surface(module).star_sources:
            source = self._star_source(module, level, name)
            if source is None or source.path in seen:
                continue
            surface = self._surface(source)
            for key, member in {**self._star_members(source, seen), **source.members}.items():
                exported = key[0] != "_" if surface.exports is None else key in surface.exports
                if exported and key not in surface.hidden_names:
                    found[key] = member
        return found

    def _add_overload_only(self, obj: griffe.Object) -> None:
        """Stub functions with @overload variants and no implementation, which Griffe drops."""
        own = {*obj.members, *self._inherited(obj)}
        for owner in self._lineage(obj) if isinstance(obj, griffe.Class) else [obj]:
            key = owner.name if isinstance(owner, griffe.Class) else ""
            surfaces = [self._surface(owner), self._stub_surface(owner)]
            for name in set().union(*(s.overloaded.get(key, set()) for s in surfaces)) - own:
                own.add(name)
                child = f"{owner.canonical_path}.{name}"
                self.index.objects.setdefault(child, ApiObject(child, Kind.FUNCTION))
                self.index.members.append(Member(obj.canonical_path, name, child, owner is not obj))

    def _add_attached_members(self, cls: griffe.Class, surface: Surface) -> None:
        """Attributes that the module sets on the class after defining it: `Cls.name = ...`."""
        for name in surface.added_attributes.get(cls.name, ()):
            child = f"{cls.canonical_path}.{name}"
            self.index.objects.setdefault(child, ApiObject(child, Kind.ATTRIBUTE))
            self.index.members.append(Member(cls.canonical_path, name, child))

    def _surface(self, obj: griffe.Object) -> Surface:
        return self._scan(obj.filepath)

    def _stub_surface(self, obj: griffe.Object) -> Surface:
        path = obj.filepath
        return self._scan(path.with_suffix(".pyi") if isinstance(path, Path) else None)

    def _scan(self, path: object) -> Surface:
        if not isinstance(path, Path) or not path.is_file():
            return Surface()
        if path not in self._surfaces:
            self._surfaces[path] = scan(path.read_text(encoding="utf-8", errors="replace"))
        return self._surfaces[path]

    def _add_stdlib_members(self, cls: griffe.Class) -> None:
        own = {*cls.members, *self._inherited(cls)}
        for klass in self._lineage(cls):
            for base in klass.bases:
                found = self._stdlib_class(base)
                for name in dir(found) if found else ():
                    if name not in own:
                        own.add(name)
                        child = f"ext:{found.__module__}.{found.__qualname__}.{name}"  # type: ignore[union-attr]
                        self.index.objects.setdefault(child, ApiObject(child, Kind.EXTERNAL))
                        self.index.members.append(Member(cls.canonical_path, name, child, True))

    @staticmethod
    def _stdlib_class(base: object) -> type | None:
        """The standard library class that a base expression names, if it is one we know."""
        text = str(base).split("[")[0]
        if text.rsplit(".", 1)[-1] in ("TypedDict", "NamedTuple"):
            return dict if text.endswith("TypedDict") else tuple
        for candidate in (_base_path(base), f"builtins.{text}"):
            module, _, name = candidate.rpartition(".")
            found = getattr(STDLIB.get(module), name, None)
            if isinstance(found, type):
                return found
        return None

    @staticmethod
    def _lineage(cls: griffe.Class) -> list[griffe.Class]:
        try:
            return [cls, *cls.mro()]
        except (ValueError, griffe.GriffeError):
            return [cls]

    @staticmethod
    def _target(member: griffe.Object | griffe.Alias) -> griffe.Object | str:
        """The real object behind a member, or a dotted path when it is outside the package."""
        if not isinstance(member, griffe.Alias):
            return member
        try:
            final = member.final_target
        except (griffe.AliasResolutionError, griffe.CyclicAliasError):
            return f"ext:{member.target_path}"
        return final

    @staticmethod
    def _inherited(obj: griffe.Object) -> dict[str, griffe.Object | griffe.Alias]:
        if not isinstance(obj, griffe.Class):
            return {}
        try:
            return dict(obj.inherited_members)
        except (ValueError, griffe.GriffeError):
            return {}

    # -- describing --------------------------------------------------------------------------

    def _describe(self, obj: griffe.Object) -> ApiObject:
        doc = obj.docstring.value[:MAX_DOC] if obj.docstring else ""
        out = ApiObject(obj.canonical_path, Kind.ATTRIBUTE, doc=doc)
        note = DEPRECATED_DOC.search(doc)
        decorators = obj.decorators if isinstance(obj, griffe.Function | griffe.Class) else []
        marked = [d for d in decorators if d.callable_path.rsplit(".", 1)[-1] == "deprecated"]
        if marked:
            text = re.search(r"""(['"])(.+?)\1""", str(marked[0].value))
            out.deprecated = text.group(2) if text else "deprecated"
        elif note:
            out.deprecated = f"deprecated since {note.group(1).strip()}"
        if isinstance(obj, griffe.Module):
            out.kind = Kind.MODULE
            out.dynamic = self._module_dynamics(obj)
        elif isinstance(obj, griffe.Class):
            out.kind = Kind.CLASS
            out.dynamic = self._class_dynamics(obj)
            hooks = {"__getattr__", "__getattribute__"}
            out.instance_dynamic = bool(hooks & {*obj.members, *self._inherited(obj)})
            out.signature = f"class {obj.name}"
            init = self._constructor(obj)
            if init:
                out.params = init.params
                out.signature = init.signature.replace("__init__", obj.name, 1)
        elif isinstance(obj, griffe.Function):
            out.kind = Kind.FUNCTION
            self._describe_function(obj, out)
        elif isinstance(obj, griffe.Attribute):
            if "property" in obj.labels:
                out.binding = "property"
            out.result = self._class_of(obj.annotation, obj)
            value = f" = {obj.value}" if obj.value is not None else ""
            note_ = f": {obj.annotation}" if obj.annotation is not None else ""
            out.signature = f"{obj.name}{note_}{value}"[:300]
        return out

    def _describe_function(self, func: griffe.Function, out: ApiObject) -> None:
        overloads = func.overloads or []
        variants = [func] if not self._is_stub(func) or not overloads else list(overloads)
        out.signature = f"{func.name}({self._render(func)})"
        if func.returns is not None:
            out.signature += f" -> {func.returns}"
        out.result = self._class_of(func.returns, func)
        labels = func.labels
        in_class = isinstance(func.parent, griffe.Class)
        if "staticmethod" in labels or not in_class:
            out.binding = ""
        else:
            out.binding = "class" if "classmethod" in labels else "instance"
        if any(not self._is_transparent(d) for d in func.decorators):
            return
        if func.name in self._surface(func).conditional:
            return
        params = [self._params(v) for v in variants]
        # Several overload-only stubs: too ambiguous to judge arguments, so leave unknown.
        out.params = params[0] if len(params) == 1 else None

    @staticmethod
    def _is_stub(func: griffe.Function) -> bool:
        path = func.filepath
        return isinstance(path, Path) and path.suffix == ".pyi"

    @staticmethod
    def _is_transparent(decorator: griffe.Decorator) -> bool:
        return decorator.callable_path.rsplit(".", 1)[-1] in TRANSPARENT_DECORATORS

    @staticmethod
    def _params(func: griffe.Function) -> list[Param]:
        return [Param(p.name, p.kind.value if p.kind else "", p.required) for p in func.parameters]

    @staticmethod
    def _render(func: griffe.Function) -> str:
        parts = []
        keyword_only = False
        for param in func.parameters:
            kind = param.kind
            if kind is griffe.ParameterKind.keyword_only and not keyword_only:
                parts.append("*")
            if kind in (griffe.ParameterKind.keyword_only, griffe.ParameterKind.var_positional):
                keyword_only = True
            prefix = {
                griffe.ParameterKind.var_positional: "*",
                griffe.ParameterKind.var_keyword: "**",
            }.get(kind, "") if kind else ""  # fmt: skip
            text = prefix + param.name
            if param.annotation is not None:
                text += f": {param.annotation}"
            if param.default is not None and not prefix:
                text += f" = {param.default}"
            parts.append(text)
        return ", ".join(parts)

    def _constructor(self, cls: griffe.Class) -> ApiObject | None:
        """Signature of `Class(...)`, or None when something else decides it."""
        if "metaclass" in cls.keywords or self._class_dynamics(cls):
            return None
        if any(not self._is_transparent(d) for d in cls.decorators) and "dataclass" not in str(
            [d.callable_path for d in cls.decorators]
        ):
            return None
        members = {**self._inherited(cls), **cls.members}
        if "__new__" in members:
            return None
        init = members.get("__init__")
        if init is None:
            return None
        target = self._target(init)
        if not isinstance(target, griffe.Function):
            return None
        out = ApiObject(target.canonical_path, Kind.FUNCTION)
        self._describe_function(target, out)
        return out

    def _class_of(self, annotation: object, scope: griffe.Object) -> str | None:
        """Resolve an annotation to one class of this package, ignoring `| None`."""
        if annotation is None:
            return None
        text = str(annotation).strip("'\"")
        text = re.sub(r"^(?:typing\.)?Optional\[(.+)\]$", r"\1", text)
        parts = [p.strip() for p in text.split("|") if p.strip() != "None"]
        if len(parts) != 1 or not re.fullmatch(r"[\w.]+", parts[0]):
            return None
        if parts[0] == "Self":
            return "Self"
        try:
            path = scope.resolve(parts[0])
            found = scope.modules_collection[path]
            if isinstance(found, griffe.Alias):
                found = found.final_target
        except (KeyError, griffe.GriffeError, ValueError):
            return None
        return found.canonical_path if isinstance(found, griffe.Class) else None

    # -- things static analysis cannot see -----------------------------------------------------

    def _module_dynamics(self, module: griffe.Module) -> str:
        if "__getattr__" in module.members:
            return "module defines __getattr__"
        surface = self._surface(module)
        if surface.rewrites_namespace:
            return "module changes its own namespace at import time"
        for level, name in surface.star_sources:
            source = self._star_source(module, level, name)
            if source is None:
                return f"star import of {name} could not be followed"
            if self._surface(source).computed_all or self._module_dynamics_shallow(source):
                return f"star import of {source.path}, whose exported names are computed"
        return ""

    def _module_dynamics_shallow(self, module: griffe.Module) -> bool:
        return "__getattr__" in module.members or self._surface(module).rewrites_namespace

    @staticmethod
    def _star_source(module: griffe.Module, level: int, name: str) -> griffe.Module | None:
        base = module.path.split(".")
        if level:
            keep = len(base) - level + (1 if module.is_init_module else 0)
            name = ".".join([*base[:keep], *([name] if name else [])])
        try:
            found = module.modules_collection[name]
        except KeyError:
            return None
        return found if isinstance(found, griffe.Module) else None

    def _class_dynamics(self, cls: griffe.Class) -> str:
        try:
            lineage = [cls, *cls.mro()]
        except (ValueError, griffe.GriffeError):
            return "base classes could not be ordered"
        for klass in lineage:
            surface = self._surface(klass)
            if klass.name not in surface.classes or str(klass.filepath).endswith(".pyi"):
                return "class is known only from type stubs, which may be incomplete"
            if any(
                not self._is_transparent(d) and "dataclass" not in d.callable_path
                for d in klass.decorators
            ):
                return "class is changed by a decorator"
            if klass.name in surface.altered_classes:
                return "class is changed after it is defined"
            resolved = {b.canonical_path for b in klass.resolved_bases}
            for base in klass.bases:
                text = str(base).split("[")[0]
                if text.rsplit(".", 1)[-1] in INERT_BASES or self._stdlib_class(base):
                    continue
                if not self._in_package(klass, base, resolved):
                    return f"inherits from {text}, which is outside the package"
        return ""

    @staticmethod
    def _in_package(klass: griffe.Class, base: object, resolved: set[str]) -> bool:
        try:
            found = klass.modules_collection[_base_path(base)]
            if isinstance(found, griffe.Alias):
                found = found.final_target
            if not isinstance(found, griffe.Class):
                return False  # built by a call, or an alias for something we cannot name
            return found.canonical_path in resolved
        except (KeyError, griffe.GriffeError):
            return False

    def _add_compiled(self, module: str) -> None:
        self.index.objects.setdefault(
            module, ApiObject(module, Kind.MODULE, dynamic="compiled module without type stubs")
        )

    def _attach_compiled(self, module: str) -> None:
        """Compiled modules have no source: record that they exist, and nothing else."""
        known = self.index.objects.get(module)
        if known is None:
            self._add_compiled(module)
        elif not known.dynamic:
            known.dynamic = "compiled module; its type stubs may be incomplete"
        parent, _, name = module.rpartition(".")
        existing = {(m.parent, m.name) for m in self.index.members if m.name == name}
        if parent in self.index.objects and (parent, name) not in existing:
            self.index.members.append(Member(parent, name, module))

    # -- public paths ------------------------------------------------------------------------

    def _assign_public_paths(self) -> None:
        """Give each object the shortest dotted path that has no private part."""
        children: dict[str, list[Member]] = {}
        for member in self.index.members:
            private = member.name.startswith("_") or member.name in TEST_MODULES
            if not private and not member.inherited:
                children.setdefault(member.parent, []).append(member)
        queue = deque((name, name) for name in self.index.import_names if name[0] != "_")
        while queue:
            oid, path = queue.popleft()
            obj = self.index.objects.get(oid)
            if obj is None or obj.public_path is not None or obj.kind is Kind.EXTERNAL:
                continue
            obj.public_path = path
            queue.extend((m.child, f"{path}.{m.name}") for m in children.get(oid, []))


def build_index(name: str, version: str, client: PyPIClient) -> PackageIndex:
    blob = client.download_wheel(name, version)
    with tempfile.TemporaryDirectory(prefix="pinproof-") as folder:
        root = Path(folder)
        return Indexer(name, version, unpack_sources(blob, root), root).run()
