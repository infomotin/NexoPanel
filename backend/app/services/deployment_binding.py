"""The public route of an automated deployment.

A deployment is published under a route that the operator chooses:

* a **domain name** (``app.example.com``) - the application is served by the
  web server on the standard HTTP ports and can receive a certificate,
* a **domain name with its own port** (``app.example.com:8080``) - the
  application is served on that port under its name,
* a **server address with a port** (``203.0.113.10:8080``) - the application
  is served on that exact address and port of the node.

The port of a route substitutes the subdomain: every application may run on
a port of its own, next to the other applications of the host.

All kinds share one representation, so the API, the nginx provider and the
orchestrator never have to guess how a deployment is published.  The module
owns the validation of the route as well: a route ends up in a file name, in
an nginx directive and in the ``Host`` header of a request, so every part of
it is validated before it reaches the host.
"""
from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass

from app.core.validators import validate_domain

#: A name based route: the web server matches the ``Host`` header.
BINDING_DOMAIN = "domain"
#: An address based route: the web server listens on a dedicated socket.
BINDING_IP_PORT = "ip_port"
BINDING_KINDS: tuple[str, ...] = (BINDING_DOMAIN, BINDING_IP_PORT)

#: The ports the web server of the host already owns.  A route that claims
#: one of them would fight with the default server for the socket.
RESERVED_PORTS: frozenset[int] = frozenset({80, 443})

MIN_PUBLIC_PORT = 1024
MAX_PUBLIC_PORT = 65535

_PORT_SUFFIX_RE = re.compile(r"^(?P<host>.+):(?P<port>\d{1,5})$")
_VHOST_KEY_RE = re.compile(r"[^a-z0-9]+")


class DeploymentBindingError(ValueError):
    """The requested route of a deployment cannot be used."""


@dataclass(frozen=True)
class DeploymentBinding:
    """The route under which a deployment is published."""

    #: How the host of the route is matched: by name or by address.
    kind: str
    #: The domain name or the server address of the route.
    host: str
    #: The public port of the route.  ``0`` means "the standard web ports".
    port: int = 0

    @property
    def is_ip(self) -> bool:
        """Is the route published under an address instead of a name?"""
        return self.kind == BINDING_IP_PORT

    @property
    def has_dedicated_port(self) -> bool:
        """Does the route run on a port of its own?"""
        return self.port > 0

    @property
    def route(self) -> str:
        """The route as the operator reads it."""
        if self.has_dedicated_port:
            # An IPv6 literal is written in brackets, so the port can be
            # told apart from the last group of the address.
            if ":" in self.host:
                return f"[{self.host}]:{self.port}"
            return f"{self.host}:{self.port}"
        return self.host

    @property
    def vhost_key(self) -> str:
        """The file system safe key of the nginx configuration.

        The key names the configuration file of the route.  A route with a
        port of its own carries it, because two deployments may publish
        different applications on different ports of the same host.
        """
        if not self.has_dedicated_port:
            return self.host
        base = _VHOST_KEY_RE.sub("-", self.host.lower()).strip("-")
        if ":" in self.host:
            # The groups of an IPv6 address would otherwise be read as the
            # parts of a name, so the key carries the family of the address.
            base = f"ipv6-{base}"
        return f"{base}-{self.port}"

    @property
    def listen_address(self) -> str:
        """The address the web server binds for this route.

        An empty value means "every address of the host", which is what a
        name based route uses.
        """
        if not self.is_ip:
            return ""
        return f"[{self.host}]" if ":" in self.host else self.host

    @property
    def listen_directives(self) -> list[str]:
        """The ``listen`` directives of the route."""
        if self.is_ip:
            # The socket belongs to this deployment alone, so the server
            # block is the default server of that socket and answers every
            # request that reaches the address, whatever the Host header is.
            return [f"{self.listen_address}:{self.port} default_server"]
        if self.has_dedicated_port:
            # A name based route answers on every address of the host, so a
            # client may reach it under its name on the dedicated port.
            return [str(self.port), f"[::]:{self.port}"]
        return ["80", "[::]:80"]

    @property
    def host_header(self) -> str:
        """The value of the ``Host`` header of a request to the route.

        An application behind a proxy builds its own links from the host it
        was called with.  A route on a port of its own therefore has to
        carry the port, otherwise the visitor is sent to the standard web
        port of the node instead of the port of the application.
        """
        if not self.has_dedicated_port:
            return self.host
        # An IPv6 literal is written in brackets, so the port can be told
        # apart from the last group of the address.
        if ":" in self.host:
            return f"[{self.host}]:{self.port}"
        return f"{self.host}:{self.port}"

    @property
    def server_names(self) -> str:
        """The ``server_name`` directive of the route."""
        return self.host

    @property
    def url(self) -> str:
        """The public URL of the route."""
        if self.has_dedicated_port:
            if ":" in self.host:
                return f"http://[{self.host}]:{self.port}"
            return f"http://{self.host}:{self.port}"
        return f"http://{self.host}"

    @property
    def supports_tls(self) -> bool:
        """Can the route receive a certificate?

        A certificate is issued for a name that is reachable on the standard
        HTTP port, so only a name based route on the standard ports can
        receive one.
        """
        return not self.is_ip and not self.has_dedicated_port


def _split_port(raw: str) -> tuple[str, int | None]:
    """Split a ``host:port`` value into its two parts."""
    match = _PORT_SUFFIX_RE.match(raw)
    if not match:
        return raw, None
    host = match.group("host")
    # An IPv6 literal carries colons itself; only a single trailing port is
    # separated, and the remainder has to be a valid address.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return raw, None
    return host, int(match.group("port"))


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def parse_binding(
    host: str,
    port: int | None = None,
    *,
    kind: str = "",
) -> DeploymentBinding:
    """Normalise the route of a deployment.

    The kind is detected when it is not given: an address selects the
    address based route, a name the name based one.  The kind may also be
    requested explicitly, which rejects a mismatch instead of guessing.
    """
    raw = (host or "").strip()
    if not raw:
        raise DeploymentBindingError("A domain name or a server address is required.")

    embedded_host, embedded_port = _split_port(raw)
    if embedded_port is not None:
        if port is not None and int(port) != embedded_port:
            raise DeploymentBindingError(
                "The address and the port of the route disagree."
            )
        raw = embedded_host
        port = embedded_port

    if kind and kind not in BINDING_KINDS:
        raise DeploymentBindingError(f"Unknown route type: {kind!r}")

    detected = BINDING_IP_PORT if _is_ip_literal(raw) else BINDING_DOMAIN
    if kind and kind != detected:
        if kind == BINDING_DOMAIN and detected == BINDING_IP_PORT:
            raise DeploymentBindingError(
                "An address based route needs an explicit port; use the "
                "'server address and port' route type."
            )
        raise DeploymentBindingError(
            f"{raw!r} is not a server address; use the 'domain name' route type."
        )
    kind = detected

    if kind == BINDING_DOMAIN:
        try:
            normalized = validate_domain(raw)
        except ValueError as exc:
            raise DeploymentBindingError(str(exc)) from exc
        if port in (None, 0):
            return DeploymentBinding(kind=BINDING_DOMAIN, host=normalized, port=0)
        public_port = _validate_public_port(int(port))
        return DeploymentBinding(
            kind=BINDING_DOMAIN, host=normalized, port=public_port
        )

    # An address based route.
    address = ipaddress.ip_address(raw)
    if address.is_unspecified:
        raise DeploymentBindingError(
            "The unspecified address cannot publish an application."
        )
    if address.is_multicast:
        raise DeploymentBindingError(
            "A multicast address cannot publish an application."
        )
    if port in (None, 0):
        raise DeploymentBindingError(
            "An address based route needs the port the application is served on."
        )
    public_port = _validate_public_port(int(port))
    return DeploymentBinding(
        kind=BINDING_IP_PORT, host=str(address), port=public_port
    )


def _validate_public_port(port: int) -> int:
    """Validate the public port of a route."""
    if not MIN_PUBLIC_PORT <= port <= MAX_PUBLIC_PORT:
        raise DeploymentBindingError(
            f"The port must be between {MIN_PUBLIC_PORT} and {MAX_PUBLIC_PORT}."
        )
    if port in RESERVED_PORTS:
        raise DeploymentBindingError(
            f"The port {port} is owned by the web server of the host; "
            "choose another port."
        )
    return port


def binding_of(deployment) -> DeploymentBinding:
    """The route of a stored deployment.

    Deployments that predate the configurable route only carry a domain
    name, so the missing columns fall back to the name based route on the
    standard web ports.
    """
    kind = str(getattr(deployment, "binding_type", "") or BINDING_DOMAIN)
    port = int(getattr(deployment, "bind_port", 0) or 0)
    host = str(getattr(deployment, "domain", "") or "")
    if kind == BINDING_IP_PORT:
        return DeploymentBinding(kind=BINDING_IP_PORT, host=host, port=port)
    return DeploymentBinding(kind=BINDING_DOMAIN, host=host, port=port)


def local_addresses() -> set[str]:
    """The addresses that are assigned to this host.

    An address based route binds one of them, so the panel can tell the
    operator that an address does not belong to the node before the web
    server refuses to start.
    """
    addresses: set[str] = {"127.0.0.1", "::1"}
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None):
            addresses.add(str(info[4][0]))
    except OSError:
        pass
    # The resolver does not know every address of every interface, so the
    # interfaces themselves are read as well.
    try:
        import fcntl
        import struct

        for _, name in socket.if_nameindex():
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    raw = fcntl.ioctl(
                        probe.fileno(),
                        0x8915,  # SIOCGIFADDR
                        struct.pack("256s", name.encode("utf-8")[:15]),
                    )
                addresses.add(socket.inet_ntoa(raw[20:24]))
            except OSError:
                continue
    except (ImportError, OSError):
        pass
    try:
        with open("/proc/net/if_inet6", "r", encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) < 2:
                    continue
                # The kernel prints the address as 32 hexadecimal digits
                # without the separators, so it is read as raw bytes.
                try:
                    raw = bytes.fromhex(parts[0])
                except ValueError:
                    continue
                if len(raw) != 16:
                    continue
                addresses.add(str(ipaddress.IPv6Address(raw)))
    except OSError:
        pass
    return addresses


def address_is_local(address: str) -> bool:
    """Is the address assigned to this host?"""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if parsed.is_loopback:
        return True
    return str(parsed) in local_addresses()


def port_is_available(address: str, port: int) -> bool:
    """Is the port free on the address?

    A socket that is already bound by another service means that the web
    server could not publish the route.  The check is advisory: the web
    server reports the real error when it reloads.
    """
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((address, port))
    except OSError:
        return False
    return True
