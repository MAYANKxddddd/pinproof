"""How often is the static index right about what exists at runtime?

For two releases of each package, the real packages are installed and imported in separate
virtualenvs. Every public name found in either release is a probe, so names removed or added
between the two are natural negatives. The index never sees the runtime answers.

usage: python evals/static_vs_runtime.py dev|heldout|quick [--min-precision 99]
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from pinproof.model import Verdict
from pinproof.store import Library

HERE = Path(__file__).parent
ENVS = Path.home() / ".cache" / "pinproof-evals"
PROBE = HERE / "runtime_probe.py"
MAX_PROBES = 4000
SEED = 7

# (distribution, import name, old, new, extra requirements)
SETS = {
    "dev": [
        ("pydantic", "pydantic", "1.10.21", "2.10.6", []),
        ("pandas", "pandas", "1.5.3", "2.2.3", ["numpy<2"]),
        ("numpy", "numpy", "1.26.4", "2.1.3", []),
        ("sqlalchemy", "sqlalchemy", "1.4.54", "2.0.36", []),
        ("openai", "openai", "0.28.1", "1.58.1", ["httpx<0.28"]),
        ("click", "click", "7.1.2", "8.1.8", []),
    ],
    # Chosen before the indexer was finished and not looked at while fixing it.
    "heldout": [
        ("scikit-learn", "sklearn", "1.2.2", "1.6.1", ["numpy<2"]),
        ("marshmallow", "marshmallow", "3.13.0", "4.0.0", []),
        ("networkx", "networkx", "2.8.8", "3.4.2", ["numpy<2"]),
        ("httpx", "httpx", "0.18.2", "0.28.1", []),
        ("flask", "flask", "2.2.5", "3.1.0", ["werkzeug<3.2"]),
        ("redis", "redis", "3.5.3", "5.2.1", []),
        ("matplotlib", "matplotlib", "3.6.3", "3.10.0", ["numpy<2"]),
        ("tenacity", "tenacity", "6.3.1", "9.0.0", ["six"]),
    ],
    # A fast subset that runs on every push and fails the build when precision drops.
    "quick": [
        ("click", "click", "7.1.2", "8.1.8", []),
        ("marshmallow", "marshmallow", "3.13.0", "4.0.0", []),
        ("pydantic", "pydantic", "1.10.21", "2.10.6", []),
    ],
}


def python_for(name: str, version: str, extra: list[str]) -> Path:
    folder = ENVS / f"{name}-{version}"
    python = folder / "bin" / "python"
    if not (folder / "ready").exists():
        subprocess.run(["uv", "venv", "-q", "--clear", "-p", "3.11", folder], check=True)
        subprocess.run(
            ["uv", "pip", "install", "-q", "--only-binary", ":all:", "-p", python,
             f"{name}=={version}", *extra],
            check=True,
        )  # fmt: skip
        (folder / "ready").touch()
    return python


def probe(python: Path, *args: str, stdin: str = "") -> dict:
    done = subprocess.run(
        [python, PROBE, *args], input=stdin, capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout.splitlines()[-1])


def evaluate(row: tuple) -> tuple[dict[str, int], list[str]]:
    library, errors = Library(), []
    name, root, old, new, extra = row
    pythons = {v: python_for(name, v, extra) for v in (old, new)}
    found = {v: probe(p, "names", root) for v, p in pythons.items()}
    paths = sorted({*found[old], *found[new]})
    if len(paths) > MAX_PROBES:
        paths = sorted(random.Random(SEED).sample(paths, MAX_PROBES))
    counts = dict.fromkeys(
        ["exists_ok", "exists_wrong", "missing_ok", "missing_wrong", "unknown_exists",
         "unknown_missing", "arg_ok", "arg_false_alarm", "arg_missed", "arg_caught",
         "arg_unknown"], 0,
    )  # fmt: skip
    for version, other in ((old, new), (new, old)):
        truth = probe(pythons[version], "check", stdin=json.dumps(paths))
        store = library.open(name, version)
        for path in paths:
            result = store.lookup(path)
            real = truth[path]
            if result.verdict is Verdict.UNKNOWN:
                counts["unknown_exists" if real else "unknown_missing"] += 1
            else:
                says = result.verdict is Verdict.EXISTS
                right = says == real
                counts[f"{result.verdict.value}_{'ok' if right else 'wrong'}"] += 1
                if not right:
                    errors.append(f"{name}=={version} {path}: said {result.verdict}, really {real}")
            here, there = found[version].get(path), found[other].get(path)
            if not isinstance(here, list) and here != "any":
                continue
            wanted = {*(here if isinstance(here, list) else []),
                      *(there if isinstance(there, list) else [])} - {"self"}  # fmt: skip
            params = result.obj.params if result.obj else None
            for keyword in sorted(wanted):
                if params is None:
                    counts["arg_unknown"] += 1
                    continue
                accepts = here == "any" or keyword in here
                kinds = {p.kind for p in params}
                ok = "variadic keyword" in kinds or keyword in {
                    p.name for p in params if p.kind in ("positional or keyword", "keyword-only")
                }
                key = {(True, True): "arg_ok", (True, False): "arg_false_alarm",
                       (False, True): "arg_missed", (False, False): "arg_caught"}  # fmt: skip
                counts[key[accepts, ok]] += 1
                if accepts != ok:
                    errors.append(f"{name}=={version} {path}({keyword}=): said {ok}, {accepts}")
    return counts, errors


def percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def line(label: str, c: dict[str, int]) -> str:
    really_missing = c["missing_ok"] + c["exists_wrong"] + c["unknown_missing"]
    probes = sum(v for k, v in c.items() if not k.startswith("arg"))
    flagged = c["missing_ok"] + c["missing_wrong"]
    bad_args = c["arg_caught"] + c["arg_missed"]
    return (
        f"| {label} | {probes:,} | {really_missing:,} | {percent(c['missing_ok'], flagged)} | "
        f"{percent(c['missing_ok'], really_missing)} | "
        f"{percent(c['unknown_exists'] + c['unknown_missing'], probes)} | "
        f"{percent(c['arg_caught'], c['arg_caught'] + c['arg_false_alarm'])} | "
        f"{percent(c['arg_caught'], bad_args)} |"
    )


def main() -> None:
    chosen = sys.argv[1] if len(sys.argv) > 1 else "dev"
    errors, total = [], {}
    rows = [
        "| Package | Probes | Really missing | Precision (missing) | Recall (missing) | "
        "Says unknown | Precision (bad argument) | Recall (bad argument) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    with ProcessPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(evaluate, SETS[chosen]))
    for row, (counts, wrong) in zip(SETS[chosen], results, strict=True):
        errors += wrong
        total = {k: total.get(k, 0) + v for k, v in counts.items()}
        rows.append(line(f"{row[0]} {row[2]} / {row[3]}", counts))
        print(rows[-1], flush=True)
    rows.append(line("**All**", total))
    print(rows[-1])
    if "--min-precision" in sys.argv:
        floor = float(sys.argv[sys.argv.index("--min-precision") + 1])
        precision = 100 * total["missing_ok"] / (total["missing_ok"] + total["missing_wrong"])
        if precision < floor:
            raise SystemExit(f"precision {precision:.1f}% is below {floor}%")
        return
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / f"static_vs_runtime_{chosen}.md").write_text("\n".join(rows) + "\n")
    (out / f"static_vs_runtime_{chosen}.json").write_text(json.dumps(total, indent=2) + "\n")
    (ENVS / f"errors_{chosen}.txt").write_text("\n".join(errors) + "\n")


if __name__ == "__main__":
    main()
