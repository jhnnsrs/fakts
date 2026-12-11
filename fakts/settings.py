"""The app's settings' values, asked of Lok's ``settings_endpoint`` with the login's token.

Held in memory only: values never enter the fakts cache.
"""

import logging
import ssl
from urllib.parse import urlparse

import aiohttp
from pydantic import BaseModel, Field

from fakts import oauth2
from fakts.errors import FaktsError
from fakts.models import ActiveFakts

logger = logging.getLogger(__name__)

TIMEOUT = 15

TOO_OLD = (
    "This server does not hand out settings (it is older than settings): update Lok"
)


class SettingsError(FaktsError):
    """The settings could not be fetched."""


class SettingsAnswer(BaseModel):
    """What Lok bound for this client: values by key, and the declared keys left unbound."""

    values: dict[str, str] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)


def _same_origin(left: str, right: str) -> bool:
    a, b = urlparse(left), urlparse(right)
    return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)


async def afetch_settings(
    fakts: ActiveFakts,
    token: str,
    *,
    ssl_context: ssl.SSLContext,
    allow_insecure_transport: bool,
) -> SettingsAnswer:
    """The values bound to this login's settings."""
    endpoint = fakts.auth.settings_endpoint
    if not endpoint:
        raise SettingsError(TOO_OLD)
    try:
        oauth2.check_transport(endpoint, allow_insecure_transport)
    except Exception as e:
        raise SettingsError(f"Not asking {endpoint} for settings: {e}") from e
    if not _same_origin(endpoint, fakts.auth.token_endpoint):
        raise SettingsError(
            f"Not asking {endpoint} for settings: it is not where this app logged in"
        )
    try:
        async with (
            oauth2.client_session(
                ssl_context,
                timeout=TIMEOUT,
                headers={
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            ) as session,
            session.post(endpoint, allow_redirects=False) as resp,
        ):
            status = resp.status
            try:
                body = await resp.json(content_type=None)
            except ValueError:
                body = None
    except (aiohttp.ClientError, TimeoutError) as e:
        raise SettingsError(f"Could not ask {endpoint} for settings: {e}") from e
    if status == 404:
        raise SettingsError(TOO_OLD)
    if status != 200 or not isinstance(body, dict):
        raise SettingsError(f"{endpoint} gave no settings (HTTP {status})")
    return SettingsAnswer.model_validate(body)
