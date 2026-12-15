"""Pluggable broker adapter package for FriesTrader."""

from friestrader.brokers.base import BrokerAdapter, BrokerCapabilities
from friestrader.brokers.registry import (
    clear_registered_brokers,
    create_broker,
    list_brokers,
    register_broker,
)

# Register built-in broker adapters on import.
from friestrader.brokers import mock as _mock  # noqa: F401
from friestrader.brokers import moomoo as _moomoo  # noqa: F401

__all__ = [
    "BrokerAdapter",
    "BrokerCapabilities",
    "clear_registered_brokers",
    "create_broker",
    "list_brokers",
    "register_broker",
]
