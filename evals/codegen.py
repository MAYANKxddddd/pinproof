"""Does Pinproof help a model write code that runs on the pinned versions?

Every answer is executed against the real package in its own virtualenv and judged by assertions.
The same model at temperature 0 is tried four ways. Model-written code runs here, so use a
disposable machine such as a CI runner.

usage: python evals/codegen.py [--references]   # --references checks the tasks themselves
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pinproof.agent import Agent, OpenAICompatible
from pinproof.service import Service

HERE = Path(__file__).parent
ENVS = Path.home() / ".cache" / "pinproof-codegen"
ARMS = {
    "Model alone": {"use_docs": False, "max_repairs": 0},
    "+ docs": {"use_docs": True, "max_repairs": 0},
    "+ checker and repair": {"use_docs": False, "max_repairs": 2},
    "+ docs, checker and repair": {"use_docs": True, "max_repairs": 2},
}


class Remembering:
    """Setups share their first drafts, so identical prompts are only sent once."""

    def __init__(self, model: OpenAICompatible) -> None:
        self.model, self.memory = model, {}

    def complete(self, messages: list[dict[str, str]]) -> str:
        key = json.dumps(messages)
        if key not in self.memory:
            self.memory[key] = self.model.complete(messages)
        return self.memory[key]


def environment(pins: list[str]) -> Path:
    folder = ENVS / hashlib.sha256(" ".join(pins).encode()).hexdigest()[:12]
    python = folder / "bin" / "python"
    if not (folder / "ready").exists():
        subprocess.run(["uv", "venv", "-q", "--clear", "-p", "3.11", folder], check=True)
        subprocess.run(
            ["uv", "pip", "install", "-q", "--only-binary", ":all:", "-p", python, *pins],
            check=True,
        )
        (folder / "ready").touch()
    return python


def passes(task: dict, code: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as folder:
        script = Path(folder) / "answer.py"
        script.write_text(f"{code}\n\n{task['test']}\n")
        try:
            done = subprocess.run(
                [environment(task["pins"]), "-I", script], cwd=folder, capture_output=True,
                text=True, timeout=60, env={"HOME": folder, "PATH": "/usr/bin:/bin"},
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            return False, "timeout"
    return done.returncode == 0, (done.stderr.strip().splitlines() or [""])[-1][:200]


def main() -> None:
    tasks = json.loads((HERE / "tasks.json").read_text())
    pins = {tuple(t["pins"]): t["pins"] for t in tasks}
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(environment, pins.values()))
    if "--references" in sys.argv:
        bad = 0
        for task in tasks:
            ok, error = passes(task, task["reference"])
            bad += not ok
            print("ok  " if ok else "FAIL", task["id"], error)
        raise SystemExit(bad)

    model, service = OpenAICompatible(), Service()
    chat, records, table = Remembering(model), [], []
    for name, options in ARMS.items():
        agent = Agent(chat, service, **options)
        solved = 0
        for task in tasks:
            exact = "\n".join(p for p in task["pins"] if "==" in p)
            result = agent.run(task["task"], exact)
            ok, error = passes(task, result.code)
            solved += ok
            records.append(
                {"arm": name, "task": task["id"], "passed": ok, "error": error,
                 "rounds": result.rounds, "checker_ok": result.passed_check, "code": result.code}
            )  # fmt: skip
            print(name, task["id"], "pass" if ok else f"fail: {error}", flush=True)
        table.append(f"| {name} | {solved} / {len(tasks)} | {100 * solved / len(tasks):.0f}% |")
    slug = model.model.replace("/", "_").replace(":", "_")
    lines = [f"Model: `{model.model}`", "", "| Setup | Tasks passed | Rate |", "|---|---|---|"]
    out = HERE / "results"
    (out / f"codegen_{slug}.md").write_text("\n".join([*lines, *table]) + "\n")
    (out / f"codegen_{slug}.json").write_text(json.dumps(records, indent=1) + "\n")
    print("\n".join(table))


if __name__ == "__main__":
    main()
