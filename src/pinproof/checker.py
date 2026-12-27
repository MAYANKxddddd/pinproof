"""Check a snippet against pinned package versions without running it.

The checker follows imports, assignments and annotated return types. It reports an ERROR only when
the index can rule a name out, a WARNING when the name is absent but the class or module can add
names at runtime, and stays silent when it does not know. A wrong accusation costs more than a miss.
"""

from __future__ import annotations

import ast
import difflib
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from pinproof.errors import PinproofError
from pinproof.model import ApiObject, Kind, Param, Verdict
from pinproof.store import Lookup, PackageStore

MAX_CODE_CHARS = 100_000


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class Finding:
    line: int
    column: int
    severity: Severity
    code: str
    message: str
    package: str
    suggestions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Report:
    findings: list[Finding]
    names_checked: int
    unverified: list[str]

    @property
    def ok(self) -> bool:
        return not any(f.severity is Severity.ERROR for f in self.findings)


@dataclass(frozen=True)
class Ref:
    """What a name in the snippet is known to point at."""

    store: PackageStore
    obj: ApiObject
    instance: bool = False
    # Names defined by the snippet's own subclass, which hide the package's members.
    own: frozenset[str] = frozenset()
    local_class: bool = False


Scope = dict[str, Ref | None]


def check_code(code: str, stores: list[PackageStore]) -> Report:
    if len(code) > MAX_CODE_CHARS:
        raise PinproofError(f"Code is longer than {MAX_CODE_CHARS} characters")
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError) as exc:
        line = getattr(exc, "lineno", None) or 1
        finding = Finding(line, 0, Severity.ERROR, "syntax", f"Not valid Python: {exc}", "")
        return Report([finding], 0, [])
    checker = _Checker({name: s for s in stores for name in s.import_names})
    try:
        checker.block(tree.body, {})
    except RecursionError as exc:
        raise PinproofError("Code is nested too deeply to check") from exc
    unique = dict.fromkeys(
        (f.line, f.column, f.severity, f.code, f.message, f.package, tuple(f.suggestions))
        for f in checker.findings
    )
    findings = [Finding(*key[:6], list(key[6])) for key in sorted(unique)]
    return Report(findings, checker.checked, sorted(checker.unverified))


class _Checker:
    def __init__(self, roots: Mapping[str, PackageStore]) -> None:
        self.roots = roots
        self.findings: list[Finding] = []
        self.unverified: set[str] = set()
        self.checked = 0

    # -- statements --------------------------------------------------------------------------

    def block(self, body: list[ast.stmt], scope: Scope) -> None:
        for statement in body:
            self.statement(statement, scope)

    def statement(self, node: ast.stmt, scope: Scope) -> None:
        match node:
            case ast.Import():
                self._import(node, scope)
            case ast.ImportFrom():
                self._import_from(node, scope)
            case ast.Assign():
                value = self.expr(node.value, scope)
                for target in node.targets:
                    self._bind(target, value, scope)
            case ast.AnnAssign():
                value = self.expr(node.value, scope) if node.value else None
                declared = self.expr(node.annotation, scope)
                if value is None and declared and declared.obj.kind is Kind.CLASS:
                    value = _instance(declared)
                self._bind(node.target, value, scope)
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                self._function(node, scope)
            case ast.ClassDef():
                self._class(node, scope)
            case ast.For() | ast.AsyncFor():
                self.expr(node.iter, scope)
                self._bind(node.target, None, scope)
                self._branches(scope, node.body, node.orelse)
            case ast.While() | ast.If():
                self.expr(node.test, scope)
                self._branches(scope, node.body, node.orelse)
            case ast.With() | ast.AsyncWith():
                for item in node.items:
                    self.expr(item.context_expr, scope)
                    if item.optional_vars:
                        # __enter__ may return anything, so the bound name stays unknown.
                        self._bind(item.optional_vars, None, scope)
                self.block(node.body, scope)
            case ast.Try() | ast.TryStar():
                self._try(node, scope)
            case ast.Match():
                self.expr(node.subject, scope)
                self._branches(scope, *[case.body for case in node.cases])
            case ast.Delete():
                for target in node.targets:
                    self._bind(target, None, scope)
            case _:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.expr):
                        self.expr(child, scope)

    def _branches(self, scope: Scope, *bodies: list[ast.stmt]) -> None:
        """Run each branch on a copy, then keep only what every branch agrees on."""
        results = []
        for body in bodies:
            branch = dict(scope)
            self.block(body, branch)
            results.append(branch)
        for name in {n for r in results for n in r}:
            values = [r.get(name) for r in results]
            scope[name] = values[0] if all(v == values[0] for v in values) else None

    def _try(self, node: ast.Try | ast.TryStar, scope: Scope) -> None:
        guards = {
            n.id for h in node.handlers if h.type for n in ast.walk(h.type)
            if isinstance(n, ast.Name)
        }  # fmt: skip
        guarded = any(h.type is None for h in node.handlers) or guards & {
            "ImportError", "ModuleNotFoundError", "AttributeError", "Exception", "TypeError",
        }  # fmt: skip
        before = len(self.findings)
        body = dict(scope)
        self.block(node.body, body)
        if guarded:  # code that expects the failure, such as a version fallback, is fine
            del self.findings[before:]
        branches = [body]
        for handler in node.handlers:
            branch = dict(scope)
            self.block(handler.body, branch)
            branches.append(branch)
        for name in {n for b in branches for n in b}:
            values = [b.get(name) for b in branches]
            scope[name] = values[0] if all(v == values[0] for v in values) else None
        self.block(node.orelse, scope)
        self.block(node.finalbody, scope)

    def _bind(self, target: ast.expr, value: Ref | None, scope: Scope) -> None:
        match target:
            case ast.Name():
                scope[target.id] = value
            case ast.Tuple() | ast.List():
                for element in target.elts:
                    self._bind(element, None, scope)
            case ast.Starred():
                self._bind(target.value, None, scope)
            case ast.Attribute() | ast.Subscript():
                # Setting an attribute is allowed to create it; only check what it hangs from.
                self.expr(target.value, scope)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, scope: Scope) -> None:
        for expr in [*node.decorator_list, *node.args.defaults]:
            self.expr(expr, scope)
        for default in node.args.kw_defaults:
            if default:
                self.expr(default, scope)
        inner = dict(scope)
        args = node.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
            if arg is None:
                continue
            declared = self.expr(arg.annotation, scope) if arg.annotation else None
            plain = arg not in (args.vararg, args.kwarg)
            is_class = declared is not None and declared.obj.kind is Kind.CLASS
            inner[arg.arg] = _instance(declared) if declared and is_class and plain else None
        if node.returns:
            self.expr(node.returns, scope)
        self.block(node.body, inner)
        scope[node.name] = None

    def _class(self, node: ast.ClassDef, scope: Scope) -> None:
        for decorator in node.decorator_list:
            self.expr(decorator, scope)
        bases = [self.expr(base, scope) for base in node.bases]
        for keyword in node.keywords:
            self.expr(keyword.value, scope)
        self.block(node.body, dict(scope))
        base = bases[0] if len(bases) == 1 else None
        if base is None or base.obj.kind is not Kind.CLASS or node.decorator_list:
            scope[node.name] = None
            return
        own = {n.name for n in ast.walk(node) if isinstance(n, ast.FunctionDef | ast.ClassDef)}
        own |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        own |= {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
        scope[node.name] = Ref(
            base.store, base.obj, own=frozenset(own) | base.own, local_class=True
        )

    # -- imports -----------------------------------------------------------------------------

    def _import(self, node: ast.Import, scope: Scope) -> None:
        for alias in node.names:
            head = alias.name.split(".")[0]
            found = self._module(node, alias.name)
            root = self._module(node, head) if "." in alias.name and not alias.asname else found
            scope[alias.asname or head] = root

    def _import_from(self, node: ast.ImportFrom, scope: Scope) -> None:
        module = self._module(node, node.module) if node.module and not node.level else None
        for alias in node.names:
            if alias.name == "*":
                continue
            value = None
            if module:
                found = module.store.member(module.obj, alias.name)
                value = self._judge(node, found, module, f"{node.module}.{alias.name}")
            scope[alias.asname or alias.name] = value

    def _module(self, node: ast.stmt, dotted: str) -> Ref | None:
        head = dotted.split(".")[0]
        store = self.roots.get(head)
        if store is None:
            if head not in sys.stdlib_module_names:
                self.unverified.add(f"{head} (no pinned version given)")
            return None
        found = store.lookup(dotted)
        if found.verdict is Verdict.EXISTS and found.obj:
            self.checked += 1
            return Ref(store, found.obj)
        parent = Ref(store, found.parent) if found.parent else None
        return self._judge(node, found, parent, dotted) if parent else None

    # -- expressions -------------------------------------------------------------------------

    def expr(self, node: ast.expr, scope: Scope) -> Ref | None:
        match node:
            case ast.Name():
                return scope.get(node.id)
            case ast.Attribute():
                return self._attribute(node, scope, called=False)
            case ast.Call():
                return self._call(node, scope)
            case ast.Await():
                self.expr(node.value, scope)
                return None
            case ast.NamedExpr():
                value = self.expr(node.value, scope)
                self._bind(node.target, value, scope)
                return value
            case ast.Lambda():
                inner = dict(scope)
                for arg in ast.walk(node.args):
                    if isinstance(arg, ast.arg):
                        inner[arg.arg] = None
                self.expr(node.body, inner)
                return None
            case ast.ListComp() | ast.SetComp() | ast.GeneratorExp() | ast.DictComp():
                inner = dict(scope)
                for generator in node.generators:
                    self.expr(generator.iter, inner)
                    self._bind(generator.target, None, inner)
                    for condition in generator.ifs:
                        self.expr(condition, inner)
                parts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
                for part in parts:
                    self.expr(part, inner)
                return None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self.expr(child, scope)
        return None

    def _attribute(self, node: ast.Attribute, scope: Scope, *, called: bool) -> Ref | None:
        owner = self.expr(node.value, scope)
        if owner is None or node.attr in owner.own:
            return None
        found = owner.store.member(owner.obj, node.attr, on_instance=owner.instance)
        return self._judge(node, found, owner, _label(owner, node.attr), called=called)

    def _call(self, node: ast.Call, scope: Scope) -> Ref | None:
        if isinstance(node.func, ast.Attribute):
            target = self._attribute(node.func, scope, called=True)
            owner = self.expr_quiet(node.func.value, scope)
        else:
            target, owner = self.expr(node.func, scope), None
        for arg in node.args:
            self.expr(arg, scope)
        for keyword in node.keywords:
            self.expr(keyword.value, scope)
        if target is None:
            return None
        obj = target.obj
        if obj.kind is Kind.CLASS and not target.instance:
            if not target.local_class:
                self._arguments(node, target, bound=True)
            return _instance(target)
        if obj.kind is not Kind.FUNCTION:
            return None
        if obj.binding == "property":
            return None
        bound = obj.binding == "class" or (
            obj.binding == "instance" and owner is not None and owner.instance
        )
        self._arguments(node, target, bound=bound)
        return self._result(target, owner)

    def expr_quiet(self, node: ast.expr, scope: Scope) -> Ref | None:
        """Evaluate again without recording findings or counts twice."""
        before, checked = len(self.findings), self.checked
        value = self.expr(node, scope)
        del self.findings[before:]
        self.checked = checked
        return value

    @staticmethod
    def _result(target: Ref, owner: Ref | None) -> Ref | None:
        result = target.obj.result
        if result is None:
            return None
        if result == "Self":
            return _instance(owner) if owner else None
        found = target.store.get(result)
        return Ref(target.store, found, instance=True) if found else None

    # -- judging -----------------------------------------------------------------------------

    def _judge(
        self, node: ast.stmt | ast.expr, found: Lookup, owner: Ref, label: str,
        *, called: bool = False,
    ) -> Ref | None:  # fmt: skip
        store = owner.store
        package = f"{store.name}=={store.version}"
        if found.verdict is Verdict.EXISTS:
            self.checked += 1
            obj = found.obj
            if obj is None:
                return None
            if obj.deprecated:
                self._report(
                    node, Severity.WARNING, "deprecated",
                    f"{label} is deprecated in {package}: {obj.deprecated}", package,
                )  # fmt: skip
            if obj.kind is Kind.ATTRIBUTE:
                held = store.get(obj.result) if obj.result and obj.result != "Self" else None
                return Ref(store, held, instance=True) if held else None
            return Ref(store, obj)
        is_module = owner.obj.kind is Kind.MODULE
        lazily = found.reason == "module defines __getattr__"
        by_instance = called and found.reason in (
            "class defines __getattr__", "class is changed after it is defined",
        )  # fmt: skip
        if found.verdict is Verdict.MISSING:
            self.checked += 1
            self._report(
                node, Severity.ERROR, "missing-name",
                f"{label} does not exist in {package}", package,
                self._suggest(store, owner.obj, found.missing),
            )  # fmt: skip
        elif (is_module and lazily) or by_instance:
            self.checked += 1
            self._report(
                node, Severity.WARNING, "probably-missing",
                f"{label} is not defined in {package}. The {found.reason}, so it may still "
                "resolve at runtime, but this is how libraries report removed names", package,
                self._suggest(store, owner.obj, found.missing),
            )  # fmt: skip
        else:
            self.unverified.add(label)
        return None

    def _arguments(self, node: ast.Call, target: Ref, *, bound: bool) -> None:
        params = target.obj.params
        if params is None:
            return
        self.checked += 1
        store = target.store
        package = f"{store.name}=={store.version}"
        path = target.obj.public_path or target.obj.id
        if bound:
            params = params[1:]
        problem = argument_problem(node, params)
        if problem:
            name, message = problem
            names = [p.name for p in params if not p.kind.startswith(("variadic", "positional-"))]
            self._report(
                node, Severity.ERROR, "bad-argument", f"{path} {message} in {package}", package,
                difflib.get_close_matches(name, names, 3, 0.6) if name else [],
            )  # fmt: skip

    def _suggest(self, store: PackageStore, parent: ApiObject, name: str) -> list[str]:
        names = [n for n in store.member_names(parent.id) if not n.startswith("_")]
        close = difflib.get_close_matches(name, names, 3, 0.7)
        prefix = parent.public_path or parent.id
        return [f"{prefix}.{n}" for n in close]

    def _report(
        self, node: ast.stmt | ast.expr, severity: Severity, code: str, message: str,
        package: str, suggestions: list[str] | None = None,
    ) -> None:  # fmt: skip
        line = getattr(node, "end_lineno", None) if isinstance(node, ast.Attribute) else None
        self.findings.append(
            Finding(line or node.lineno, node.col_offset, severity, code, message, package,
                    suggestions or [])
        )  # fmt: skip


def argument_problem(node: ast.Call, params: list[Param]) -> tuple[str, str] | None:
    """The first way this call cannot match the signature, as (argument name, message)."""
    keywords = [k.arg for k in node.keywords]
    kinds = {p.kind for p in params}
    named = {p.name for p in params if p.kind in ("positional or keyword", "keyword-only")}
    if "variadic keyword" not in kinds:
        for keyword in keywords:
            if keyword is not None and keyword not in named:
                return keyword, f"has no argument '{keyword}'"
    if any(isinstance(a, ast.Starred) for a in node.args) or None in keywords:
        return None
    positional = [p for p in params if p.kind in ("positional-only", "positional or keyword")]
    if "variadic positional" not in kinds and len(node.args) > len(positional):
        return "", f"takes at most {len(positional)} positional arguments, not {len(node.args)}"
    given = {p.name for p in positional[: len(node.args)]} | set(keywords)
    for param in params:
        if param.required and not param.kind.startswith("variadic") and param.name not in given:
            return "", f"needs the argument '{param.name}'"
    return None


def _instance(ref: Ref) -> Ref:
    return Ref(ref.store, ref.obj, instance=True, own=ref.own, local_class=ref.local_class)


def _label(owner: Ref, name: str) -> str:
    return f"{owner.obj.public_path or owner.obj.id}.{name}"


def iter_errors(report: Report) -> Iterator[Finding]:
    return (f for f in report.findings if f.severity is Severity.ERROR)
