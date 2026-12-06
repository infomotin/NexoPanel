#!/usr/bin/python3
"""ACME DNS-01 hook used by certbot for wildcard certificates.

certbot calls the hook twice::

    panel-acme-dns-hook auth    # create the TXT record
    panel-acme-dns-hook cleanup  # remove the TXT record again

The challenge value and the domain are handed over through the environment
variables certbot sets (``CERTBOT_DOMAIN`` / ``CERTBOT_VALIDATION``).  The
provider credentials are read from a root-only file that the panel writes;
the hook therefore never receives a secret on the command line and never
writes it into the process list.

The script only uses the Python standard library so it can be executed with
the system interpreter, independently of the panel's virtual environment.
"""
from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.request

CREDENTIALS_FILE = os.environ.get(
    "NEXOPANEL_ACME_CREDENTIALS", "/etc/nexopanel/acme/dns-credentials.json"
)
STATE_DIR = os.environ.get("NEXOPANEL_ACME_STATE_DIR", "/etc/nexopanel/acme/state")
HTTP_TIMEOUT = 30


def fail(message: str) -> "NoReturn":  # type: ignore[valid-type]
    sys.stderr.write(f"panel-acme-dns-hook: {message}\n")
    raise SystemExit(1)


def api_request(
    url: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict]:
    """Perform an authenticated JSON request against a DNS provider API."""
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=body, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    context = ssl.create_default_context()
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT, context=context) as response:
            raw = response.read()
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        fail(f"the DNS provider answered {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        fail(f"the DNS provider cannot be reached: {exc.reason}")
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        fail("the DNS provider returned an invalid JSON document")
    if not isinstance(data, dict):
        data = {"result": data}
    return status, data


def root_domain(domain: str, override: str = "") -> str:
    """The registrable zone of a hostname."""
    if override:
        return override.strip().lower().lstrip(".")
    host = domain.lower().lstrip("*.")
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def record_name(domain: str, zone: str) -> str:
    host = domain.lower().lstrip("*.")
    if host == zone:
        return "_acme-challenge"
    return f"_acme-challenge.{host}"


def cloudflare_create(token: str, domain: str, zone_override: str, value: str) -> str:
    zone = root_domain(domain, zone_override)
    status, data = api_request(
        f"https://api.cloudflare.com/client/v4/zones?name={zone}", token
    )
    results = data.get("result") or []
    if not results:
        fail(f"no Cloudflare zone was found for {zone}")
    zone_id = str(results[0].get("id", ""))
    name = record_name(domain, zone)
    status, data = api_request(
        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records",
        token,
        method="POST",
        payload={"type": "TXT", "name": name, "content": value, "ttl": 120},
    )
    if not data.get("success", True):
        fail(f"Cloudflare refused the TXT record: {json.dumps(data.get('errors'))[:300]}")
    record = data.get("result") or {}
    return f"cloudflare:{zone_id}:{record.get('id', '')}"


def cloudflare_delete(token: str, domain: str, zone_override: str, record_id: str) -> None:
    parts = record_id.split(":")
    if len(parts) != 3 or parts[0] != "cloudflare":
        return
    zone_id, rec_id = parts[1], parts[2]
    api_request(
        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{rec_id}",
        token,
        method="DELETE",
    )


def digitalocean_create(token: str, domain: str, zone_override: str, value: str) -> str:
    zone = root_domain(domain, zone_override)
    name = record_name(domain, zone)
    if name.endswith(f".{zone}"):
        name = name[: -len(f".{zone}")]
    status, data = api_request(
        f"https://api.digitalocean.com/v2/domains/{zone}/records",
        token,
        method="POST",
        payload={"type": "TXT", "name": name, "data": value, "ttl": 120},
    )
    record = data.get("domain_record") or {}
    return f"digitalocean:{zone}:{record.get('id', '')}"


def digitalocean_delete(token: str, domain: str, zone_override: str, record_id: str) -> None:
    parts = record_id.split(":")
    if len(parts) != 3 or parts[0] != "digitalocean":
        return
    zone, rec_id = parts[1], parts[2]
    api_request(
        f"https://api.digitalocean.com/v2/domains/{zone}/records/{rec_id}",
        token,
        method="DELETE",
    )


def load_credentials() -> tuple[str, dict[str, str]]:
    try:
        with open(CREDENTIALS_FILE, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        fail(f"the DNS credentials {CREDENTIALS_FILE} do not exist")
    except (OSError, ValueError) as exc:
        fail(f"the DNS credentials cannot be read: {exc}")
    if not isinstance(document, dict):
        fail("the DNS credentials are malformed")
    provider = str(document.get("provider", ""))
    credentials = document.get("credentials") or {}
    if provider not in ("cloudflare", "digitalocean"):
        fail(f"unsupported DNS provider: {provider!r}")
    if not isinstance(credentials, dict):
        fail("the DNS credentials are malformed")
    return provider, {str(key): str(value) for key, value in credentials.items()}


def state_path(domain: str) -> str:
    safe = "".join(char if char.isalnum() or char in "-." else "_" for char in domain)
    return os.path.join(STATE_DIR, f"{safe}.json")


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("auth", "cleanup"):
        fail("usage: panel-acme-dns-hook <auth|cleanup>")
    action = argv[1]
    domain = os.environ.get("CERTBOT_DOMAIN", "").strip().lower()
    if not domain:
        fail("certbot did not provide CERTBOT_DOMAIN")
    validation = os.environ.get("CERTBOT_VALIDATION", "").strip()
    if action == "auth" and not validation:
        fail("certbot did not provide CERTBOT_VALIDATION")

    provider, credentials = load_credentials()
    token = credentials.get("api_token", "")
    if not token:
        fail("the DNS credentials do not contain an API token")
    zone_override = credentials.get("zone", "")

    if action == "cleanup":
        path = state_path(domain)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                record_id = json.load(handle).get("record_id", "")
        except (OSError, ValueError):
            record_id = ""
        if record_id:
            if provider == "cloudflare":
                cloudflare_delete(token, domain, zone_override, record_id)
            else:
                digitalocean_delete(token, domain, zone_override, record_id)
        try:
            os.unlink(path)
        except OSError:
            pass
        return 0

    if provider == "cloudflare":
        record_id = cloudflare_create(token, domain, zone_override, validation)
    else:
        record_id = digitalocean_create(token, domain, zone_override, validation)

    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    path = state_path(domain)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"record_id": record_id, "domain": domain}, handle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
