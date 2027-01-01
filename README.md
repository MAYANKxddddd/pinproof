# Pinproof

[![ci](https://github.com/MAYANKxddddd/pinproof/actions/workflows/ci.yml/badge.svg)](https://github.com/MAYANKxddddd/pinproof/actions/workflows/ci.yml)

AI assistants often write Python for the wrong version of a library. They call functions that were
removed, or arguments that were renamed. Pinproof reads your pinned `requirements.txt`, gets those
exact releases from PyPI, and tells you what in the code does not exist there. It also gives coding
agents version-correct docs over MCP.

On 8 libraries it had never seen, it was right 95.8% of the time when it said "missing", and it found 91.6% of the
missing names.

![The web page finding a removed pandas argument](docs/check.png)

```console
$ pinproof check app.py -r requirements.txt
```

Packages are parsed, never installed, imported or run. So is your code.

## Results

**Does it tell the truth?** I compared its answers with the real installed packages: for thousands
of names and arguments, does the import or the signature agree?

| | Probes | When it says "missing", it is right | Missing names it finds | Answers "unknown" |
|---|---|---|---|---|
| 6 packages used while building | 40,314 | 99.4% | 65.5% | 28.3% |
| 8 packages never looked at, first run | 34,656 | 95.8% | 91.6% | 10.8% |
| The same 8 after fixing one bug that run exposed | 34,656 | 99.1% | 91.6% | 11.4% |

Each package was tested at an old and a new version. For arguments that do not exist, the first
held-out run had 100% precision and 97.8% recall. The third row is no longer a blind test. CI fails
if precision on a quick subset drops below 99%.

**Does the search find the right function?** 56 plain-English questions with a known answer; 28 of
them were kept aside while tuning.

| Held-out questions | Recall@1 | Recall@5 | MRR@10 |
|---|---|---|---|
| Full-text search over docstrings | 21% | 46% | 0.32 |
| Pinproof, keywords | 36% | 57% | 0.45 |
| Pinproof, keywords and embeddings | 39% | 61% | 0.47 |

With 28 questions, the gain from embeddings is one question, so they are optional and off by default.

**Does it help a model write working code?** The larger one, yes. Two models wrote code for 18
version-sensitive tasks, and each answer was run against the real pinned package.

| Tasks passed, of 18 | `qwen2.5-coder:3b` | `qwen2.5-coder:7b` |
|---|---|---|
| Model alone | 11 | 13 |
| With docs in the prompt | 8 | 13 |
| With the checker and up to two repairs | 11 | **15** |
| With docs, checker and repairs | 8 | **15** |

With the checker, the 7B model fixed its use of arguments that scikit-learn had removed. The 3B model
got the same messages but could not act on them, and docs in the prompt made it worse. This is a small
test, and two tasks is a small gain.

Full tables are in [evals/results](evals/results).

## Use it

```console
$ pip install "pinproof[api,mcp] @ git+https://github.com/MAYANKxddddd/pinproof"
$ pinproof check app.py -r requirements.txt       # exit code 1 if something is missing
$ pinproof diff pydantic 1.10.21 2.10.6           # what changed between two versions
$ pinproof search pandas==2.2.3 "join two tables on a key"
$ pinproof serve                                  # web page and HTTP API on port 8000
```

For Cursor, Claude Code and other MCP clients:

```json
{"mcpServers": {"pinproof": {"command": "pinproof", "args": ["mcp"]}}}
```

The tools are `check_code`, `search_docs`, `get_symbol` and `compare_versions`. All are read-only.

`pinproof write "task"` runs the full loop: find docs, let a model write code, check it, and send the
errors back for repair. It works with any OpenAI-compatible server. Set `PINPROOF_LLM_BASE_URL`,
`PINPROOF_LLM_MODEL` and, if needed, `PINPROOF_LLM_API_KEY`.

With Docker: `docker build -t pinproof . && docker run -p 8000:8000 pinproof`. Set `PINPROOF_API_KEY`
before you expose it. `/metrics` serves Prometheus metrics.

## How it works

```mermaid
flowchart LR
  P[PyPI wheel] --> I[Static index: names, signatures, docs] --> S[(SQLite)]
  R[requirements.txt] --> C
  S --> C[Checker]
  S --> Q[Search]
  C --> M[MCP, HTTP, CLI]
  Q --> M
  C <--> W[Write and repair loop]
```

- **Three answers, not two.** Python can create names at run time. When a module or class does that,
  the answer is "unknown" and no error is raised. A false alarm would make an agent break good code.
- **Static on purpose.** Importing a package to inspect it would run its code and need its
  dependencies. Parsing the wheel avoids both, at the cost of the "unknown" answers.
- **SQLite for keywords and vectors.** One version of one library is a few thousand entries, so a
  separate vector database would add a service and no speed.

## Limits

- It checks names and arguments, not types or behaviour. Code that passes can still be wrong.
- C extensions without type stubs are mostly "unknown". NumPy is the worst case at 74%.
- It follows simple variables such as `df = pd.DataFrame()`, not values passed between functions.
- Only packages with a wheel on PyPI work.

[Context7](https://github.com/upstash/context7) also gives agents library docs. Pinproof adds the
check afterwards, against the release itself.

## Development

```console
$ uv venv && uv pip install -e ".[dev]"
$ pytest -q
$ python evals/static_vs_runtime.py quick --min-precision 99
```
