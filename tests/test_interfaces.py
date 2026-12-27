import json

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from pinproof import cli
from pinproof.agent import Agent, extract_code
from pinproof.api import RateLimiter, create_app
from pinproof.mcp_server import build_server

BAD = "from shop import Cart\nCart('a').old_total()"
GOOD = "from shop import Cart\nCart('a').total()"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_mcp_tools(service):
    async with Client(build_server(service)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {"check_code", "search_docs", "get_symbol", "compare_versions"}
        assert all(t.annotations.read_only_hint for t in tools.values())
        result = await client.call_tool("check_code", {"code": BAD, "requirements": "shop==2.0"})
        assert result.structured_content["ok"] is False
        # Expected failures come back as data, so the model can react to them.
        missing = {"path": "x", "package": "nope", "version": "1"}
        result = await client.call_tool("get_symbol", missing)
        assert "not on PyPI" in result.structured_content["error"]


def test_http_api(service):
    http = TestClient(create_app(service))
    answer = http.post("/v1/check", json={"code": BAD, "requirements": "shop==2.0"})
    assert answer.json()["findings"][0]["code"] == "missing-name"
    search = {"query": "cart", "package": "shop", "version": "3.0"}
    assert http.post("/v1/search", json=search).status_code == 404
    assert http.post("/v1/search", json=search | {"package": "../x"}).status_code == 422
    assert http.post("/v1/check", json={"code": "", "requirements": ""}).status_code == 422
    assert 'pinproof_findings_total{code="missing-name"} 1.0' in http.get("/metrics").text
    assert "<title>Pinproof</title>" in http.get("/").text


def test_api_key(service, monkeypatch):
    monkeypatch.setenv("PINPROOF_API_KEY", "right")
    http = TestClient(create_app(service))
    body = {"code": GOOD, "requirements": "shop==2.0"}
    assert http.post("/v1/check", json=body).status_code == 401
    assert http.post("/v1/check", json=body, headers={"X-API-Key": "right"}).status_code == 200


def test_rate_limiter_refills_and_stays_bounded():
    limiter = RateLimiter(per_minute=2, max_clients=3)
    assert [limiter.allow("a", now=0) for _ in range(3)] == [True, True, False]
    assert limiter.allow("a", now=30)
    for i in range(10):
        limiter.allow(str(i), now=30)
    assert len(limiter._buckets) == 3


class Script:
    """Stands in for the model: replays fixed replies and keeps what it was sent."""

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def complete(self, messages):
        self.seen.append(messages)
        return self.replies.pop(0)


def test_agent_repairs_from_checker_feedback(service):
    model = Script(f"```python\n{BAD}\n```", f"Sure!\n```python\n{GOOD}\n```")
    result = Agent(model, service).run("total a cart", "shop==2.0")
    assert (result.code, result.passed_check, result.rounds) == (GOOD, True, 2)
    assert "shop.Cart.old_total does not exist in shop==2.0" in model.seen[1][-1]["content"]
    assert "shop.Cart" in model.seen[0][1]["content"]


def test_agent_stops_after_its_budget(service):
    model = Script(*[BAD] * 3)
    result = Agent(model, service, max_repairs=2).run("x", "shop==2.0")
    assert not result.passed_check
    assert not model.replies


def test_extract_code_takes_the_longest_block():
    assert extract_code("```\nx\n```\ntext\n```python\nlonger = 1\n```") == "longer = 1"
    assert extract_code("just = 1") == "just = 1"


def test_cli_exit_codes(service, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Service", lambda **_: service)
    pins, good, bad = tmp_path / "r.txt", tmp_path / "good.py", tmp_path / "bad.py"
    pins.write_text("shop==2.0")
    good.write_text(GOOD)
    bad.write_text(BAD)
    assert cli.main(["check", str(good), "-r", str(pins)]) == 0
    assert cli.main(["check", str(bad), "-r", str(pins)]) == 1
    assert "bad.py:2:0: error: shop.Cart.old_total does not exist" in capsys.readouterr().out
    assert cli.main(["check", str(good), "-r", str(tmp_path / "none.txt")]) == 2
    capsys.readouterr()
    assert cli.main(["diff", "shop", "1.0", "2.0"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["removed"] == 1
