#!/usr/bin/env python3
"""Runnable entrypoint for vramfit CLI (works without pip install)."""

from vramfit.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
