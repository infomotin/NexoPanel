"""The firewall rules of the published routes.

A deployment that is published on a port of its own is only reachable when
the firewall of the host allows that port.  The panel opens the port of the
route when the release is published and closes it again when the route is
released, so the operator does not have to repeat the step in the firewall
tab of the panel.

Only the rules the panel itself opened are closed again.  They carry a
comment that names the deployment, and the release of a route removes the
rule with exactly that comment - a port the operator opened by hand stays
open.

A route on the standard web ports is not affected: those ports belong to
the web server of the host and are managed with the websites of the panel.
"""
from __future__ import annotations

from typing import Any

#: The path of the firewall tool of the host.
UFW_BINARY = "/usr/sbin/ufw"

#: The prefix of the comment of a rule the panel opened for a deployment.
DEPLOYMENT_RULE_PREFIX = "NexoPanel deployment"


def route_rule_comment(deployment_id: int) -> str:
    """The comment of the firewall rule of a deployment route."""
    return f"{DEPLOYMENT_RULE_PREFIX} {int(deployment_id)}"


def _rule_arguments(port: int, comment: str, *, delete: bool) -> list[str]:
    """Build the argument vector of a ufw rule for a port.

    The command is always a program with its arguments - never a shell
    pipeline - and every selector is a literal, so the privileged daemon
    can validate the command without guessing.
    """
    arguments = [UFW_BINARY, "--force", "rule"]
    if delete:
        arguments.extend(["delete", "allow"])
    else:
        arguments.append("allow")
    arguments.extend(
        [
            "proto",
            "tcp",
            "from",
            "any",
            "to",
            "any",
            "port",
            str(int(port)),
            "comment",
            comment,
        ]
    )
    return arguments


async def ensure_route_port_allowed(
    executor: Any,
    *,
    port: int,
    comment: str,
    timeout: int = 60,
) -> bool:
    """Allow the port of a route in the firewall of the host.

    Returns ``True`` when the port may be reached from outside of the host.
    A firewall that already knows the rule accepts the command as well, so
    the function is safe to call for every release of a deployment.
    """
    result = await executor.run_command(
        _rule_arguments(port, comment, delete=False), timeout=timeout
    )
    return bool(result.ok)


async def release_route_port(
    executor: Any,
    *,
    port: int,
    comment: str,
    timeout: int = 60,
) -> bool:
    """Close the port of a route in the firewall of the host.

    Only the rule with the comment of the deployment is removed.  A rule
    that does not exist any more is not an error: the route is closed
    either way.
    """
    result = await executor.run_command(
        _rule_arguments(port, comment, delete=True), timeout=timeout
    )
    if result.ok:
        return True
    message = f"{result.stderr or result.stdout or ''}".lower()
    if (
        "no matching" in message
        or "not found" in message
        or "non-existent" in message
        or "could not delete" in message
        or "skipped" in message
    ):
        # The rule was already gone - the port is closed.
        return True
    return False
