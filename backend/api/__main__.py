"""CLI entrypoint for running the HPH Meeting FastAPI control plane."""
from __future__ import annotations

import uvicorn

from backend.api.app import create_app
from backend.settings import BackendSettings


def main() -> None:
    settings = BackendSettings.from_env()
    uvicorn.run(
        create_app(settings=settings),
        host=settings.api_host,
        port=settings.api_port,
    )


if __name__ == "__main__":
    main()
