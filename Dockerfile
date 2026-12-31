FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "git+https://github.com/srijeetcoder/odin.build.git"
COPY ai.odin* start.py ./
RUN mkdir -p /data/.odin
ENV ODIN_ENV=production ODIN_TOPIC=offline-exam-doubt-solver ODIN_MODEL="Qwen3 4B" ODIN_HOME=/data/.odin ODIN_NO_MODEL_FALLBACK=1 PYTHONUNBUFFERED=1
EXPOSE 8765
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT:-8765}/health" || exit 1
CMD ["python", "start.py"]
