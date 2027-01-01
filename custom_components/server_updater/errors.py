"""Errors raised while talking to a server."""
from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN


class ServerUpdaterError(HomeAssistantError):
    """Base error for this integration, with a translated message.

    key is the message's key under "exceptions" in the translations.
    """

    def __init__(self, key: str, **placeholders: object) -> None:
        super().__init__(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={k: str(v) for k, v in placeholders.items()},
        )


class ServerConnectionError(ServerUpdaterError):
    """Raised when the SSH connection cannot be established."""


class ServerAuthError(ServerConnectionError):
    """Raised when the server rejects the login credentials."""


class ServerHostKeyError(ServerConnectionError):
    """Raised when the server's host key doesn't match the pinned one.

    Either the server was reinstalled / its address now points to another
    machine, or someone is intercepting the connection. Credentials are
    never sent in that case: host key verification happens before
    authentication.
    """


class ServerCommandError(ServerUpdaterError):
    """Raised when a remote command fails."""


class ServerUpgradeRunningError(ServerCommandError):
    """Raised by a check that would have to wait for a running upgrade."""


class ServerUnsupportedError(ServerUpdaterError):
    """Raised when the server has no supported package manager, e.g. Arch Linux."""
