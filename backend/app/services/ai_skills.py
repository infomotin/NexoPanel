"""Built-in skill packs shipped with the AI assistant.

A skill is a short playbook that is injected into the system prompt when the
operator's request matches it, the same way a Claude Code skill works. The
catalog below is the set of packs offered by the "Import Skill Pack" action in
the Skills tab.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class SkillPack:
    """A distributable skill pack."""

    slug: str
    name: str
    description: str
    content: str
    trigger_keywords: tuple[str, ...] = field(default_factory=tuple)
    #: Extra phrases used only by the matcher. The advertised
    #: ``trigger_keywords`` are the documented ones; these broaden detection
    #: so that a paraphrase ("nginx service cannot start") still routes to the
    #: right playbook.
    match_terms: tuple[str, ...] = field(default_factory=tuple)
    #: When true the pack is only injected into website-type sessions
    #: (``chat_type=website``). The pack itself then refuses every request
    #: that is not UI design work and points the operator at a normal chat
    #: session instead.
    website_only: bool = False


SKILL_CATALOG: tuple[SkillPack, ...] = (
    SkillPack(
        slug="aapanel-wordpress",
        name="aaPanel WordPress",
        description=(
            "Create and manage WordPress sites on aaPanel servers. Use this skill when users want to: "
            "deploy new WordPress sites, install/activate themes and plugins via WP-CLI, get site info, "
            "list WordPress sites, manage WordPress installations, or perform any WP-CLI operations. "
            "Also use this skill for: troubleshooting WP deployments, PHP version detection, or "
            "WordPress site management. Trigger keywords: WordPress, WP, deploy WP, install WP, "
            "WP theme, WP plugin, create site."
        ),
        content="""# aaPanel WordPress

Manage WordPress installations on this aaPanel server.

## When to use this skill
Use it whenever the request mentions WordPress (WP): deploying a new site,
installing or activating a theme or plugin, listing sites, reading site
information, or any other WP-CLI operation.

## Preconditions
1. Confirm the target domain and document root with the operator before
   touching anything.
2. Detect the PHP version the site should use (`php -v` on the pool, or the
   site's PHP configuration) and confirm it is >= 7.4.
3. Check whether WP-CLI is installed (`wp --info`). If it is missing, say so
   explicitly instead of guessing.

## Deploying a new site
1. Create the document root under the site's web root and set the ownership
   to the site's run user.
2. Download the latest WordPress core, then create the configuration file
   with the site's database credentials.
3. Install WordPress non-interactively with `wp core install`, passing the
   site URL, title, admin user, admin password and admin e-mail.
4. Point the site at the right PHP version and confirm the site answers over
   HTTP before reporting success.

## Everyday operations
- List sites: enumerate the document roots that contain a `wp-config.php`.
- Site info: `wp core version`, `wp option get siteurl`, `wp plugin list`,
  `wp theme list`.
- Theme/plugin work: `wp theme install <slug> --activate`,
  `wp plugin install <slug> --activate`. Always report the exact command
  you ran.

## Troubleshooting
- White screen: check the PHP error log for the site and confirm the PHP
  version supports the installed plugins.
- Database connection errors: confirm the credentials in `wp-config.php`
  match a database that actually exists.
- Permission problems: the `wp-content` directory must be writable by the
  site's run user.

## Safety
Never install, activate, deactivate or delete a plugin or theme without
stating which one you are about to change. Never run `wp db reset` or drop
a database as part of a repair.
""",
        trigger_keywords=(
            "wordpress", "wp-cli", "wp ", "wp-", "deploy wp", "install wp",
            "wp theme", "wp plugin", "create site", "wordpress site",
        ),
        match_terms=(
            "deploy wordpress", "install wordpress", "wordpress installation",
            "wp core", "wp option", "wp plugin", "wp theme", "activate theme",
            "activate plugin", "site info", "list wordpress sites",
            "manage installation", "wp deployments",
        ),
    ),
    SkillPack(
        slug="aapanel-site-design",
        name="aaPanel Site Design",
        description=(
            "Design a website's UI spec and author a complete static front-end (HTML/CSS/JS) - the model "
            "picks a style, fetches the UI spec, and writes clean static pages. The artifact is a static "
            "file set under the project dir (draft -> generated). Use it to: design a website / landing "
            "page / portfolio / official site / business site / personal site / company homepage / brand "
            "site. Scope: UI design + static front-end ONLY (HTML/CSS/JS). Available in website-type "
            "sessions via the Skills tool (chat_type=website). NOT for: WordPress (use WordPress), "
            "empty/bare sites, deploying user-supplied source code, or any non-UI panel task - these are "
            "refused with a pointer to a chat session (this skill never exits the website session)."
        ),
        content="""# aaPanel Site Design

Produce a complete static front-end (HTML/CSS/JS) for a website.

## When to use this skill
Use it for UI design work: landing pages, portfolios, official sites,
business sites, personal sites, company homepages and brand sites.

## Scope - read this first
This skill covers UI design and the static front-end ONLY:
- HTML structure
- CSS styling
- vanilla JavaScript for interactivity

Do NOT use this skill for:
- WordPress work - use the WordPress skill instead
- empty/bare sites
- deploying user-supplied source code
- any non-UI panel task

For those, refuse and point the operator to a normal chat session instead of
guessing.

## Workflow
1. Pick a style. Decide the visual direction (typography, palette, spacing,
   motion) before writing any markup, and state the choice in one line.
2. Fetch the UI spec for that style.
3. Write the static file set under the project directory, moving from draft
   to generated. Keep the files self-contained and free of build steps.
4. Verify the result renders: check the markup is valid, that every asset
   referenced exists, and that the page is responsive.

## Output expectations
- Semantic HTML with sensible heading order and landmark elements.
- CSS that works without a framework unless the project already uses one.
- JavaScript that is progressive-enhancement only: the page must remain
  usable with scripting disabled.
- No placeholder lorem ipsum in the final output - write real copy.
""",
        trigger_keywords=(
            "design", "landing page", "portfolio", "ui spec", "static front-end",
            "static front end", "html/css/js", "homepage", "brand site",
            "company homepage", "business site", "personal site",
        ),
        match_terms=(
            "design a website", "design website", "official site", "company site",
            "design a landing", "static pages", "front-end", "front end",
            "web design", "ui design", "author a website", "build a landing page",
            "create a portfolio", "business website", "personal website",
        ),
        website_only=True,
    ),
    SkillPack(
        slug="aapanel-website-troubleshoot",
        name="aaPanel Website-Troubleshoot",
        description=(
            "Diagnose and fix aaPanel website access problems and service start failures. Use this skill "
            "when users report: site not opening, 403/404/500/502/503 errors, blank/white page, database "
            "connection errors, nginx or php-fpm start failure, service start failed with no specific "
            "reason, or any site down / access denied. Trigger keywords: site down, website not opening, "
            "website unreachable, 502, 500, 403, 404, blank page, white page, nginx error, php-fpm error, "
            "start failed, database connection failed, connection refused, too many connections, access "
            "denied, site unreachable, service unavailable, bad gateway, site anomaly."
        ),
        content="""# aaPanel Website-Troubleshoot

Diagnose and repair websites that are down or erroring on this aaPanel server.

## When to use this skill
Use it when a site is not opening or returns 403/404/500/502/503, shows a
blank or white page, cannot reach its database, or when nginx or php-fpm
fails to start.

## Diagnostic order
Work from the outside in and report what you find at each step.

1. Is the service up?
   - `systemctl is-active nginx` and `systemctl is-active php-fpm-<version>`
   - If a service failed, read `journalctl -u <unit> -n 100` before
     changing anything.
2. Is the site configured?
   - Confirm the server block exists and is enabled.
   - Confirm the document root exists and is not empty.
3. What does the response actually say?
   - `curl -sS -o /dev/null -w '%{http_code}\\n' http://<domain>`
   - Read the site's error log and the nginx error log.
4. Is the application broken?
   - For 502: the upstream (php-fpm) is down, crashed, or the socket path
     in the vhost does not match the pool configuration.
   - For 500 with a database error: check the credentials and that the
     database server is running.
   - For 403: check the document root, the `index` directive and any
     deny rules.
   - For 404: check the `root`/`server_name` and whether the site was
     actually deployed.
5. Permissions and ownership
   - The document root must be owned by the site's run user and readable by
     nginx.

## Repair rules
- Change one thing at a time and re-test with `curl` after each change.
- Always capture the error output before and after, so the fix is provable.
- Restarting a service is acceptable, but say which one and why.
- Never delete logs, document roots or databases to "fix" a problem.

## Reporting
Finish with a short summary: the root cause, the exact changes made, the
verification request and its status code, and anything left outstanding.
""",
        trigger_keywords=(
            "site down", "website not opening", "website unreachable", "502",
            "500", "403", "404", "blank page", "white page", "nginx error",
            "php-fpm error", "start failed", "database connection failed",
            "connection refused", "too many connections", "access denied",
            "site unreachable", "service unavailable", "bad gateway",
            "site anomaly", "nginx service cannot start", "service status is abnormal",
            "connection failed",
        ),
        match_terms=(
            "cannot start", "can not start", "will not start", "failed to start",
            "service failed", "status is abnormal", "container status is abnormal",
            "is abnormal", "not running", "does not start", "doesn't start",
            "service start failed", "error log", "upstream failed",
            "internal server error", "forbidden", "not found",
            "database error", "connection error", "mysql error",
        ),
    ),
)


def catalog_by_slug() -> dict[str, SkillPack]:
    """Index of the built-in skill packs by slug."""
    return {pack.slug: pack for pack in SKILL_CATALOG}


# Words that carry no meaning when comparing a trigger keyword with a
# request, so "the website is not opening" still matches "website not opening".
_STOPWORDS = frozenset(
    {
        "is", "are", "was", "were", "be", "been", "being", "the", "a", "an",
        "of", "to", "in", "on", "at", "for", "and", "or", "my", "it", "its",
        "this", "that", "with", "by", "from", "as", "if", "then", "so",
        "should", "would", "can", "could", "do", "does", "did", "please",
    }
)


def _normalise(text: str) -> str:
    """Lower-case *text* and reduce it to space-separated alphanumeric words."""
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    return " ".join(cleaned.split())


def _tokens(text: str) -> list[str]:
    normalised = _normalise(text)
    return normalised.split() if normalised else []


def keyword_matches(keyword: str, normalised_text: str, text_tokens: set[str]) -> bool:
    """Does *keyword* appear in the request?

    The comparison is deliberately forgiving: a keyword matches when it
    appears verbatim, or when every significant word of the keyword appears in
    the request. That way "website not opening" matches "the website is not
    opening" without matching a request that merely mentions "website".
    """
    needle = _normalise(keyword)
    if not needle:
        return False
    if needle in normalised_text:
        return True
    needle_tokens = [token for token in needle.split() if token not in _STOPWORDS]
    if not needle_tokens:
        return False
    return all(token in text_tokens for token in needle_tokens)


def is_website_only(skill: object) -> bool:
    """Is *skill* restricted to website-type sessions?

    The flag lives on the catalog entry; an installed skill is matched to its
    catalog entry by slug. A skill that is not part of the catalog (a
    hand-written one) is never website-only.
    """
    slug = str(getattr(skill, "slug", "") or "")
    pack = catalog_by_slug().get(slug)
    if pack is not None:
        return pack.website_only
    return bool(getattr(skill, "website_only", False))


def filter_for_session(packs: list, chat_type: str = "general") -> list:
    """Drop the packs that are not available in this session type.

    The aaPanel Site Design pack is only available in a website-type session
    (``chat_type=website``); everywhere else the assistant must point the
    operator at a website session instead of authoring a site.
    """
    if (chat_type or "general").strip() == "website":
        return list(packs)
    return [pack for pack in packs if not is_website_only(pack)]


def matching_skills(text: str, packs: list) -> list:
    """Return the enabled packs whose trigger keywords appear in *text*.

    Matching is case-insensitive and looks for the trigger keywords as
    substrings, so "MySQL service status is abnormal" matches a pack that
    lists "service status is abnormal".
    """
    normalised = _normalise(text)
    if not normalised:
        return []
    text_tokens = set(normalised.split())

    matched = []
    for pack in packs:
        keywords = list(pack.trigger_keywords or []) + list(getattr(pack, "match_terms", ()) or [])
        for keyword in keywords:
            if keyword_matches(str(keyword), normalised, text_tokens):
                matched.append(pack)
                break
        else:
            # Fall back to the description so a paraphrase still matches.
            for sentence in (pack.description or "").split("."):
                candidate = _normalise(sentence)
                if len(candidate) > 20 and candidate in normalised:
                    matched.append(pack)
                    break
    return matched
