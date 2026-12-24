#!/usr/bin/env python3
"""AeroFlow Dispatch Studio entrypoint."""

from __future__ import annotations

import os

import uvicorn

from aeroflow.api.app import app


def main() -> None:
    host = os.environ.get("AEROFLOW_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", os.environ.get("AEROFLOW_PORT", "8765")))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
