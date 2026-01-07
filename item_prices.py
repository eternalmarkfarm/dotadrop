import json
import time
from pathlib import Path
from typing import Dict, Any
import requests

ITEMS_URL = "https://unpkg.com/dotaconstants@10.6.0/build/items.json"
CACHE_PATH = Path("cache/items.json")
CACHE_TTL_SEC = 24 * 3600

def load_items_json() -> Dict[str, Any]:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)

    if CACHE_PATH.exists():
        age = time.time() - CACHE_PATH.stat().st_mtime
        if age < CACHE_TTL_SEC:
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))

    r = requests.get(ITEMS_URL, timeout=20)
    r.raise_for_status()
    CACHE_PATH.write_text(r.text, encoding="utf-8")
    return r.json()

def build_price_dict() -> Dict[str, int]:
    items = load_items_json()
    # keys типа "blink", "shadow_blade", "recipe_blink" и т.д.
    return {name: int(data.get("cost") or 0) for name, data in items.items()}


