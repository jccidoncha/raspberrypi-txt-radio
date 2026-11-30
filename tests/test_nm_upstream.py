"""Runs the NMP-1 suite (network_mode/test_nmp.py) inside the repo test
discovery, so CI keeps covering the integrated code."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "network_mode"))
import test_nmp  # noqa: E402


def load_tests(loader, tests, pattern):
    return loader.loadTestsFromModule(test_nmp)


if __name__ == "__main__":
    unittest.main(module=test_nmp)
