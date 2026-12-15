"""Plugin registry and factory for broker adapters."""

from __future__ import annotations

from collections.abc import Callable

from friestrader.brokers.base import BrokerAdapter
from friestrader.config import Settings
from friestrader.models import BrokerUnavailableError

_REGISTRY: dict[str, type[BrokerAdapter]] = {}

_PLANNED_BROKERS = {
    "ibkr": "IBKR Pro (ib_async / TWS / IB Gateway)",
    "webull": "Webull OpenAPI",
    "longbridge": "Longbridge OpenAPI (longport)",
    "alpaca": "Alpaca Trading API",
}


def register_broker(name: str) -> Callable[[type[BrokerAdapter]], type[BrokerAdapter]]:
    """Class decorator that registers a BrokerAdapter implementation under a provider name."""
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("Broker name must be non-empty.")

    def decorator(cls: type[BrokerAdapter]) -> type[BrokerAdapter]:
        _REGISTRY[normalized] = cls
        cls.name = normalized
        return cls

    return decorator


def list_brokers() -> list[str]:
    """Return sorted names of currently registered broker adapters."""
    return sorted(_REGISTRY.keys())


def clear_registered_brokers() -> None:
    """Test helper: should generally not be needed unless isolating custom registries."""
    _REGISTRY.clear()


def create_broker(settings: Settings, **kwargs: object) -> BrokerAdapter:
    """Instantiate the broker adapter configured in Settings."""
    provider = (settings.broker.provider or "moomoo").strip().lower()
    cls = _REGISTRY.get(provider)
    if cls is None:
        if provider in _PLANNED_BROKERS:
            raise BrokerUnavailableError(
                f"Broker {provider!r} ({_PLANNED_BROKERS[provider]}) is not implemented yet. "
                f"Currently registered brokers: {list_brokers()}. "
                "See docs/ADDING_A_BROKER.md to plug it in via @register_broker."
            )
        raise BrokerUnavailableError(
            f"Unknown broker provider {provider!r}. Currently registered brokers: {list_brokers()}."
        )
    return cls(settings, **kwargs)
