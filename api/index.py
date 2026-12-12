"""Vercel serverless entrypoint: expose the FastAPI app as a function."""

from cafe_os.main import app

__all__ = ["app"]
