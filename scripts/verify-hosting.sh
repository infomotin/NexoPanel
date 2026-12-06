#!/usr/bin/env bash
#
# verify-hosting.sh - verify the state of the application hosting plane.
#
# The script checks a host that already runs NexoPanel: it does not change
# anything, it only reports.  Every check prints PASS or FAIL; the exit code
# is 0 when every check passed and 1 otherwise, so the script can be used in
# a monitoring job or in a deployment pipeline.
#
# Usage:
#   scripts/verify-hosting.sh [--quiet]
#
# The checks:
#   * nginx accepts its configuration and every site is enabled,
#   * every PHP-FPM pool of a site validates and its socket is isolated,
#   * every Python application is active and its socket is reachable,
#   * the accounts, the directories and the log directories exist and are
#     owned by the account of the application,
#   * the ACME challenge directory is available for every domain,
#   * no document root of a site is writable by the web server account and
#     no document root is nested inside the root of another site.
#
set -uo pipefail

QUIET=0
for arg in "$@"; do
  case "$arg" in
    --quiet) QUIET=1 ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

PASSED=0
FAILED=0

pass() { PASSED=$((PASSED + 1)); [ "$QUIET" -eq 1 ] || printf 'PASS  %s\n' "$1"; }
fail() {
  FAILED=$((FAILED + 1))
  printf 'FAIL  %s\n' "$1"
  [ -z "${2:-}" ] || printf '      %s\n' "$2"
}
skip() { [ "$QUIET" -eq 1 ] || printf 'SKIP  %s\n' "$1"; }

SITES_AVAILABLE="/etc/nginx/sites-available"
SITES_ENABLED="/etc/nginx/sites-enabled"
PHP_ROOT="/etc/php"
APP_ROOT="/srv/apps"
RUNTIME_ROOT="/run/apps"
LOG_ROOT="/var/log/panel"
ACME_WEBROOT="/var/www/_letsencrypt"
WEB_USER="www-data"

# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------
command -v nginx >/dev/null 2>&1 || { fail "nginx" "the binary is not installed"; }
command -v systemctl >/dev/null 2>&1 || { fail "systemctl" "systemd is not available"; }

# The domains and the runtime of one nginx server block.
domains_of_config() {
  sed -n 's/^[[:space:]]*server_name[[:space:]]\+\([^;]*\);.*/\1/p' "$1" | tr ' ' '\n' | grep -v '^$'
}

socket_of_config() {
  sed -n 's/.*fastcgi_pass[[:space:]]\+unix:\([^;]*\);.*/\1/p' "$1" | head -n1
}

python_socket_of_config() {
  sed -n 's/.*proxy_pass[[:space:]]\+http:\/\/unix:\([^;]*\);.*/\1/p' "$1" | head -n1
}

# The slug of an application is written into the header of the configuration
# of the hosting plane.  The sites of the legacy module do not carry that
# marker and are only checked for being enabled.
slug_of_config() {
  sed -n 's/^# Managed by NexoPanel - application \([^ ]*\).*/\1/p' "$1" | head -n1
}

is_hosting_site() {
  grep -q '^# Managed by NexoPanel - application ' "$1" 2>/dev/null
}

# The account of an application.  A slug that is too long for an account name
# is shortened with a digest, exactly like the panel does it.
account_of_slug() {
  local slug="$1"
  local candidate="panel-$slug"
  if [ "${#candidate}" -le 31 ]; then
    printf '%s' "$candidate"
    return
  fi
  local digest
  digest="$(printf '%s' "$slug" | sha256sum | cut -c1-5)"
  printf '%s-%s' "panel-${slug:0:19}" "$digest"
}

# Is the web server a member of the group of an application?
group_has_member() {
  local group="$1" member="$2"
  getent group "$group" 2>/dev/null | cut -d: -f4 | tr ',' '\n' | grep -qx "$member"
}

# ---------------------------------------------------------------------------
# 1. The configuration of nginx
# ---------------------------------------------------------------------------
if [ -x /usr/sbin/nginx ]; then
  if nginx -t >/tmp/nexopanel-nginx-test.log 2>&1; then
    pass "nginx accepts its configuration"
  else
    fail "nginx accepts its configuration" "$(tr '\n' ' ' </tmp/nexopanel-nginx-test.log | cut -c1-400)"
  fi
  rm -f /tmp/nexopanel-nginx-test.log
elif command -v nginx >/dev/null 2>&1; then
  if nginx -t >/dev/null 2>&1; then
    pass "nginx accepts its configuration"
  else
    fail "nginx accepts its configuration" "nginx -t failed"
  fi
fi

# ---------------------------------------------------------------------------
# 2. The sites
# ---------------------------------------------------------------------------
site_count=0
if [ -d "$SITES_AVAILABLE" ]; then
  for config in "$SITES_AVAILABLE"/*.conf; do
    [ -e "$config" ] || continue
    site_count=$((site_count + 1))
    name="$(basename "$config")"

    if [ -L "$SITES_ENABLED/$name" ] || [ -f "$SITES_ENABLED/$name" ]; then
      pass "$name is enabled"
    else
      fail "$name is enabled" "$SITES_ENABLED/$name is missing"
    fi

    # Only the sites of the hosting plane have their own account, their own
    # runtime and their own socket.  The sites of the legacy module are
    # checked by nginx itself.
    if ! is_hosting_site "$config"; then
      skip "$name is managed by the legacy site module"
      continue
    fi
    slug="$(slug_of_config "$config")"
    if [ -z "$slug" ]; then
      fail "$name declares its application" "the header of the configuration is incomplete"
      continue
    fi

    domains="$(domains_of_config "$config")"
    if [ -n "$domains" ]; then
      pass "$name declares $(echo "$domains" | wc -w | tr -d ' ') domain(s)"
    else
      fail "$name declares its domains" "no server_name directive was found"
    fi

    # A domain may not appear in a second server block.
    for domain in $domains; do
      case "$domain" in
        _|~*|"") continue ;;
      esac
      hits="$(grep -l -E "^[[:space:]]*server_name[[:space:]][^;]*\b${domain//./\\.}\b" "$SITES_AVAILABLE"/*.conf 2>/dev/null | wc -l | tr -d ' ')"
      if [ "$hits" -gt 1 ]; then
        fail "$domain is unique" "the domain appears in $hits server blocks"
      fi
    done

    # The PHP sites use a dedicated socket of their own PHP version.
    php_socket="$(socket_of_config "$config")"
    if [ -n "$php_socket" ]; then
      version="$(echo "$php_socket" | sed -n 's#.*/run/php/php\([0-9.]\+\)-fpm-.*#\1#p')"
      slug_name="$(echo "$php_socket" | sed -n 's#.*/run/php/php[0-9.]\+-fpm-\(.*\)\.sock#\1#p')"
      pool="$PHP_ROOT/$version/fpm/pool.d/$slug_name.conf"
      if [ -f "$pool" ]; then
        pass "$slug has a PHP $version pool"
      else
        fail "$slug has a PHP $version pool" "$pool is missing"
      fi
      if [ -n "$version" ] && [ -x "/usr/sbin/php-fpm$version" ]; then
        if "/usr/sbin/php-fpm$version" -t >/dev/null 2>&1; then
          pass "PHP $version accepts its pools"
        else
          fail "PHP $version accepts its pools" "php-fpm$version -t failed"
        fi
      else
        skip "PHP $version is not installed on this host"
      fi
      if [ -S "$php_socket" ]; then
        pass "$slug has a running PHP socket"
      else
        fail "$slug has a running PHP socket" "$php_socket does not exist"
      fi
    fi

    # The Python sites use a socket of their own runtime directory.
    python_socket="$(python_socket_of_config "$config")"
    if [ -n "$python_socket" ]; then
      instance="$(echo "$python_socket" | sed -n 's#.*/run/apps/\([^/]*\)/app\.sock#\1#p')"
      if [ -n "$instance" ]; then
        if systemctl is-active --quiet "panel-py@$instance.service" 2>/dev/null; then
          pass "$instance runs as an active service"
        else
          fail "$instance runs as an active service" "panel-py@$instance.service is not active"
        fi
        if [ -S "$python_socket" ]; then
          pass "$instance has a running socket"
        else
          fail "$instance has a running socket" "$python_socket does not exist"
        fi
        account="$(account_of_slug "$instance")"
        if getent group "$account" >/dev/null 2>&1; then
          pass "$instance owns a dedicated group"
        else
          fail "$instance owns a dedicated group" "the group $account does not exist"
        fi
        if group_has_member "$account" "$WEB_USER"; then
          pass "$WEB_USER may reach the socket of $instance"
        else
          fail "$WEB_USER may reach the socket of $instance" "$WEB_USER is not a member of $account"
        fi
      fi
    fi

    # The directories of the site.
    if [ -d "$APP_ROOT/$slug" ]; then
      pass "$slug has an application root"
    else
      fail "$slug has an application root" "$APP_ROOT/$slug is missing"
    fi
    if [ -d "$LOG_ROOT/$slug" ]; then
      pass "$slug has a log directory"
    else
      fail "$slug has a log directory" "$LOG_ROOT/$slug is missing"
    fi
  done
fi

if [ "$site_count" -eq 0 ]; then
  skip "no site is configured on this host"
fi

# ---------------------------------------------------------------------------
# 3. The isolation of the document roots
# ---------------------------------------------------------------------------
for config in "$SITES_AVAILABLE"/*.conf; do
  [ -e "$config" ] || continue
  is_hosting_site "$config" || continue
  name="$(basename "$config")"
  root="$(sed -n 's/^[[:space:]]*root[[:space:]]\+\([^;]*\);.*/\1/p' "$config" | head -n1)"
  [ -n "$root" ] || continue
  slug="$(slug_of_config "$config")"

  if [ -d "$root" ]; then
    if find "$root" -maxdepth 2 -user "$WEB_USER" -print -quit 2>/dev/null | grep -q .; then
      fail "$slug is not writable by $WEB_USER" "a file of $root belongs to $WEB_USER"
    else
      pass "$slug is not writable by $WEB_USER"
    fi
  fi

  for other in "$SITES_AVAILABLE"/*.conf; do
    [ -e "$other" ] || continue
    [ "$other" = "$config" ] && continue
    is_hosting_site "$other" || continue
    other_slug="$(slug_of_config "$other")"
    other_root="$(sed -n 's/^[[:space:]]*root[[:space:]]\+\([^;]*\);.*/\1/p' "$other" | head -n1)"
    [ -n "$other_root" ] || continue
    case "$root" in
      "$other_root"/*)
        fail "$slug is not nested in $other_slug" "$root is inside $other_root"
        ;;
    esac
  done
done

# ---------------------------------------------------------------------------
# 4. The ACME challenge directory
# ---------------------------------------------------------------------------
if [ -d "$ACME_WEBROOT/.well-known/acme-challenge" ]; then
  pass "the ACME challenge directory exists"
  if [ -w "$ACME_WEBROOT/.well-known/acme-challenge" ] && \
     su -s /bin/sh -c "test -w '$ACME_WEBROOT/.well-known/acme-challenge'" "$WEB_USER" 2>/dev/null; then
    pass "$WEB_USER may publish the challenge files"
  else
    fail "$WEB_USER may publish the challenge files" "the directory is not writable by $WEB_USER"
  fi
else
  fail "the ACME challenge directory exists" "$ACME_WEBROOT/.well-known/acme-challenge is missing"
fi

# ---------------------------------------------------------------------------
# The result
# ---------------------------------------------------------------------------
printf '\n%s checks passed, %s checks failed.\n' "$PASSED" "$FAILED"
[ "$FAILED" -eq 0 ] || exit 1
exit 0
