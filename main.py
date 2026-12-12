"""Root entrypoint for zero-config deployments (Vercel FastAPI detection).

The application itself lives in cafe_os.main; this module simply re-exports
it so platform framework detection finds `app` at the project root.
"""

from cafe_os.main import app

__all__ = ["app"]
