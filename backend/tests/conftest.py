import sys
from pathlib import Path

# Make `ai_studio` importable when running pytest from repo root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
