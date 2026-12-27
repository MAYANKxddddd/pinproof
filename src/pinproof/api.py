"""HTTP API and demo page."""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from importlib.resources import files
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from pydantic import BaseModel, Field

from pinproof import __version__
from pinproof.errors import PackageNotFound, PinproofError
from pinproof.service import Service

Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")]
Version = Annotated[str, Field(pattern=r"^[0-9][A-Za-z0-9.!+_-]{0,49}$")]


class CheckRequest(BaseModel):
    code: str = Field(max_length=100_000)
    requirements: str = Field(max_length=500_000)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    package: Name
    version: Version
    limit: int = Field(5, ge=1, le=20)


class CompareRequest(BaseModel):
    package: Name
    old: Version
    new: Version
    prefix: str = Field("", max_length=200)


class RateLimiter:
    """Token bucket per client. In-process, so run one worker or put a shared limiter in front."""

    def __init__(self, per_minute: int, max_clients: int = 10_000) -> None:
        self.rate, self.max_clients = per_minute, max_clients
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, client: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            tokens, last = self._buckets.pop(client, (float(self.rate), now))
            tokens = min(self.rate, tokens + (now - last) * self.rate / 60)
            allowed = tokens >= 1
            self._buckets[client] = (tokens - 1 if allowed else tokens, now)
            while len(self._buckets) > self.max_clients:
                self._buckets.popitem(last=False)
        return allowed


def create_app(service: Service | None = None) -> FastAPI:
    svc = service or Service()
    api_key = os.environ.get("PINPROOF_API_KEY", "")
    limiter = RateLimiter(int(os.environ.get("PINPROOF_RATE_PER_MINUTE", "60")))
    registry = CollectorRegistry()
    requests = Counter(
        "pinproof_requests_total", "Requests", ["route", "status"], registry=registry
    )
    seconds = Histogram("pinproof_request_seconds", "Latency", ["route"], registry=registry)
    findings = Counter("pinproof_findings_total", "Findings", ["code"], registry=registry)

    def guard(request: Request, x_api_key: Annotated[str, Header()] = "") -> None:
        if api_key and not secrets.compare_digest(x_api_key.encode(), api_key.encode()):
            raise HTTPException(401, "Missing or wrong X-API-Key")
        if not limiter.allow(request.client.host if request.client else "unknown"):
            raise HTTPException(429, "Too many requests", {"Retry-After": "10"})

    app = FastAPI(title="Pinproof", version=__version__)

    @app.middleware("http")
    async def measure(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        start = time.perf_counter()
        response = await call_next(request)
        route = request.scope.get("route")
        label = getattr(route, "path", "unmatched")  # raw paths would grow without limit
        requests.labels(label, str(response.status_code)).inc()
        seconds.labels(label).observe(time.perf_counter() - start)
        return response

    @app.exception_handler(PinproofError)
    async def expected(_: Request, exc: PinproofError) -> JSONResponse:
        status = 404 if isinstance(exc, PackageNotFound) else 422
        return JSONResponse({"detail": str(exc)}, status)

    # Sync handlers run in FastAPI's thread pool, so indexing never blocks the event loop.
    @app.post("/v1/check", dependencies=[Depends(guard)])
    def check(body: CheckRequest) -> dict[str, Any]:
        report = svc.check(body.code, body.requirements)
        for item in report["findings"]:
            findings.labels(item["code"]).inc()
        return report

    @app.post("/v1/search", dependencies=[Depends(guard)])
    def search(body: SearchRequest) -> dict[str, Any]:
        return svc.search(body.query, body.package, body.version, body.limit)

    @app.post("/v1/compare", dependencies=[Depends(guard)])
    def compare(body: CompareRequest) -> dict[str, Any]:
        return svc.compare(body.package, body.old, body.new, body.prefix)

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/", response_class=HTMLResponse)
    def home() -> str:
        return files("pinproof").joinpath("index.html").read_text(encoding="utf-8")

    return app
