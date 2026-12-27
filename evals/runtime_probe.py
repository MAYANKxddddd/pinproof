"""Runs inside a virtualenv that has the real package installed. Prints what really exists.

usage: python runtime_probe.py names IMPORT_NAME      -> JSON {path: [kwarg names] or null}
       python runtime_probe.py check < paths.json     -> JSON {path: truth}
"""

import importlib
import inspect
import json
import os
import pkgutil
import sys
import warnings

os.environ.setdefault("OPENAI_API_KEY", "unused")  # openai builds a client when inspected
warnings.simplefilter("ignore")
SKIP = {"tests", "testing", "test", "conftest", "setup", "cli"}


def signature(obj):
    try:
        params = inspect.signature(obj).parameters.values()
    except (TypeError, ValueError):
        return None
    if any(p.kind is p.VAR_KEYWORD for p in params):
        return "any"
    return [p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]


def names(root):
    top = importlib.import_module(root)
    modules = {root: top}
    for info in pkgutil.iter_modules(getattr(top, "__path__", []), f"{root}."):
        leaf = info.name.rsplit(".", 1)[-1]
        if leaf.startswith("_") or leaf in SKIP:
            continue
        try:
            modules[info.name] = importlib.import_module(info.name)
        except BaseException:  # optional dependencies, platform-only modules
            continue
    out = {}
    for path, module in modules.items():
        for name in dir(module):
            if name.startswith("_") or not name.isidentifier():
                continue
            try:  # some libraries raise from __getattr__ or build clients on access
                value = getattr(module, name)
                owner = getattr(value, "__module__", None) or ""
            except Exception:
                continue
            if inspect.ismodule(value) or not str(owner).startswith(root):
                continue
            out[f"{path}.{name}"] = signature(value) if callable(value) else None
            if inspect.isclass(value):
                for attr in dir(value):
                    if not attr.startswith("_"):
                        try:
                            member = inspect.getattr_static(value, attr)
                        except AttributeError:
                            member = None
                        is_function = inspect.isfunction(member)
                        out[f"{path}.{name}.{attr}"] = signature(member) if is_function else None
    return out


def exists(path):
    parts = path.split(".")
    for cut in range(len(parts), 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:cut]))
        except BaseException:
            continue
        for name in parts[cut:]:
            try:
                obj = getattr(obj, name)
            except BaseException:
                return False
        return True
    return False


if __name__ == "__main__":
    if sys.argv[1] == "names":
        print(json.dumps(names(sys.argv[2])))
    else:
        print(json.dumps({p: exists(p) for p in json.load(sys.stdin)}))
