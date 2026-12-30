"""Loads config/rules.json. Every threshold the controls use comes from this file."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RUNS_DIR = ROOT / "runs"
INPUTS_DIR = ROOT / "inputs"


def load_config(path: Path | None = None) -> dict:
    return json.loads((path or ROOT / "config" / "rules.json").read_text(encoding="utf-8"))
