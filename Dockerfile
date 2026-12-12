FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY cafe_os/ ./cafe_os/
RUN pip install --no-cache-dir . && useradd --create-home appuser && chown -R appuser:appuser /app
USER appuser
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8000'), timeout=4)"
CMD ["sh", "-c", "uvicorn cafe_os.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
