"""Facts about a source file that decide how far its static index can be trusted."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

BLOCKS = (ast.If, ast.For, ast.While, ast.Try, ast.TryStar, ast.With)
NAMESPACE_CALLS = {"globals", "vars", "locals"}


@dataclass
class Surface:
    # Names bound only under `if TYPE_CHECKING:`, so absent at runtime.
    hidden_names: set[str] = field(default_factory=set)
    # Modules that `import *` pulls from, as (relative level, dotted name).
    star_sources: list[tuple[int, str]] = field(default_factory=list)
    # `__all__` is anything other than one literal list.
    computed_all: bool = False
    # The names in a literal `__all__`; None when the module has none.
    exports: set[str] | None = None
    # Functions defined inside a condition or more than once, so their signature is uncertain.
    conditional: set[str] = field(default_factory=set)
    # The module writes to its own namespace, for example through globals().
    rewrites_namespace: bool = False
    # Classes that this file really defines, as opposed to classes known only from a stub.
    classes: set[str] = field(default_factory=set)
    # Classes that module-level code changes after their definition, and names it sets on them.
    altered_classes: set[str] = field(default_factory=set)
    added_attributes: dict[str, set[str]] = field(default_factory=dict)
    # Functions with @overload variants, by the class that holds them ("" for the module).
    overloaded: dict[str, set[str]] = field(default_factory=dict)
    # Identifiers that appear as strings or keyword names: a generated attribute is spelled
    # somewhere, so a name absent from here was not generated.
    words: set[str] = field(default_factory=set)


def scan(source: str) -> Surface:
    surface = Surface()
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        surface.rewrites_namespace = True  # nothing can be claimed about a file we cannot read
        return surface
    runtime: set[str] = set()
    _collect_bound_names(tree.body, runtime, surface.hidden_names)
    surface.hidden_names -= runtime
    surface.classes = {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
    _collect_words(tree, surface.words)
    _collect_conditional(tree.body, surface.conditional)
    _collect_overloads(tree.body, "", surface.overloaded)
    all_statements = 0
    for node in _module_level(tree.body):
        if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
            surface.star_sources.append((node.level, node.module or ""))
        targets = node.targets if isinstance(node, ast.Assign) else []
        if isinstance(node, ast.AugAssign | ast.AnnAssign):
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "__all__":
                all_statements += 1
                value = getattr(node, "value", None)
                items = value.elts if isinstance(value, ast.List | ast.Tuple) else [None]
                names = {str(e.value) for e in items if isinstance(e, ast.Constant)}
                literal = all(isinstance(e, ast.Constant) for e in items)
                surface.computed_all |= not literal or all_statements > 1
                if literal:
                    surface.exports = names
            elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                surface.added_attributes.setdefault(target.value.id, set()).add(target.attr)
            elif _touches_namespace(target):
                surface.rewrites_namespace = True
        if isinstance(node, ast.Expr | ast.Assign) and isinstance(node.value, ast.Call):
            _note_call(node.value, surface)
        if isinstance(node, ast.For):
            # A loop that calls setattr can add any name to whatever it touches.
            for inner in ast.walk(node):
                if isinstance(inner, ast.Call):
                    _note_call(inner, surface)
    return surface


def _module_level(body: list[ast.stmt]) -> list[ast.stmt]:
    found: list[ast.stmt] = []
    for node in body:
        found.append(node)
        if isinstance(node, BLOCKS):
            for name in ("body", "orelse", "finalbody"):
                found.extend(_module_level(getattr(node, name, [])))
            for handler in getattr(node, "handlers", []):
                found.extend(_module_level(handler.body))
    return found


def _note_call(call: ast.Call, surface: Surface) -> None:
    func = call.func
    if _touches_namespace(func):
        surface.rewrites_namespace = True
    if isinstance(func, ast.Name) and func.id == "setattr" and call.args:
        first = ast.unparse(call.args[0])
        surface.rewrites_namespace |= "sys.modules" in first or "__name__" in first
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        surface.altered_classes.add(func.value.id)
        surface.computed_all |= func.value.id == "__all__"  # __all__.extend(...)
    for arg in [*call.args, *(k.value for k in call.keywords)]:
        if isinstance(arg, ast.Name):
            surface.altered_classes.add(arg.id)


def _touches_namespace(node: ast.AST) -> bool:
    """`globals()[...]`, `vars().update` and `sys.modules[__name__]` as a target or callee."""
    if isinstance(node, ast.Subscript | ast.Attribute):
        if isinstance(node, ast.Subscript) and ast.unparse(node) == "sys.modules[__name__]":
            return True
        return _touches_namespace(node.value)
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in NAMESPACE_CALLS
    )


def _collect_conditional(body: list[ast.stmt], found: set[str]) -> None:
    top = {id(n) for n in body}
    for node in _module_level(body):
        if isinstance(node, ast.ClassDef):
            _collect_conditional(node.body, found)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and id(node) not in top:
            found.add(node.name)


def _collect_overloads(body: list[ast.stmt], owner: str, found: dict[str, set[str]]) -> None:
    for node in _module_level(body):
        if isinstance(node, ast.ClassDef):
            _collect_overloads(node.body, node.name, found)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
            ast.unparse(d).rsplit(".", 1)[-1] == "overload" for d in node.decorator_list
        ):
            found.setdefault(owner, set()).add(node.name)


def _is_type_checking(test: ast.expr) -> bool:
    return ast.unparse(test).rsplit(".", 1)[-1] == "TYPE_CHECKING"


def _collect_bound_names(body: list[ast.stmt], names: set[str], hidden: set[str]) -> None:
    for node in body:
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            _collect_bound_names(node.body, hidden, hidden)
            _collect_bound_names(node.orelse, names, hidden)
            continue
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(node.name)
            continue
        if isinstance(node, ast.ClassDef):
            names.add(node.name)
            _collect_bound_names(node.body, names, hidden)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            names.update(a.asname or a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            names.update(n.id for n in ast.walk(node) if isinstance(n, ast.Name))
        elif isinstance(node, BLOCKS):
            for part in ("body", "orelse", "finalbody"):
                _collect_bound_names(getattr(node, part, []), names, hidden)
            for handler in getattr(node, "handlers", []):
                _collect_bound_names(handler.body, names, hidden)


def _collect_words(tree: ast.Module, words: set[str]) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if len(node.value) < 120 and " " not in node.value.strip():
                words.update(re.findall(r"\w+", node.value))
        elif isinstance(node, ast.keyword) and node.arg:
            words.add(node.arg)
