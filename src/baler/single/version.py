"""The build this server runs: BALER_VERSION, set at image build from the
build arg of the same name (docker/single.Dockerfile), else "dev". GET /health
reports it and the UI shows it in the header."""

from __future__ import annotations

import os


def build_version() -> str:
    return os.environ.get("BALER_VERSION", "").strip() or "dev"
