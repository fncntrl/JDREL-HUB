FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=production \
    APP_DATA_DIR=/data \
    APP_STORAGE_DIR=/storage
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Executa sem privilégios de root.
RUN useradd --system --uid 10001 --no-create-home appuser \
    && mkdir -p /data /storage \
    && chown -R appuser:appuser /data /storage
USER appuser
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/api/health', timeout=4)" || exit 1
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000}"]
