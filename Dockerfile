FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

# Run as an unprivileged user; config is mounted read-only at
# /etc/qatlas-search/config.yaml (see deploy/docker-compose.example.yaml).
RUN useradd --create-home --uid 10001 qatlas
USER qatlas

EXPOSE 8600
CMD ["uvicorn", "qatlas_search.service.app:app", "--host", "0.0.0.0", "--port", "8600"]
