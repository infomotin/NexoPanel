"""The packages the repositories of the host offer.

A distribution ships one version of a runtime in its archive (Ubuntu 26.04
carries PHP 8.5, for example), and a third party repository only covers the
releases it has published a build for.  The panel therefore asks APT what the
host really has, instead of assuming that every version of a stack can be
installed on it.

The answer is read with ``apt-cache policy``: it names the candidate of
every package that was asked about, and it stays small enough for the
protocol between the panel and its privileged daemon.  The complete list of
the index would be far larger than a single line of that protocol allows.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

from app.services.executor import NodeExecutor

#: The candidate that APT reports for a package it does not know.
_NO_CANDIDATE = "(none)"

#: The versions of PHP the panel offers to install.
PHP_VERSIONS: tuple[str, ...] = (
    "8.5", "8.4", "8.3", "8.2", "8.1", "8.0", "7.4", "7.3", "7.2", "7.1", "7.0"
)

_PHP_FPM_RE = re.compile(r"^php([0-9]+\.[0-9]+)-fpm$")


async def candidates(
    executor: NodeExecutor, packages: Sequence[str]
) -> dict[str, str]:
    """The candidate version of every package, as APT sees it.

    An empty answer means that the index could not be read: the panel then
    treats the availability of a package as unknown instead of declaring it
    missing.
    """
    wanted = [name for name in dict.fromkeys(packages) if name]
    if not wanted:
        return {}
    res = await executor.run_command(["/usr/bin/apt-cache", "policy", *wanted])
    if not res.ok:
        return {}
    result: dict[str, str] = {}
    current = ""
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")) and line.rstrip().endswith(":"):
            current = line.rstrip()[:-1].strip()
            result.setdefault(current, _NO_CANDIDATE)
            continue
        if current and line.strip().lower().startswith("candidate:"):
            result[current] = line.split(":", 1)[1].strip()
    return result


def is_available(candidates: dict[str, str], package: str) -> bool | None:
    """Can the package be installed?

    ``None`` means that the index could not be read, so the panel does not
    claim that the package is missing.
    """
    if not candidates:
        return None
    candidate = candidates.get(package, _NO_CANDIDATE)
    return bool(candidate) and candidate != _NO_CANDIDATE


def php_versions(candidates: dict[str, str]) -> list[str]:
    """The PHP versions the repositories of the host offer."""
    versions = {
        match.group(1)
        for name, candidate in candidates.items()
        if candidate
        and candidate != _NO_CANDIDATE
        and (match := _PHP_FPM_RE.match(name))
    }
    return sorted(versions, key=lambda value: [int(part) for part in value.split(".")])


def host_description() -> str:
    """The name of the operating system of the host, for a message."""
    try:
        from app.core.os_gate import parse_os_release

        info = parse_os_release()
        return f"{info.pretty_name} ({info.version_id})"
    except Exception:
        return "this host"
