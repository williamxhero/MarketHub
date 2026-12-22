from __future__ import annotations

import os

from runtime_paths import configure_python_path


configure_python_path()

from core.config import HOST, PORT
from main import app


def _uvicorn_shutdown_timeout_seconds() -> int:
    """Bound graceful shutdown so a long-running request cannot block deploys forever."""
    try:
        value = int(os.getenv("MHK_UVICORN_SHUTDOWN_TIMEOUT_SECONDS", "30"))
    except ValueError:
        return 30
    return max(1, value)


if __name__ == "__main__":
    import uvicorn

    workers = max(1, int(os.getenv("MHK_UVICORN_WORKERS", "1")))
    uvicorn.run(
        app if workers == 1 else "main:app",
        host=HOST,
        port=PORT,
        workers=workers,
        timeout_graceful_shutdown=_uvicorn_shutdown_timeout_seconds(),
    )
