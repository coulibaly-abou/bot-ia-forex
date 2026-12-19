"""Stockage des profils : un fichier JSON par profil, écrit de façon atomique."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from forexbot.instruments import get_instrument
from forexbot.models import ClosedTrade, Position, Profile, RiskSettings, Side

PROFILE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


class ProfileNotFoundError(KeyError):
    """Aucun profil avec cet identifiant."""


def validate_profile_id(profile_id: str) -> str:
    if not PROFILE_ID_PATTERN.fullmatch(profile_id or ""):
        raise ValueError("Identifiant de profil invalide : minuscules, chiffres, '-' ou '_' (40 caractères max)")
    return profile_id


def _position_from_dict(data: dict[str, Any]) -> Position:
    return Position(**{**data, "side": Side(data["side"])})


def profile_to_dict(profile: Profile) -> dict[str, Any]:
    data = asdict(profile)
    data["watchlist"] = list(profile.watchlist)
    for position in data["positions"]:
        position["side"] = position["side"].value
    for trade in data["history"]:
        trade["position"]["side"] = trade["position"]["side"].value
    return data


def profile_from_dict(data: dict[str, Any]) -> Profile:
    return Profile(
        id=validate_profile_id(data["id"]),
        name=str(data["name"]),
        initial_balance=float(data["initial_balance"]),
        balance=float(data["balance"]),
        watchlist=tuple(get_instrument(s).symbol for s in data["watchlist"]),
        risk=RiskSettings(**data.get("risk", {})),
        positions=tuple(_position_from_dict(p) for p in data.get("positions", [])),
        history=tuple(
            ClosedTrade(**{**t, "position": _position_from_dict(t["position"])}) for t in data.get("history", [])
        ),
        peak_equity=float(data.get("peak_equity", 0.0)),
        mt5_demo=bool(data.get("mt5_demo", False)),
    )


class JsonProfileRepository:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, profile_id: str) -> Path:
        return self.directory / f"{validate_profile_id(profile_id)}.json"

    def find_all(self) -> list[Profile]:
        return [self.find_by_id(path.stem) for path in sorted(self.directory.glob("*.json"))
                if PROFILE_ID_PATTERN.fullmatch(path.stem)]

    def find_by_id(self, profile_id: str) -> Profile:
        path = self._path(profile_id)
        if not path.is_file():
            raise ProfileNotFoundError(profile_id)
        with path.open(encoding="utf-8") as handle:
            return profile_from_dict(json.load(handle))

    def exists(self, profile_id: str) -> bool:
        return self._path(profile_id).is_file()

    def save(self, profile: Profile) -> Profile:
        path = self._path(profile.id)
        payload = json.dumps(profile_to_dict(profile), ensure_ascii=False, indent=2)
        with self._lock:
            fd, tmp_name = tempfile.mkstemp(dir=self.directory, prefix=".tmp-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp_name, path)
            except BaseException:
                Path(tmp_name).unlink(missing_ok=True)
                raise
        return profile

    def delete(self, profile_id: str) -> None:
        path = self._path(profile_id)
        if not path.is_file():
            raise ProfileNotFoundError(profile_id)
        path.unlink()
