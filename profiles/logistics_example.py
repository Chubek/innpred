"""Trusted profile hook. Replace with your reservation-system integration.

Print one JSON object to stdout; no logging to stdout. Run in the profile directory.
"""
import json
from pathlib import Path

print(json.dumps(json.loads(Path("occupancy.json").read_text(encoding="utf-8"))))
