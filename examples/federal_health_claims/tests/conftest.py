import sys
from pathlib import Path

EXAMPLE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = EXAMPLE_DIR.parents[1]

for p in (str(EXAMPLE_DIR), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)
