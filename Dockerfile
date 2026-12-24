FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RESEARCH_IN_HOST=0.0.0.0 \
    RESEARCH_IN_PORT=8080 \
    RESEARCH_IN_DB_PATH=/data/research.sqlite3 \
    LIVE=false \
    READ_ONLY_EXTERNAL=true

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /app /data && \
    chown -R 10001:10001 /app /data

WORKDIR /app
COPY --chown=10001:10001 services/__init__.py ./services/__init__.py
COPY --chown=10001:10001 services/research_api ./services/research_api

USER 10001:10001
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).read()"

CMD ["python3", "-m", "services.research_api"]
