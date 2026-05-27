#!/usr/bin/env python3
"""
Convenience entry point: run from project root.

    python run.py [options]

Equivalent to:
    python src/CliRenderDoc.py [options]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
from CliRenderDoc import main

if __name__ == "__main__":
    sys.exit(main())
