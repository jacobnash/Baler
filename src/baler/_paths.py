"""Where Baler's data files are: the vocabularies (ontology/), the mapping
rules (rules/) and the OpenAPI specs. In a checkout (and the images, which
copy them beside src/) they're at the repo root, where they've always been;
a wheel carries them in baler/_data (symlinks to those, followed at build)."""

from __future__ import annotations

import os

_HERE = os.path.dirname(__file__)


def data_path(*parts: str) -> str:
    repo = os.path.join(_HERE, "..", "..", *parts)
    if os.path.exists(repo):
        return repo
    return os.path.join(_HERE, "_data", *parts)
