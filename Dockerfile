FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN uv venv /venv && uv pip install --python /venv --no-cache ".[api,mcp]"

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 app && mkdir /cache && chown app /cache
COPY --from=build /venv /venv
ENV PATH=/venv/bin:$PATH PINPROOF_CACHE=/cache PYTHONUNBUFFERED=1
USER app
VOLUME /cache
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz')"]
CMD ["pinproof", "serve", "--host", "0.0.0.0"]
