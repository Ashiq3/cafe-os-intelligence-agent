FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY cafe_os/ ./cafe_os/
COPY tests/ ./tests/
RUN pip install -e ".[dev]"
CMD ["sh", "-c", "uvicorn cafe_os.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
