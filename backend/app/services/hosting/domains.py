"""Domain, alias, slug and mount-path rules for the hosting plane.

The panel binds *any* hostname an operator owns.  There is therefore no list
of allowed suffixes: a domain is valid when it is a syntactically correct
RFC 1123 hostname (or a wildcard of one).  Everything that is not a hostname
is rejected, which also removes the characters an nginx directive or a shell
command could be built from.

The rules are deliberately side-effect free so they can be unit-tested and
reused by the API, the provisioner and the verification suite.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

# A single DNS label: 1-63 characters, alphanumeric with inner hyphens.
LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# The punycode prefix of an internationalised top level domain.
IDNA_TLD_PREFIX = "xn--"

# The maximum length of a hostname (RFC 1035).
MAX_DOMAIN_LENGTH = 253

# The maximum length of a single label.
MAX_LABEL_LENGTH = 63

# The longest label of a hostname.
MOUNT_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,127}$")

# The slug identifies the app on the host: it is used in file names, in the
# Linux user name and in the PHP-FPM socket name.
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")

# The kinds of domain binding a site may own.
DOMAIN_BINDING_TYPES = ("alias", "redirect_301", "redirect_302")

# The reserved slugs that must not be handed out to an application.
RESERVED_SLUGS = frozenset(
    {
        "admin",
        "api",
        "apps",
        "default",
        "dns",
        "docs",
        "ftp",
        "mail",
        "nginx",
        "panel",
        "phpmyadmin",
        "root",
        "ssl",
        "system",
        "test",
        "webmail",
        "www",
    }
)

# The characters that may never appear in a hostname.  The label rule
# already rejects them, the explicit list documents the intent and protects
# against a future relaxation of the label rule.
FORBIDDEN_DOMAIN_CHARS = set(" \t\r\n\x00/\\?#@:;,'\"`${}()[]<>&|*")


class DomainError(ValueError):
    """Raised when a hostname, alias or mount path is not acceptable."""


@dataclass(frozen=True)
class DomainBinding:
    """One additional domain of a site."""

    domain: str
    type: str = "alias"

    def payload(self) -> dict[str, str]:
        return {"domain": self.domain, "type": self.type}


def _ascii_label(label: str) -> str:
    """Convert one label to its ASCII (punycode) form."""
    if label.isascii():
        return label.lower()
    try:
        # The IDNA codec applies the IDNA mapping rules (lowercasing, NFKC).
        return label.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise DomainError(f"Invalid internationalised domain label: {label!r}") from exc


def normalize_hostname(value: str, *, allow_wildcard: bool = True) -> str:
    """Normalise a hostname to its canonical lower-case punycode form.

    A wildcard is only allowed as the leftmost label (``*.example.com``).
    """
    raw = (value or "").strip()
    if not raw:
        raise DomainError("A domain is required.")
    if len(raw) > MAX_DOMAIN_LENGTH + 2:
        raise DomainError("The domain is too long.")
    if any(char in FORBIDDEN_DOMAIN_CHARS for char in raw.replace("*.", "")):
        raise DomainError(f"Invalid domain: {value!r}")
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise DomainError(f"Invalid domain: {value!r}")

    raw = raw.rstrip(".")
    if not raw:
        raise DomainError("A domain is required.")

    wildcard = False
    if raw.startswith("*."):
        if not allow_wildcard:
            raise DomainError("A wildcard domain is not allowed here.")
        wildcard = True
        raw = raw[2:]
    elif "*" in raw:
        raise DomainError("A wildcard is only allowed as the leftmost label.")

    if "." not in raw:
        raise DomainError("A domain needs at least two labels.")

    labels = raw.split(".")
    ascii_labels: list[str] = []
    for label in labels:
        if not label:
            raise DomainError(f"Invalid domain: {value!r}")
        try:
            normalized = unicodedata.normalize("NFKC", _ascii_label(label))
        except DomainError:
            raise
        if len(normalized) > MAX_LABEL_LENGTH:
            raise DomainError(f"Invalid domain: {value!r}")
        if not LABEL_RE.match(normalized):
            raise DomainError(f"Invalid domain: {value!r}")
        ascii_labels.append(normalized)

    tld = ascii_labels[-1]
    if tld.isdigit():
        raise DomainError("A top level domain may not be numeric.")
    if len(ascii_labels) < 2:
        raise DomainError("A domain needs at least two labels.")

    domain = ".".join(ascii_labels)
    if len(domain) > MAX_DOMAIN_LENGTH:
        raise DomainError("The domain is too long.")
    return f"*.{domain}" if wildcard else domain


def normalize_domain_alias(value: str, binding_type: str = "alias") -> dict[str, str]:
    """Normalise one domain alias entry."""
    if binding_type not in DOMAIN_BINDING_TYPES:
        raise DomainError(f"Unknown domain binding type: {binding_type!r}")
    domain = normalize_hostname(value)
    if domain.startswith("*."):
        raise DomainError("A wildcard cannot be used as an alias.")
    return {"domain": domain, "type": binding_type}


def normalize_domain_aliases(values: Iterable[dict] | None) -> list[dict[str, str]]:
    """Normalise a list of domain alias entries."""
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in values or []:
        if not isinstance(entry, dict):
            raise DomainError("A domain alias must be an object.")
        domain = str(entry.get("domain") or "").strip()
        binding_type = str(entry.get("type") or "alias").strip() or "alias"
        normalized = normalize_domain_alias(domain, binding_type)
        if normalized["domain"] in seen:
            continue
        seen.add(normalized["domain"])
        result.append(normalized)
    return result


def normalize_mount_path(value: str | None) -> str:
    """Normalise the mount path of a site.

    The path is the prefix under which a site is served (``/`` or ``/api``).
    It may not contain a traversal segment and may not end with a slash.
    """
    raw = (value or "").strip()
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    if not MOUNT_PATH_RE.match(raw):
        raise DomainError(f"Invalid mount path: {value!r}")
    if any(segment == ".." for segment in raw.split("/")):
        raise DomainError("The mount path may not contain '..'.")
    cleaned = "/" + "/".join(
        segment for segment in raw.split("/") if segment not in ("", ".")
    )
    return cleaned or "/"


def normalize_slug(value: str) -> str:
    """Normalise the slug that identifies an app on the host."""
    raw = (value or "").strip().lower()
    if not SLUG_RE.match(raw):
        raise DomainError(
            "A slug must start with a letter and may contain lower-case "
            "letters, digits and hyphens."
        )
    if raw in RESERVED_SLUGS:
        raise DomainError(f"The slug '{raw}' is reserved.")
    return raw


def slug_from_domain(domain: str) -> str:
    """Derive a valid slug from a hostname.

    Internationalised labels are converted to punycode before punctuation is
    mapped to ``-`` so the slug stays stable for every accepted TLD.
    """
    normalized = normalize_hostname(domain)
    base = normalized[2:] if normalized.startswith("*.") else normalized
    base = base.replace(".", "-")
    base = re.sub(r"[^a-z0-9-]+", "-", base)
    base = base.strip("-")
    base = base[:63].strip("-")
    if not base or not base[0].isalpha():
        base = f"app-{base}" if base else "app"
    return normalize_slug(base[:63].strip("-"))


def is_wildcard(domain: str) -> bool:
    """Is this a wildcard domain?"""
    return (domain or "").startswith("*.")


def apex_of(domain: str) -> str:
    """The registrable part of a hostname, without the wildcard label."""
    raw = (domain or "").lower()
    if raw.startswith("*."):
        raw = raw[2:]
    return raw


def domain_collision(
    domain: str,
    *,
    other_domains: Iterable[str] = (),
    aliases: Iterable[dict] | None = None,
    own_domain: str = "",
    own_aliases: Iterable[dict] | None = None,
) -> str | None:
    """Check a hostname against the domains already in use by other sites.

    ``own_domain``/``own_aliases`` describe the site being edited and are
    excluded from the occupied set, so a deployment may keep its current
    primary name while an alias is added or a wildcard binding is refined.

    Returns the conflicting domain or ``None``. A wildcard overlaps every
    hostname strictly below its apex, and a hostname overlaps a wildcard that
    covers it. The apex itself is a distinct SNI name, so ``example.com`` and
    ``*.example.com`` may coexist when they belong to different deployments.
    """
    candidate = normalize_hostname(domain)

    def _covered_by(wildcard_domain: str, host: str) -> bool:
        if not is_wildcard(wildcard_domain):
            return False
        wildcard_apex = apex_of(wildcard_domain)
        host_apex = apex_of(host)
        return host_apex != wildcard_apex and host_apex.endswith("." + wildcard_apex)

    def _overlaps(left: str, right: str) -> bool:
        return (
            left == right
            or _covered_by(left, right)
            or _covered_by(right, left)
        )

    def _normalise_or_skip(value: str) -> str:
        """Normalise a hostname of another site.

        A site of the legacy module may carry a value that is not a
        hostname at all (an IP address with a port, for example). Such a
        value can never collide with a hostname, so it is skipped instead of
        refusing the whole request.
        """
        try:
            return normalize_hostname(value)
        except DomainError:
            return ""

    own = {_normalise_or_skip(own_domain)} if own_domain else set()
    own.discard("")
    own_alias_domains = {
        normalized
        for normalized in (
            _normalise_or_skip(str(entry.get("domain") or ""))
            for entry in (own_aliases or [])
            if entry and entry.get("domain")
        )
        if normalized
    }

    occupied: set[str] = set()
    for existing in other_domains:
        if existing:
            normalized = _normalise_or_skip(existing)
            if normalized and normalized not in own:
                occupied.add(normalized)
    for entry in aliases or []:
        if not entry or not entry.get("domain"):
            continue
        normalized = _normalise_or_skip(str(entry.get("domain") or ""))
        if not normalized or normalized in own or normalized in own_alias_domains:
            continue
        occupied.add(normalized)

    for existing in occupied:
        if _overlaps(existing, candidate):
            return existing
    return None
