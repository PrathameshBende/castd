#!/usr/bin/env python3
"""Entry point for the castd daemon (see castd/daemon.py)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from castd.daemon import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
