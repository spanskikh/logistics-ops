FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    LOGISTICS_OPS_AUDIT_DB=/app/data/logistics_audit.duckdb \
    OLLAMA_URL=http://host.docker.internal:11434

WORKDIR /app

COPY pyproject.toml README.md CHANGELOG.md ./
COPY src/ ./src/
COPY docs/ ./docs/
COPY scripts/ ./scripts/

RUN pip install --no-cache-dir . \
    && useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/data /app/logs \
    && chown -R appuser:appuser /app

USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import logistics_ops; print(logistics_ops.__version__)"

CMD ["python", "-m", "logistics_ops.mcp_server"]
