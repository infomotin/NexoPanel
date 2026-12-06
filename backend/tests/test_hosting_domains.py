from __future__ import annotations

import pytest

from app.services.hosting.domains import (
    DomainBinding,
    DomainError,
    apex_of,
    domain_collision,
    is_wildcard,
    normalize_domain_alias,
    normalize_domain_aliases,
    normalize_hostname,
    normalize_mount_path,
    normalize_slug,
    slug_from_domain,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("EXAMPLE.COM", "example.com"),
        ("  a.b.c.Example.com.  ", "a.b.c.example.com"),
        ("example.net", "example.net"),
        ("example.org.uk", "example.org.uk"),
        ("example.com.bd", "example.com.bd"),
        ("my-site.io", "my-site.io"),
        ("xn--bcher-kva.example.com", "xn--bcher-kva.example.com"),
        ("*.example.com", "*.example.com"),
        ("*.127.0.0.1.nip.io", "*.127.0.0.1.nip.io"),
    ],
)
def test_any_syntactically_valid_hostname_is_accepted(raw: str, expected: str):
    assert normalize_hostname(raw) == expected


def test_internationalised_domains_are_normalised_to_punycode():
    assert normalize_hostname("bücher.example.com") == "xn--bcher-kva.example.com"
    assert normalize_hostname("*.bücher.example.com") == "*.xn--bcher-kva.example.com"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "localhost",
        "-bad.example.com",
        "bad-.example.com",
        "bad example.com",
        "example..com",
        "exa$mple.com",
        "example.com/evil",
        "example.com#fragment",
        "example.com:8080",
        "example.com;touch /tmp/pwn",
        "$(whoami).example.com",
        "example.com\x00.evil",
        "*middle*.example.com",
        "https://example.com",
        "123.456",
        "*.localhost",
        "a" * 64 + ".example.com",
        ("b" * 200 + ".") * 2 + "example.com",
    ],
)
def test_invalid_or_injectable_hostnames_are_rejected(raw: str):
    with pytest.raises(DomainError):
        normalize_hostname(raw)


def test_only_a_leading_label_may_be_a_wildcard():
    assert normalize_hostname("*.Example.com") == "*.example.com"
    with pytest.raises(DomainError):
        normalize_hostname("*.*.example.com")
    with pytest.raises(DomainError):
        normalize_hostname("www.*.example.com")


def test_wildcards_are_refused_for_aliases():
    entry = normalize_domain_alias("www.example.com", "alias")
    assert entry == {"domain": "www.example.com", "type": "alias"}

    with pytest.raises(DomainError):
        normalize_domain_alias("*.example.com", "redirect_301")


@pytest.mark.parametrize("binding_type", ["alias", "redirect_301", "redirect_302"])
def test_every_supported_alias_type_is_accepted(binding_type: str):
    assert normalize_domain_alias("www.example.com", binding_type)["type"] == binding_type

    with pytest.raises(DomainError):
        normalize_domain_alias("www.example.com", "meta_refresh")


def test_alias_lists_are_normalised_deduplicated_and_case_insensitive():
    aliases = normalize_domain_aliases(
        [
            {"domain": "WWW.Example.com", "type": "alias"},
            {"domain": "www.example.com.", "type": "redirect_301"},
            {"domain": "docs.example.com", "type": "redirect_302"},
            {"domain": "app.example.com"},
        ]
    )

    assert aliases == [
        {"domain": "www.example.com", "type": "alias"},
        {"domain": "docs.example.com", "type": "redirect_302"},
        {"domain": "app.example.com", "type": "alias"},
    ]
    assert normalize_domain_aliases(None) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "/"),
        ("", "/"),
        ("/", "/"),
        ("/api", "/api"),
        ("api", "/api"),
        ("/api/", "/api"),
        ("/apps/shop/v1", "/apps/shop/v1"),
        ("/a-b_c.d", "/a-b_c.d"),
        ("/", "/"),
    ],
)
def test_mount_paths_are_canonicalised(raw: str | None, expected: str):
    assert normalize_mount_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "/../etc/passwd",
        "/api/../../etc",
        "/api/./../../../root",
        "/with space",
        "/nginx{\n}",
        "/back\\slash",
        "/x" * 129,
    ],
)
def test_unsafe_mount_paths_are_rejected(raw: str):
    with pytest.raises(DomainError):
        normalize_mount_path(raw)


def test_slugs_are_normalised_and_reserved_names_are_refused():
    assert normalize_slug("  MyShop-42 ") == "myshop-42"

    for reserved in ("admin", "api", "panel", "root", "www", "mail"):
        with pytest.raises(DomainError):
            normalize_slug(reserved)

    for invalid in ("", "1st-app", "-lead", "under_score", "sp ace", "UPPER/../x"):
        with pytest.raises(DomainError):
            normalize_slug(invalid)


def test_slugs_can_be_derived_from_any_domain():
    assert slug_from_domain("www.my-shop.example.com") == "www-my-shop-example-com"
    assert slug_from_domain("*.bücher.example") == "xn--bcher-kva-example"
    assert slug_from_domain("127.0.0.1.nip.io") == "app-127-0-0-1-nip-io"


def test_wildcard_helpers_only_describe_the_leftmost_label():
    assert is_wildcard("*.example.com")
    assert not is_wildcard("www.example.com")
    assert apex_of("*.example.com") == "example.com"
    assert apex_of("a.b.example.com") == "a.b.example.com"


def test_exact_domain_collisions_are_detected_across_all_bindings():
    other = ["api.example.com"]
    aliases = [{"domain": "cdn.example.com", "type": "alias"}]

    assert (
        domain_collision(
            "API.example.com",
            other_domains=other,
            aliases=aliases,
        )
        == "api.example.com"
    )
    assert (
        domain_collision(
            "cdn.example.com",
            other_domains=other,
            aliases=aliases,
        )
        == "cdn.example.com"
    )
    assert (
        domain_collision(
            "new.example.com",
            other_domains=other,
            aliases=aliases,
        )
        is None
    )


def test_a_wildcard_only_collides_with_names_below_its_apex():
    assert domain_collision("a.example.com", other_domains=["*.example.com"])
    assert domain_collision("a.b.example.com", other_domains=["*.example.com"])
    assert domain_collision("*.example.com", other_domains=["api.example.com"])

    # The apex itself is a separate SNI name, so it may coexist with a
    # wildcard owned by another deployment.
    assert domain_collision("example.com", other_domains=["*.example.com"]) is None
    assert domain_collision("*.example.com", other_domains=["example.com"]) is None

    # A longer apex is not below the wildcard.
    assert domain_collision("notexample.com", other_domains=["*.example.com"]) is None

    # A wildcard below the apex still falls entirely inside the parent
    # wildcard's namespace, so the two server names overlap.
    assert domain_collision("*.api.example.com", other_domains=["*.example.com"])


def test_a_site_may_be_rebound_without_colliding_with_itself():
    assert (
        domain_collision(
            "app.example.com",
            other_domains=["other.example.com"],
            aliases=[{"domain": "old.example.com", "type": "alias"}],
            own_domain="app.example.com",
            own_aliases=[{"domain": "www.example.com", "type": "alias"}],
        )
        is None
    )

    # The site's own bindings are excluded rather than treated as foreign
    # occupants, so an edit round-trip keeps the current primary/alias.
    assert (
        domain_collision(
            "www.example.com",
            other_domains=[],
            own_domain="app.example.com",
            own_aliases=[{"domain": "www.example.com", "type": "alias"}],
        )
        is None
    )

    # The same names really do belong to another deployment when they are
    # not declared as this site's own bindings.
    assert (
        domain_collision(
            "www.example.com",
            other_domains=["www.example.com"],
            own_domain="app.example.com",
        )
        == "www.example.com"
    )


def test_domain_binding_payload_shape_is_stable():
    assert DomainBinding("www.example.com").payload() == {
        "domain": "www.example.com",
        "type": "alias",
    }
    assert DomainBinding("old.example.com", "redirect_302").payload() == {
        "domain": "old.example.com",
        "type": "redirect_302",
    }
