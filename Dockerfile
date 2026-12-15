FROM ghcr.io/astral-sh/uv:0.11.30 AS uv
FROM python:3.12-slim AS builder

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CONFIG=1
WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# Lock the build backend AND its transitive dependencies in a separate group.
# No isolated build may silently resolve newer tools. The second sync removes
# build tools; the current project's wheel is installed without re-resolving deps.
RUN uv sync --locked --only-group build --no-install-project && \
    uv build --no-build-isolation --offline --wheel --python /app/.venv/bin/python --out-dir /dist && \
    uv sync --locked --no-default-groups --no-dev --no-install-project && \
    uv pip install --python /app/.venv/bin/python --no-deps --offline /dist/*.whl

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv

# Config is mounted read-only at /etc/qatlas-search/config.yaml.
RUN useradd --create-home --uid 10001 qatlas
USER qatlas

EXPOSE 8600
CMD ["uvicorn", "qatlas_search.service.app:app", "--host", "0.0.0.0", "--port", "8600"]
