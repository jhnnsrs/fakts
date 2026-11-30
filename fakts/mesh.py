"""The mesh node: the deployment's private tailnet, joined in this process.

The node is arkirust's Rust mesh client, loaded through its Python bindings
(``pip install "fakts[mesh]"``, which brings ``arkitekt-mesh``) -- the same
node the Rust fakts client runs with its native backend. No root, no TUN
device and nothing shared with a system tailscale: the node keeps its own
state directory, keyed by the app's identity (``sub``/``organization``/``hub``),
so it joins once with the key from the first token and is re-used on every
later start. It exposes a local HTTP proxy that mesh aliases are reached
through, and a TURN relay and TCP forwards for WebRTC media (LiveKit).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import platform
import re
import ssl
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, TypeVar, cast
from urllib.parse import urlparse

import aiohttp
from arkitekt_spec.declare.wiring import MeshError as AliasMeshError
from arkitekt_spec.declare.wiring import TurnInfo
from pydantic import BaseModel, ConfigDict, Field

from fakts import oauth2
from fakts.errors import FaktsError
from fakts.models import ActiveFakts, Manifest, SelfFakt

logger = logging.getLogger(__name__)


class MeshError(FaktsError, AliasMeshError):
    """The mesh node could not be started, or did not connect.

    ``code`` is the node's own error code, as the Rust client reports it: ``needs_login``, ``locked``, ``login``,
    ``timeout``, ``locked_out``, ``start``; Lok's refusal of a fresh key: ``online``, ``throttled``;
    or ``None`` when fakts itself refused (the bindings are missing, ...).
    """

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


NEEDS_LOGIN = "This node is not on the mesh and no mesh key was granted; authorize the app again (without the cache) and allow mesh access"

KEY_EXPIRED = "This node's mesh key expired; authorize the app again (without the cache) and allow mesh access to join with a new one"

REMOVED = "The mesh no longer takes this node (it was removed, or its key was revoked); authorize the app again (without the cache) and allow mesh access to join anew"

NOT_INSTALLED = (
    f"The mesh needs the arkitekt-mesh bindings, which are not installed here "
    f"({platform.python_implementation()} on {sys.platform} {platform.machine()}). "
    'Install them with `pip install "fakts[mesh]"`: prebuilt for CPython on Linux '
    "(x86_64, aarch64), macOS and Windows (x64, ARM64); anywhere else pip builds "
    "them from source, which needs a Rust toolchain"
)

NO_KEY = "The server granted this app no mesh access (it was opted out of, or the organization has no mesh). To join, allow mesh access and log the app in again"

NO_RENEWAL = "The node needs a fresh mesh key, and this login does not say where to get one (it was saved by an older fakts): log the app in again"

#: Lok's refusals of a fresh key (``POST mesh_key_endpoint``), by HTTP status.
RENEW_REFUSALS = {
    401: (
        "The login can no longer get a mesh key: log the app in again",
        "needs_login",
    ),
    403: (
        "No mesh access is granted to this app on this device: allow mesh access and log the app in again",
        "needs_login",
    ),
    409: (
        "Another node of this app is on the mesh with this login (another machine, or a process not sharing its node): Lok gives out no second key while it is online",
        "online",
    ),
    429: (
        "A mesh key was issued to this app less than a minute ago: try again in a minute",
        "throttled",
    ),
}

RENEW_TIMEOUT = 15
"""Seconds asking Lok for a fresh key may take."""

ADVERT = "proxy.json"
"""In a node's state directory: the proxy of the process running it, for the
app's other processes (owner-only; the url carries the proxy's credentials)."""

FOLLOW_EVERY = 5.0
"""Seconds between a borrowing process's tries to take over a node."""

REJOIN = ("needs_login", "login")
"""Start failures a fresh key mends: not joined, key expired or refused."""


def bindings_installed() -> bool:
    """Whether the mesh bindings can be imported, without importing them."""
    try:
        return importlib.util.find_spec("arkitekt_mesh") is not None
    except ValueError:
        # Already imported, without a spec (a stand-in module).
        return sys.modules.get("arkitekt_mesh") is not None


class MeshOptions(BaseModel):
    """Run a mesh node in this process (``pip install "fakts[mesh]"``): where it
    keeps its state, and how long it may take to join.

    The node is only started when a service cannot be reached without it:
    every non-mesh alias of that service failed its challenge.
    """

    kind: Literal["node"] = "node"
    auto: bool = False
    """Use the mesh only if it is available, and say nothing when it is not.
    Without the bindings installed this is off; the login asks for a mesh key,
    and when the server grants none (the user opted out, or the organization
    has no mesh) mesh aliases are skipped quietly. Without ``auto``, both of
    those are reported (as warnings, and on the aliases that needed the mesh)."""
    force: bool = False
    """Reach every service over the mesh, and over nothing else: aliases that
    are not on the mesh are not even challenged, and a service that lists no
    mesh alias (or whose mesh alias does not answer) is unreachable. For
    proving that a deployment works over its mesh, and for networks where
    the direct addresses answer but must not be used."""

    model_config = ConfigDict(frozen=True)

    def requests_key(self) -> bool:
        """Whether a login should ask the server for a key to join with."""
        return self.force or not self.auto or bindings_installed()

    state_root: Path | None = None
    """Where node state lives (default: ``<state dir>/arkitekt/mesh``)."""
    hostname: str | None = None
    """The node's hostname (default: ``<app identifier>-<device id>``)."""
    timeout: float = 90
    """How long joining and connecting may take, in seconds."""
    tcp_buffer: int | None = None
    """Bytes of buffer per connection, each way (default: the node's own,
    1 MiB). It is the most a connection has in flight, so its throughput is at
    most this per round trip: raise it for bulk transfers over slow, far
    links, at that much memory per busy connection."""

    def resolved_state_root(self) -> Path:
        return self.state_root or _state_dir() / "arkitekt" / "mesh"

    def node_dir(self, name: str) -> Path:
        """The state directory of the node called ``name``.

        Suffixed ``-native`` as the Rust client's native backend names it, so
        a Python and a Rust app with the same identity use the same node (the
        node's own lock keeps two processes from running it at once).
        """
        return self.resolved_state_root() / f"{name}-native"


class MeshProxy(BaseModel):
    """Reach mesh-only aliases through an HTTP proxy that is already running
    (e.g. ``arkitekt mesh proxy``); this process starts no node."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["proxy"] = "proxy"
    url: str
    """The proxy, e.g. ``http://localhost:1055``."""
    force: bool = False
    """Reach every service over the mesh, and over nothing else: aliases that
    are not on the mesh are not even challenged, and a service that lists no
    mesh alias (or whose mesh alias does not answer) is unreachable. For
    proving that a deployment works over its mesh, and for networks where
    the direct addresses answer but must not be used."""


AUTO_MESH = MeshOptions(auto=True)
"""The builders' default: the mesh when it is available, silence when not."""

MeshConfig = Annotated[MeshOptions | MeshProxy, Field(discriminator="kind")]
"""How a Fakts reaches mesh aliases: its own node, or a running proxy."""


class MeshPath(BaseModel):
    """How packets to a mesh peer travel right now (see :meth:`Fakts.mesh_path`).

    A path starts out relayed and turns direct once the node finds one, usually
    seconds after the first packet, so it is a snapshot: ask again to follow it.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["direct", "relay", "idle"]
    """``direct`` over UDP, through a ``relay``, or ``idle``: nothing was sent
    to the peer lately, so the next packet probes again. A relay is a DERP
    region or, where the mesh has one, a peer relay: a node of the mesh that
    forwards UDP for the two, which is the faster of the two kinds."""
    via: str | None = None
    """The peer's UDP address when direct; when relayed the DERP region (its
    code, e.g. ``waw``), or ``peer relay <address>``."""

    @property
    def peer_relay(self) -> bool:
        """Whether the relay is a peer relay (UDP through a node of the mesh),
        not a DERP region."""
        return self.kind == "relay" and (self.via or "").startswith("peer relay ")


class MeshControl(BaseModel):
    """How the mesh node stands with its coordination server right now (see
    :meth:`Fakts.mesh_control`).

    A node that lost the server keeps the peers it knows and tries again by
    itself. One the server no longer takes (``usable`` is false) stays up
    too, but its view of the mesh goes stale and its peers stop answering:
    that takes a new login.
    """

    model_config = ConfigDict(frozen=True)

    state: Literal["connected", "reconnecting", "key_expired", "needs_login", "refused"]
    reason: str | None = None
    """Why, unless connected."""

    @property
    def usable(self) -> bool:
        """Whether the node is, or will by itself be, part of the mesh."""
        return self.state in ("connected", "reconnecting")

    def error(self) -> MeshError | None:
        """Why mesh aliases cannot be reached through this node, if they cannot."""
        if self.usable:
            return None
        if self.state == "key_expired":
            return MeshError(KEY_EXPIRED, "needs_login")
        if self.state == "needs_login":
            return MeshError(NEEDS_LOGIN, "needs_login")
        return MeshError(
            f"{REMOVED} ({self.reason})" if self.reason else REMOVED, "login"
        )


def _without_credentials(url: str) -> str:
    """A proxy url as logs may show it: without the credentials it carries."""
    scheme, sep, rest = url.partition("://")
    return f"{scheme}{sep}{rest.rpartition('@')[2]}"


def _state_dir() -> Path:
    """The per-user state directory (as the Rust client's ``dirs`` crate
    picks it, so both keep their nodes side by side)."""
    home = Path.home()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    if sys.platform == "darwin":
        return home / "Library" / "Application Support"
    return Path(os.environ.get("XDG_STATE_HOME") or home / ".local" / "state")


def hostname_label(raw: str) -> str:
    """A DNS label: lowercase alphanumerics and dashes, at most 63 characters."""
    label = re.sub(r"[^a-z0-9]", "-", raw.lower())[:63].strip("-")
    return label or "arkitekt-app"


def node_name(identifier: str, coord_url: str, me: SelfFakt) -> str:
    """``{app}-{mesh}-{org}-{sub}``: one node per app, mesh and membership, the unit Lok grants.

    No hub: one grant (membership, app, device) reaches every hub of the app's
    sessions. arkirust names nodes alike (same vector in both test suites).
    """
    mesh = sha256(coord_url.rstrip("/").encode()).hexdigest()[:6]
    who = (
        f"{me.organization}-{me.sub}"
        if me.organization and me.sub
        else me.deployment_name
    )
    return f"{hostname_label(identifier)}-{mesh}-{hostname_label(who)}"


def _same_origin(left: str, right: str) -> bool:
    a, b = urlparse(left), urlparse(right)
    return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)


async def arenew_key(
    fakts: ActiveFakts,
    token: str,
    *,
    ssl_context: ssl.SSLContext,
    allow_insecure_transport: bool,
) -> str:
    """A fresh key for this login's node from Lok's ``mesh_key_endpoint``; it revokes the one before."""
    endpoint = fakts.mesh.mesh_key_endpoint if fakts.mesh else None
    if not endpoint:
        raise MeshError(NO_RENEWAL, "needs_login")
    try:
        oauth2.check_transport(endpoint, allow_insecure_transport)
    except Exception as e:
        raise MeshError(f"Not asking {endpoint} for a mesh key: {e}") from e
    if not _same_origin(endpoint, fakts.auth.token_endpoint):
        raise MeshError(
            f"Not asking {endpoint} for a mesh key: it is not where this app logged in"
        )
    try:
        async with (
            oauth2.client_session(
                ssl_context,
                timeout=RENEW_TIMEOUT,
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
        raise MeshError(f"Could not ask {endpoint} for a mesh key: {e}") from e
    if status in RENEW_REFUSALS:
        message, code = RENEW_REFUSALS[status]
        raise MeshError(message, code)
    mesh = body.get("mesh") if isinstance(body, dict) else None
    key = mesh.get("ionscale_auth_key") if isinstance(mesh, dict) else None
    if status != 200 or not isinstance(key, str) or not key:
        raise MeshError(f"{endpoint} gave no mesh key (HTTP {status})", "start")
    logger.info("Got a fresh mesh key from %s", endpoint)
    return key


@dataclass(frozen=True)
class Borrowed:
    """The proxy of the process that runs this app's node."""

    proxy_url: str


def _advertise(statedir: Path, proxy_url: str) -> None:
    """Tell the app's other processes this one runs the node (owner-only file)."""
    tmp = statedir / f".{ADVERT}.{os.getpid()}"
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        os.write(fd, json.dumps({"proxy_url": proxy_url}).encode())
    finally:
        os.close(fd)
    os.replace(tmp, statedir / ADVERT)


def _advertised(statedir: Path) -> str | None:
    try:
        url = json.loads((statedir / ADVERT).read_text()).get("proxy_url")
    except (OSError, ValueError, AttributeError):
        return None
    return url if isinstance(url, str) and url else None


def _withdraw(statedir: Path, proxy_url: str) -> None:
    """Remove the advert, if it is still this process's."""
    if _advertised(statedir) == proxy_url:
        try:
            (statedir / ADVERT).unlink()
        except OSError:
            pass


class _MeshTurnInfo(Protocol):
    """The bindings' ``TurnInfo``: one ICE server entry."""

    @property
    def urls(self) -> list[str]: ...
    @property
    def username(self) -> str: ...
    @property
    def credential(self) -> str: ...


class _MeshPeerPath(Protocol):
    """The bindings' ``PeerPath``."""

    @property
    def kind(self) -> Literal["direct", "relay", "idle"]: ...
    @property
    def via(self) -> str | None: ...


class _MeshControlStatus(Protocol):
    """The bindings' ``ControlStatus`` (arkitekt-mesh >= 0.13)."""

    @property
    def state(
        self,
    ) -> Literal[
        "connected", "reconnecting", "key_expired", "needs_login", "refused"
    ]: ...
    @property
    def reason(self) -> str | None: ...


class _MeshNode(Protocol):
    """A running node of the bindings (``arkitekt_mesh.Node``). ``path``,
    ``control`` and ``control_changed`` are missing from older bindings;
    :class:`NativeNode` checks for them before use."""

    @property
    def proxy_url(self) -> str: ...
    async def turn(self) -> _MeshTurnInfo: ...
    async def forward(self, host: str, port: int) -> str: ...
    def path(self, host: str) -> _MeshPeerPath: ...
    def control(self) -> _MeshControlStatus: ...
    async def control_changed(self) -> _MeshControlStatus: ...
    def close(self) -> None: ...


class _MeshNodeClass(Protocol):
    """The bindings' ``Node`` class: its static constructors."""

    def start(
        self,
        statedir: str,
        hostname: str,
        control_url: str | None = None,
        auth_key: str | None = None,
        timeout: float = 90,
        ephemeral: bool = False,
        listen: str = "127.0.0.1:0",
        *,
        tcp_buffer: int | None = None,
        proxy_auth: bool = False,
    ) -> Awaitable[_MeshNode]: ...
    def has_state(self, statedir: str) -> bool: ...


class _MeshBindings(Protocol):
    """The ``arkitekt_mesh`` module, as far as fakts uses it. ``KeyExpired``
    (> 0.11) and ``ControlStatus`` (>= 0.13) are looked up only where present."""

    @property
    def Node(self) -> _MeshNodeClass: ...
    @property
    def MeshError(self) -> type[Exception]: ...
    @property
    def NeedsLogin(self) -> type[Exception]: ...
    @property
    def Locked(self) -> type[Exception]: ...
    @property
    def Refused(self) -> type[Exception]: ...
    @property
    def Timeout(self) -> type[Exception]: ...
    @property
    def LockedOut(self) -> type[Exception]: ...


def _bindings() -> _MeshBindings:
    try:
        import arkitekt_mesh  # type: ignore[import-not-found]
    except ImportError:
        raise MeshError(NOT_INSTALLED) from None
    # The import resolves only where the mesh extra is installed: the module
    # is described by the protocol, not checked against it.
    return cast(_MeshBindings, arkitekt_mesh)


def _sentence(error: Exception) -> str:
    """The bindings' message, which says what failed and where, as a sentence."""
    text = str(error)
    return text[:1].upper() + text[1:]


def _translate(error: Exception, bindings: _MeshBindings, statedir: Path) -> MeshError:
    """The bindings' exception as a :class:`MeshError` with the node's code.

    The bindings' messages already name the cause and the control server;
    they are kept, not wrapped in a second copy of what they say.
    """
    key_expired = getattr(bindings, "KeyExpired", None)  # arkitekt-mesh > 0.11
    if key_expired is not None and isinstance(error, key_expired):
        return MeshError(KEY_EXPIRED, "needs_login")
    if isinstance(error, bindings.NeedsLogin):
        return MeshError(NEEDS_LOGIN, "needs_login")
    if isinstance(error, bindings.Locked):
        return MeshError(
            f"Another mesh node is already running in {statedir}", "locked"
        )
    if isinstance(error, bindings.Refused):
        return MeshError(_sentence(error), "login")
    if isinstance(error, bindings.Timeout):
        return MeshError(_sentence(error), "timeout")
    if isinstance(error, bindings.LockedOut):
        # The message names the `nodekey:` an admin has to sign; the node stays
        # up and is let in once it is signed (tailnet lock, RFC-5).
        return MeshError(_sentence(error), "locked_out")
    return MeshError(_sentence(error), "start")


_NodeT = TypeVar("_NodeT", bound="NativeNode")


class NativeNode:
    """The mesh node running in this process; stop it with :meth:`close`."""

    def __init__(self, node: _MeshNode, statedir: Path) -> None:
        self._node = node
        self.proxy_url: str = node.proxy_url
        """The local HTTP proxy into the mesh, ``http://mesh:<token>@127.0.0.1:41234``.
        The token is what keeps other users of this machine out of the mesh:
        the url is not for logs."""
        self.statedir = statedir

    def __deepcopy__(self: _NodeT, memo: dict) -> _NodeT:
        # A running node is shared, never copied: a deep copy of an alias
        # reached through it is still reached through it.
        return self

    @staticmethod
    def has_state(statedir: Path) -> bool:
        """Whether a node already joined in ``statedir`` (and can start without a key)."""
        return bool(_bindings().Node.has_state(str(statedir)))

    @classmethod
    async def start(
        cls,
        options: MeshOptions,
        statedir: Path,
        hostname: str,
        coord_url: str | None,
        auth_key: str | None,
    ) -> NativeNode:
        """Start the node, joining with ``auth_key`` or re-using the state in ``statedir``."""
        bindings = _bindings()
        if auth_key:
            logger.info("Joining the mesh as %s", hostname)
        # Only when set: older bindings do not take it.
        tuning: dict[str, Any] = (
            {} if options.tcp_buffer is None else {"tcp_buffer": options.tcp_buffer}
        )
        if hasattr(bindings, "ControlStatus"):  # arkitekt-mesh >= 0.13
            # The proxy asks for credentials (they come back in its url):
            # without them any user of this machine is this node to the mesh.
            tuning["proxy_auth"] = True
        try:
            node = await bindings.Node.start(
                str(statedir),
                hostname,
                control_url=coord_url,
                auth_key=auth_key,
                timeout=options.timeout,
                **tuning,
            )
        except bindings.MeshError as e:
            raise _translate(e, bindings, statedir) from e
        logger.info(
            "Connected to the mesh as %s; proxy at %s",
            hostname,
            _without_credentials(node.proxy_url),
        )
        return cls(node, statedir)

    async def turn(self) -> TurnInfo:
        """The node's TURN relay (started on first use, then the same one)."""
        bindings = _bindings()
        try:
            info = await self._node.turn()
        except bindings.MeshError as e:
            raise MeshError(str(e)) from e
        return TurnInfo(
            urls=list(info.urls), username=info.username, credential=info.credential
        )

    async def forward(self, host: str, port: int) -> str:
        """A local ``127.0.0.1:P`` forwarding TCP to ``host:port`` on the mesh."""
        bindings = _bindings()
        try:
            return await self._node.forward(host, port)
        except bindings.MeshError as e:
            raise MeshError(str(e)) from e

    def path(self, host: str) -> MeshPath | None:
        """How packets to the peer ``host`` travel right now; ``None`` from
        bindings too old to tell."""
        if not hasattr(self._node, "path"):
            return None
        bindings = _bindings()
        try:
            found = self._node.path(host)
        except bindings.MeshError as e:
            raise MeshError(str(e)) from e
        return MeshPath(kind=found.kind, via=found.via)

    def control(self) -> MeshControl | None:
        """How the node stands with its coordination server right now;
        ``None`` from bindings too old to tell."""
        if not hasattr(self._node, "control"):
            return None
        bindings = _bindings()
        try:
            found = self._node.control()
        except bindings.MeshError as e:
            raise MeshError(str(e)) from e
        return MeshControl(state=found.state, reason=found.reason)

    async def control_changed(self) -> MeshControl | None:
        """Wait for the next change of :meth:`control`. ``None`` when there
        will be none to wait for: the node closed, or the bindings are too
        old to tell."""
        if not hasattr(self._node, "control_changed"):
            return None
        bindings = _bindings()
        try:
            found = await self._node.control_changed()
        except bindings.MeshError:
            return None
        return MeshControl(state=found.state, reason=found.reason)

    def close(self) -> None:
        self._node.close()


SETTLE = 10.0
"""Seconds a node that has just started may need until its peers answer."""

Route = tuple[str | None, "NativeNode | None", "MeshError | None"]
"""The proxy, the node that runs it, and why there is neither."""


class MeshRoute:
    """How this process reaches mesh aliases, for one entered Fakts.

    Either a running HTTP proxy (``proxy``, nothing to start) or a node this
    process starts the first time a service needs it (``options``) and closes
    on exit. Why there is no route (the node failed, no key, no bindings) is
    remembered in ``error``, so lookups do not retry a join that can take
    ``MeshOptions.timeout`` each.
    """

    def __init__(
        self,
        mesh: MeshOptions | MeshProxy | None,
        manifest: Manifest,
        renew: Callable[[ActiveFakts], Awaitable[str]] | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.options = mesh if isinstance(mesh, MeshOptions) else None
        self.proxy = mesh.url if isinstance(mesh, MeshProxy) else None
        self.forced = mesh is not None and mesh.force
        """Only mesh aliases are used (``force`` on the mesh configuration)."""
        self.manifest = manifest
        self.node: NativeNode | None = None
        self.error: MeshError | None = None
        self.started_at: float | None = None
        """When the node came up (``loop.time()``): its first connections may
        still be waiting for the peers to learn of it."""
        self.refused: MeshError | None = None
        """Why the running node is no way into the mesh any more: its
        coordination server stopped taking it (its key expired, it was
        removed). Mesh aliases then say so instead of timing out one by one."""
        self.borrowed: str | None = None
        """The proxy of the process running this app's node, when it is not run here."""
        self._renew = renew
        """A fresh mesh key for the login's node (``POST mesh_key_endpoint``)."""
        self._on_change = on_change or (lambda: None)
        """Called when the route moves: aliases resolved through the old one are stale."""
        self._start: asyncio.Task[Route] | None = None
        self._watch: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self.proxy is not None or self.options is not None

    def settling(self, now: float) -> bool:
        """Whether the node came up less than :data:`SETTLE` seconds before
        ``now`` (``loop.time()``): its peers may not know of it yet."""
        return self.started_at is not None and now - self.started_at < SETTLE

    def ready(self) -> tuple[str, NativeNode | None] | None:
        """The route if it costs nothing to use: a proxy, or a node already up."""
        if self.proxy:
            return self.proxy, None
        if self.borrowed:
            return self.borrowed, None
        if self.node is not None and self.refused is None:
            return self.node.proxy_url, self.node
        return None

    async def aroute(self, fakts: ActiveFakts) -> Route:
        """The HTTP proxy mesh aliases are reached through, the node that runs
        it, and why there is none: all ``None`` if the mesh is off, no node for
        a MeshProxy. Starts the node on the first call; single-flight.

        A node that cannot start is not fatal: aliases that do not need the
        mesh still resolve, and the failure is remembered (and reported on the
        mesh aliases) instead of being retried on every lookup.

        The start belongs to the route, not to the caller: cancelling this
        call leaves it running. A node whose start was abandoned half way
        would keep its state directory locked, and every later start in this
        process would find it taken.
        """
        if (route := self.ready()) is not None:
            return route[0], route[1], None
        if self.refused is not None:
            return None, None, self.refused
        if self.options is None:
            return None, None, None
        if self._start is None:
            self._start = asyncio.ensure_future(self._astart(fakts))
        return await asyncio.shield(self._start)

    async def _astart(self, fakts: ActiveFakts) -> Route:
        assert self.options is not None
        try:
            node = await self._anode(fakts)
        except MeshError as e:
            quiet = self.options.auto and e.code in (None, "needs_login")
            logger.log(
                logging.DEBUG if quiet else logging.WARNING,
                "The mesh node could not start: %s",
                e,
            )
            self.error = e
            return None, None, e
        except Exception as e:
            # Remembered like any other: this start is the only one there
            # will be, and every later lookup gets its outcome.
            logger.warning("The mesh node could not start", exc_info=True)
            self.error = MeshError(
                f"The mesh node could not start: {type(e).__name__}: {e}"
            )
            return None, None, self.error
        if isinstance(node, Borrowed):
            self.borrowed = node.proxy_url
            self.started_at = asyncio.get_running_loop().time()
            self._watch = asyncio.ensure_future(self._afollow(fakts, node.proxy_url))
            return node.proxy_url, None, None
        if self._closed:
            # The block was left while the node was still starting.
            node.close()
            self.error = MeshError("The mesh node was closed while it was starting")
            return None, None, self.error
        self._own(node)
        return node.proxy_url, node, None

    def _own(self, node: NativeNode) -> None:
        """Run ``node`` here, and offer its proxy to the app's other processes."""
        self.node = node
        self.started_at = asyncio.get_running_loop().time()
        self._watch = asyncio.ensure_future(self._awatch(node))
        try:
            _advertise(node.statedir, node.proxy_url)
        except OSError:
            logger.debug("Could not advertise the mesh proxy", exc_info=True)

    async def _afollow(self, fakts: ActiveFakts, proxy_url: str) -> None:
        """While borrowing, take the node over once its process let go of it.

        The node's lock decides: each try either starts the node here or finds
        it held again (by the same process, or one that took over first).
        """
        while not self._closed:
            await asyncio.sleep(FOLLOW_EVERY)
            try:
                got = await self._anode(fakts)
            except MeshError as e:
                logger.warning(
                    "The process running this app's mesh node is gone, and none could start here: %s",
                    e,
                )
                self.borrowed, self.refused = None, e
                self._on_change()
                return
            if isinstance(got, Borrowed):
                if got.proxy_url != proxy_url:
                    proxy_url = self.borrowed = got.proxy_url
                    self._on_change()
                continue
            if self._closed:
                got.close()
                return
            logger.info("Took over this app's mesh node from a process that ended")
            self.borrowed = None
            self._own(got)
            self._on_change()
            return

    async def _awatch(self, node: NativeNode) -> None:
        """Follow the node's standing with its coordination server for as
        long as it runs. It reconnects by itself; what it cannot mend (an
        expired key, a removed node) is said once, where the user sees it,
        and from then on by every mesh alias asked for."""
        while (control := await node.control_changed()) is not None:
            error = control.error()
            if error is not None and self.refused is None:
                logger.warning("The mesh node is off the mesh: %s", error)
            elif error is None and self.refused is not None:
                logger.info("The mesh node is back on the mesh")
            elif control.state == "reconnecting":
                logger.debug(
                    "The mesh node lost its coordination server: %s", control.reason
                )
            self.refused = error

    async def _anode(self, fakts: ActiveFakts) -> NativeNode | Borrowed:
        """Start this app's mesh node, or borrow it from the process running it.

        A joined node starts without a key. One that is not joined (or that the
        mesh no longer takes) joins with this run's login key, else with a fresh
        one from Lok: saved logins keep no key, it lives minutes.
        """
        assert self.options is not None
        if self.options.auto and not bindings_installed():
            raise MeshError(NOT_INSTALLED)

        claim = fakts.mesh
        if claim is None:
            raise MeshError(NO_KEY, "needs_login")
        coord_url = claim.ionscale_coord_url
        if not coord_url:
            raise MeshError(
                "The server granted mesh access but named no coordination server"
            )
        statedir = self.options.node_dir(
            node_name(self.manifest.identifier, coord_url, fakts.self)
        )
        device = "".join(
            c for c in (self.manifest.device_id or "") if c.isascii() and c.isalnum()
        )[:8]
        hostname = self.options.hostname or hostname_label(
            f"{self.manifest.identifier}-{device}"
        )

        async def join(key: str | None) -> NativeNode | Borrowed:
            assert self.options is not None
            try:
                return await NativeNode.start(
                    self.options, statedir, hostname, coord_url=coord_url, auth_key=key
                )
            except MeshError as e:
                if e.code == "locked":
                    return await self._aborrow(statedir, e)
                raise

        if claim.ionscale_auth_key and not NativeNode.has_state(statedir):
            try:
                return await join(claim.ionscale_auth_key)
            except MeshError as e:
                if e.code not in REJOIN:
                    raise
            claim.ionscale_auth_key = None  # refused: spent or expired
        else:
            try:
                return await join(None)
            except MeshError as e:
                if e.code not in REJOIN:
                    raise
        if self._renew is None:
            raise MeshError(NO_RENEWAL, "needs_login")
        return await join(await self._renew(fakts))

    async def _aborrow(self, statedir: Path, locked: MeshError) -> Borrowed:
        """The proxy the process holding the node's lock advertises; waits while it joins."""
        assert self.options is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.options.timeout
        while (url := _advertised(statedir)) is None:
            if loop.time() >= deadline:
                raise locked
            await asyncio.sleep(0.5)
        logger.info("Using the mesh node another process of this app runs")
        return Borrowed(url)

    def close(self) -> None:
        """Stop the node, if one was started (or as soon as it has)."""
        self._closed = True
        if self._watch is not None:
            self._watch.cancel()
        if self.node is not None:
            node, self.node = self.node, None
            _withdraw(node.statedir, node.proxy_url)
            node.close()
