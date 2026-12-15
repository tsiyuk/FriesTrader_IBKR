"""Local JSON watchlist fallback provider backed by universe.json."""

from __future__ import annotations

import json
from pathlib import Path

from friestrader.models import Watchlist, WatchlistItem


class LocalUniverseProvider:
    """Reads watchlists from a local universe.json file."""

    def __init__(self, universe_path: Path) -> None:
        self.universe_path = universe_path

    def _load_raw(self) -> dict:
        if not self.universe_path.is_file():
            return {}
        try:
            data = json.loads(self.universe_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def get_watchlists(self) -> list[Watchlist]:
        data = self._load_raw()
        watchlists = data.get("watchlists", [])
        if not isinstance(watchlists, list):
            return []
        result: list[Watchlist] = []
        for idx, item in enumerate(watchlists):
            if not isinstance(item, dict):
                continue
            display_name = str(item.get("display_name") or item.get("name") or "").strip()
            if not display_name:
                continue
            list_id = str(item.get("list_id") or f"local:{display_name}")
            result.append(Watchlist(list_id=list_id, display_name=display_name, source="local_universe"))
        return result

    def get_watchlist_items(self, list_id_or_name: str) -> list[WatchlistItem]:
        data = self._load_raw()
        watchlists = data.get("watchlists", [])
        if not isinstance(watchlists, list):
            return []

        target = list_id_or_name.strip()
        if target.startswith("local:"):
            target_name = target[len("local:") :]
        else:
            target_name = target

        for entry in watchlists:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("list_id") or "").strip()
            entry_name = str(entry.get("display_name") or entry.get("name") or "").strip()
            if target == entry_id or target_name == entry_name or target == f"local:{entry_name}":
                raw_symbols = entry.get("symbols", [])
                items: list[WatchlistItem] = []
                for sym in raw_symbols:
                    if isinstance(sym, str) and sym.strip():
                        items.append(WatchlistItem(symbol=sym.strip().upper()))
                    elif isinstance(sym, dict) and str(sym.get("symbol", "")).strip():
                        items.append(
                            WatchlistItem(
                                symbol=str(sym["symbol"]).strip().upper(),
                                name=sym.get("name"),
                                lot_size=int(sym.get("lot_size", 1)),
                            )
                        )
                return items
        return []
