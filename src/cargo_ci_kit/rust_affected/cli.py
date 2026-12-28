"""Command-line entry point for affected-crate planning."""

from __future__ import annotations

from . import main

__all__ = ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
