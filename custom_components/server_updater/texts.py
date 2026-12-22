"""Runtime texts in the language Home Assistant is set to.

Errors raised to the frontend are translated there. This is for text the
integration puts together itself: notifications, events, the reboot reason
and release notes. Home Assistant has no category for such texts, so they
are kept with the error messages under "exceptions".
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.translation import async_get_cached_translations

from .const import DOMAIN


@callback
def async_text(hass: HomeAssistant, key: str, **placeholders: object) -> str:
    """Return a text; missing translations fall back to English."""
    texts = async_get_cached_translations(
        hass, hass.config.language, "exceptions", DOMAIN
    )
    return texts[f"component.{DOMAIN}.exceptions.{key}.message"].format(**placeholders)


@callback
def async_error_text(hass: HomeAssistant, err: BaseException) -> str:
    """Return an error's message; str(err) would always be in English."""
    if (
        isinstance(err, HomeAssistantError)
        and err.translation_domain == DOMAIN
        and err.translation_key
    ):
        return async_text(hass, err.translation_key, **(err.translation_placeholders or {}))
    return str(err)
