#!/usr/bin/env python3
"""AeroFlow Dispatch Studio entrypoint with safe loopback-first deployment defaults."""

from __future__ import annotations

import logging

import uvicorn

from aeroflow.api.app import create_app
from aeroflow.config import load_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    app = create_app(settings)
    logging.getLogger("aeroflow").info(
        "Starting AeroFlow Dispatch on http://%s:%d (env=%s, auth_required=%s, live_fetch=%s)",
        settings.host,
        settings.port,
        settings.env,
        settings.auth_required,
        settings.allow_live_fetch,
    )
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
