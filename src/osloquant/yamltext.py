"""Parsed YAML, kept by its text (DECISIONS D81). A stock page parsed the same packaged files ten times, half a second of
it. The text is read every time and is the key, so an edited file is never served from memory; each caller gets its own
copy, so nobody can change what the next one reads."""

from __future__ import annotations

import pickle
from functools import lru_cache

import yaml


@lru_cache(maxsize=64)
def _parsed(text: str) -> bytes:
    return pickle.dumps(yaml.safe_load(text))


def load(text: str):
    return pickle.loads(_parsed(text))          # noqa: S301 – our own bytes, made one function up
