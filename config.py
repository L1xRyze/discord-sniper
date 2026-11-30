"""Configuration : valeurs par défaut, puis fichier TOML. Aucun secret."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

from errors import ConfigError

DEFAULT_CONFIG_PATH = Path("config.toml")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


@dataclass(frozen=True, slots=True)
class Settings:
    """Réglages de l'application."""

    db_path: str = "sniper_results.db"
    log_level: str = "WARNING"
    log_file: str = ""
    # Surveillance
    monitor_interval_seconds: float = 3600.0
    min_request_interval_seconds: float = 2.0
    # Espacement ralenti après une limite, puis rapproché peu à peu du minimum
    adaptive_delay: bool = True
    max_request_interval_seconds: float = 300.0
    request_timeout_seconds: float = 15.0
    # Attente si la source limite les requêtes sans préciser de durée
    default_retry_after_seconds: float = 300.0
    error_backoff_base_seconds: float = 60.0
    error_backoff_max_seconds: float = 21600.0
    # Au-delà, une disponibilité confirmée est considérée comme périmée
    confirmation_ttl_hours: float = 24.0
    # Vérification non officielle par `check` et `generate --formats` (voir README)
    unofficial_check: bool = False
    # Recherche automatique ; 0 = sans limite
    search_formats: tuple[str, ...] = ("3L", "4L", "3C", "4C")
    search_disabled_formats: tuple[str, ...] = ()
    search_max_generated: int = 10_000
    search_max_checks: int = 100
    search_skip_checked: bool = True

    def __post_init__(self) -> None:
        if not self.db_path:
            raise ConfigError("db_path ne peut pas être vide")
        if self.log_level not in LOG_LEVELS:
            raise ConfigError(f"log_level doit valoir {', '.join(LOG_LEVELS)}")
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, float) and not (math.isfinite(value) and value > 0):
                raise ConfigError(f"{field.name} doit être un nombre fini > 0")
        for name in ("search_max_generated", "search_max_checks"):
            if getattr(self, name) < 0:
                raise ConfigError(f"{name} doit être >= 0 (0 = sans limite)")
        if self.monitor_interval_seconds < 60:
            raise ConfigError("monitor_interval_seconds doit être >= 60")
        if self.min_request_interval_seconds < 1:
            raise ConfigError("min_request_interval_seconds doit être >= 1")


def _coerce(name: str, value: Any, default: Any) -> Any:
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{name} doit valoir true ou false")
        return value
    if isinstance(default, tuple):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{name} doit être une liste de textes")
        return tuple(value)
    if isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{name} doit être un nombre entier")
        return value
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{name} doit être un nombre")
        return float(value)
    if not isinstance(value, str):
        raise ConfigError(f"{name} doit être un texte")
    return value


def load_settings(path: Path | None = None) -> Settings:
    """Charge la configuration.

    Un chemin explicite doit exister ; `config.toml` est facultatif. Une clé
    inconnue est refusée, ce qui exclut aussi d'y stocker un token.
    """
    target = path or DEFAULT_CONFIG_PATH
    if path is None and not target.exists():
        return Settings()
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"TOML invalide dans {target} : {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"configuration illisible : {target} ({exc})") from exc

    defaults = Settings()
    known = {f.name for f in fields(Settings)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(f"clés inconnues dans {target} : {', '.join(unknown)}")
    values = {k: _coerce(k, v, getattr(defaults, k)) for k, v in data.items()}
    return replace(defaults, **values)
