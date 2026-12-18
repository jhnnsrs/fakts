import logging

from pydantic import BaseModel, ConfigDict

from fakts.models import ActiveFakts
from fakts.oauth2 import TOKEN_EXPIRY_SKEW, TokenResponse, merge_token_response

from .authorizers.mandate_key import MandateKeyAuthorizer
from .errors import DiscoveryError, RemoteGrantError
from .models import Authorizer, Discovery

logger = logging.getLogger(__name__)


class RemoteGrant(BaseModel):
    """Obtains configuration by negotiating an OAuth2 session with a server.

    Two steps under protocol v2, where v1 had three: *discover* the endpoint,
    then *authorize* against it. The old "claim" step is gone — the token
    endpoint returns the tokens and the configuration together, so there is
    no separate artifact to trade.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    discovery: Discovery
    """The discovery mechanism to use for finding the endpoint"""

    authorizer: Authorizer
    """The grant to run against the discovered endpoint."""

    @property
    def requires_user_interaction(self) -> bool:
        """Whether reloading this grant would put a browser in front of a user."""
        return getattr(self.authorizer, "requires_user_interaction", True)

    async def aload(self) -> ActiveFakts:
        """Discover an endpoint, authorize against it, assemble the config.

        The client assembles :class:`ActiveFakts` itself now: the endpoint
        metadata supplies the token and report URLs, and the token response
        supplies the credentials and the service instances. The server no
        longer sends an ``auth`` block at all.
        """
        try:
            endpoint = await self.discovery.adiscover()
        except DiscoveryError:
            # It already says what failed and where; a wrapper would only bury that.
            raise
        except Exception as e:
            url = getattr(self.discovery, "url", None)
            raise DiscoveryError(
                f"Could not find the server{f' at {url}' if url else ''}: {e}"
            ) from e

        # Before authorizing: otherwise the server mints a client (and the user
        # may approve it) only for the grant to throw it away.
        if not endpoint.token_endpoint:
            raise RemoteGrantError(
                f"{endpoint.name} advertised no token_endpoint, so the session could not be renewed later."
            )

        response = await self.authorizer.aauthorize(endpoint)

        active = merge_token_response(
            None,
            response,
            token_endpoint=endpoint.token_endpoint,
            report_endpoint=endpoint.report_endpoint,
            revocation_endpoint=endpoint.revocation_endpoint,
            settings_endpoint=endpoint.settings_endpoint,
            skew=TOKEN_EXPIRY_SKEW,
        )
        # A mesh key is only useful with its coordination server; servers
        # that leave it off the key publish it in the well-known document.
        if active.mesh and not active.mesh.ionscale_coord_url:
            active.mesh.ionscale_coord_url = endpoint.mesh_coord_url
        if active.mesh and not active.mesh.mesh_key_endpoint:
            active.mesh.mesh_key_endpoint = endpoint.mesh_key_endpoint
        return active

    async def arenew(self, active: ActiveFakts) -> TokenResponse | None:
        """Log in again with the mandate key, when that is how this grant logs in.

        A mandate-key session has no refresh token; this is how it gets its next
        access token (and a freshly rendered envelope). Other authorizers renew
        through the refresh grant, so they answer ``None``.
        """
        if not isinstance(self.authorizer, MandateKeyAuthorizer):
            return None
        return await self.authorizer.arenew(active.auth.token_endpoint)
