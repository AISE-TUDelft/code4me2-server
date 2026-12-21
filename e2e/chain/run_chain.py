#!/usr/bin/env python3
"""Entry point: ``python e2e/chain/run_chain.py --runtime-root <dir> --proxy-root <dir>``.

Standard library only. See ``e2e/chain/driver.py`` for what runs and
``e2e/README.md`` ("Chain test") for how CI uses it.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Run as a script: make the `chain` package (e2e/chain) importable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chain.driver import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
