"""Known connector types. A connector class has `label`, `fields` ((name, label, secret[, required]), …)
and the methods of connectors.base.Connector."""

from __future__ import annotations

from typing import Any

from ..i18n import msg
from .base import Connector, ConnectorError
from .homeassistant import HomeAssistantConnector

CONNECTORS: dict[str, type] = {
    "homeassistant": HomeAssistantConnector,
}


def make_connector(kind: str, config: dict[str, Any]) -> Connector:
    cls = CONNECTORS.get(kind)
    if cls is None:
        raise ConnectorError(msg("Unknown connector '{connector}'", connector=kind))
    return cls(config)  # type: ignore[no-any-return]
