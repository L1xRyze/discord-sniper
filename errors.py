"""Exceptions de l'application. La CLI les intercepte à un seul endroit."""

from __future__ import annotations


class SniperError(Exception):
    """Erreur attendue, affichée sans trace à l'utilisateur."""


class ConfigError(SniperError):
    """Configuration absente, illisible ou invalide."""


class StorageError(SniperError):
    """Erreur de base de données."""


class CandidateNotFound(StorageError):
    """Le pseudo demandé n'est pas dans la base."""


class MonitorAlreadyRunning(SniperError):
    """Une autre surveillance utilise déjà cette base."""


class GenerationError(SniperError):
    """Paramètres de génération invalides."""


class ImportFileError(SniperError):
    """Fichier de candidats illisible."""


class ExportError(SniperError):
    """Export impossible."""


class ProviderError(SniperError):
    """Échec technique d'une méthode de vérification."""


class ProviderNetworkError(ProviderError):
    """Réseau indisponible ou délai dépassé."""


class ProviderBlocked(ProviderError):
    """La méthode est refusée : ne plus rien envoyer pendant `retry_after` secondes."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ProviderRateLimited(ProviderError):
    """La méthode de vérification demande d'attendre."""

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("limite de requêtes atteinte")
        self.retry_after = retry_after
