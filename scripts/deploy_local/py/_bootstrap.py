"""Isolated launcher for the unpacked installer package.

``python3 -I -B`` does not put the script directory on ``sys.path``. Point
``sys.path[0]`` at the private unpack root, then dispatch into the package.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path[0] = str(Path(__file__).resolve().parents[2])

from deploy_local.py.app import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
