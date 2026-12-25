from __future__ import annotations

import os

from runtime_paths import configure_python_path


configure_python_path()

from core.config import HOST, PORT, _get_uvicorn_shutdown_timeout_seconds
from main import app

if __name__ == "__main__":
    import uvicorn

    workers = max(1, int(os.getenv("MHK_UVICORN_WORKERS", "1")))
    uvicorn.run(
        app if workers == 1 else "main:app",
        host=HOST,
        port=PORT,
        workers=workers,
        timeout_graceful_shutdown=_get_uvicorn_shutdown_timeout_seconds(),
    )
