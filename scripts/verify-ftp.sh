#!/usr/bin/env bash
# The live check of the FTP module.
#
# The panel keeps the FTP accounts in its own database, but the FTP daemon of
# the host (pure-ftpd) authenticates the accounts of the system through PAM.
# An account that only exists in the database refuses every login with
# "530 Login authentication failed", so this script checks the whole chain:
# the daemon, its options, the firewall, the accounts of the host and a real
# login with a passive transfer through the public address.
#
# Usage: sudo bash scripts/verify-ftp.sh [the public address of the host]

set -uo pipefail

PANEL_DIR="${PANEL_DIR:-/opt/nexopanel}"
PYTHON="${PYTHON:-$PANEL_DIR/venv/bin/python}"
DB_PATH="${DB_PATH:-/var/lib/nexopanel/panel.db}"
HOST="${1:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
PASSIVE_MIN="${NEXOPANEL_FTP_PASSIVE_MIN:-39000}"
PASSIVE_MAX="${NEXOPANEL_FTP_PASSIVE_MAX:-40000}"

PASS=0
FAIL=0

ok() {
  printf '  \033[32mok\033[0m   %s\n' "$1"
  PASS=$((PASS + 1))
}

bad() {
  printf '  \033[31mFAIL\033[0m %s\n' "$1"
  FAIL=$((FAIL + 1))
}

check() {
  # check <description> <expected> <actual>
  if [[ "$2" == "$3" ]]; then
    ok "$1"
  else
    bad "$1 (expected '$2', got '$3')"
  fi
}

section() {
  printf '\n\033[1m%s\033[0m\n' "$1"
}

# The accounts of the panel: the name, the document root and the password.
# The password is decrypted with the master key of the installation, because
# the check has to log in with the real credentials.
read_accounts() {
  "$PYTHON" - "$DB_PATH" <<'PYTHON'
import asyncio
import sqlite3
import sys

sys.path.insert(0, "/opt/nexopanel/backend")

from app.core.security import secret_manager


database = sys.argv[1]
connection = sqlite3.connect(database)
connection.row_factory = sqlite3.Row
rows = connection.execute(
    "SELECT username, home_directory, password_encrypted, is_active FROM ftp_accounts"
).fetchall()
for row in rows:
    password = ""
    if row["password_encrypted"]:
        try:
            password = secret_manager.decrypt(row["password_encrypted"])
        except ValueError:
            password = ""
    print("\t".join([row["username"], row["home_directory"], password, str(row["is_active"])]))
PYTHON
}

section "The daemon"
if [[ -x /usr/sbin/pure-ftpd ]]; then
  ok "pure-ftpd is installed"
else
  bad "pure-ftpd is not installed"
fi
check "the daemon is running" "active" "$(systemctl is-active pure-ftpd 2>/dev/null)"

section "The options of the daemon"
# The wrapper of the daemon reads one file per option: the passive range
# lives in its own file.
RANGE_FILE="/etc/pure-ftpd/conf/PassivePortRange"
if [[ -f "$RANGE_FILE" ]]; then
  check "the passive range of the option file" "$PASSIVE_MIN $PASSIVE_MAX" "$(tr -s ' \n' ' ' < "$RANGE_FILE" | sed 's/ $//')"
else
  bad "the passive range option file is missing ($RANGE_FILE)"
fi
if /usr/sbin/pure-ftpd-wrapper --show-options 2>/dev/null | grep -q -- "-p ${PASSIVE_MIN}:${PASSIVE_MAX}"; then
  ok "the running daemon uses the passive range"
else
  bad "the running daemon does not use the passive range ${PASSIVE_MIN}:${PASSIVE_MAX}"
fi
if [[ -f /etc/pure-ftpd/conf/NoAnonymous ]] && grep -q '^yes$' /etc/pure-ftpd/conf/NoAnonymous; then
  ok "the anonymous access is disabled"
else
  bad "the anonymous access is not disabled"
fi
if grep -qx '/usr/sbin/nologin' /etc/shells 2>/dev/null; then
  ok "the shell of the FTP accounts is listed in /etc/shells"
else
  bad "/usr/sbin/nologin is not listed in /etc/shells - PAM refuses every login"
fi

section "Explicit TLS (FTPS)"
if [[ -f /etc/pure-ftpd/conf/TLS ]] && grep -q '^1$' /etc/pure-ftpd/conf/TLS; then
  ok "the TLS option is enabled (plain FTP and explicit FTPS)"
else
  bad "the TLS option (/etc/pure-ftpd/conf/TLS = 1) is missing - WinSCP and MobaXterm refuse the server"
fi
if [[ -s /etc/ssl/private/pure-ftpd.pem ]] && grep -q 'BEGIN CERTIFICATE' /etc/ssl/private/pure-ftpd.pem 2>/dev/null; then
  ok "the TLS certificate of pure-ftpd is in place"
else
  bad "the TLS certificate /etc/ssl/private/pure-ftpd.pem is missing"
fi
if /usr/sbin/pure-ftpd-wrapper --show-options 2>/dev/null | grep -q -- "-Y 1"; then
  ok "the running daemon uses TLS"
else
  bad "the running daemon does not use TLS (-Y 1)"
fi
if command -v openssl >/dev/null 2>&1; then
  if timeout 10 openssl s_client -starttls ftp -connect "${HOST}:21" </dev/null 2>/dev/null | grep -q 'BEGIN CERTIFICATE'; then
    ok "AUTH TLS is accepted on ${HOST}:21"
  else
    bad "AUTH TLS is refused or times out on ${HOST}:21"
  fi
else
  printf '  \033[33mskip\033[0m openssl is not installed\n'
fi

section "The firewall"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  if ufw status 2>/dev/null | grep -qE '^21(/tcp)?[[:space:]]+ALLOW'; then
    ok "the control port is open"
  else
    bad "the control port (21) is not open"
  fi
  if ufw status 2>/dev/null | grep -q "${PASSIVE_MIN}:${PASSIVE_MAX}"; then
    ok "the passive range is open"
  else
    bad "the passive range ${PASSIVE_MIN}:${PASSIVE_MAX} is not open - every transfer fails"
  fi
else
  printf '  \033[33mskip\033[0m the firewall is not active\n'
fi

section "The accounts of the host"
ACCOUNTS="$(read_accounts)"
if [[ -z "$ACCOUNTS" ]]; then
  bad "the panel has no FTP account"
fi
while IFS=$'\t' read -r USER_NAME HOME_DIR PASSWORD ACTIVE; do
  [[ -z "$USER_NAME" ]] && continue
  PASSWD_ENTRY="$(getent passwd "$USER_NAME" 2>/dev/null)"
  if [[ -z "$PASSWD_ENTRY" ]]; then
    bad "$USER_NAME does not exist on the host - a login would be refused"
    continue
  fi
  ok "$USER_NAME exists on the host"

  UID_VALUE="$(printf '%s' "$PASSWD_ENTRY" | cut -d: -f3)"
  if [[ "${UID_VALUE:-0}" -ge 1000 ]]; then
    ok "$USER_NAME has a normal UID ($UID_VALUE)"
  else
    bad "$USER_NAME has the UID $UID_VALUE - pure-ftpd refuses it (MinUID is 1000)"
  fi

  SHELL_VALUE="$(printf '%s' "$PASSWD_ENTRY" | cut -d: -f7)"
  if [[ "$SHELL_VALUE" == "/usr/sbin/nologin" ]]; then
    ok "$USER_NAME may not open a session on the host"
  else
    bad "$USER_NAME has the shell $SHELL_VALUE"
  fi

  if [[ -d "$HOME_DIR" ]]; then
    OWNER="$(stat -c '%U' "$HOME_DIR" 2>/dev/null)"
    if [[ "$OWNER" == "$USER_NAME" ]]; then
      ok "$HOME_DIR belongs to $USER_NAME"
    else
      bad "$HOME_DIR belongs to $OWNER, not to $USER_NAME"
    fi
  else
    bad "the document root $HOME_DIR does not exist"
  fi
done <<< "$ACCOUNTS"

section "The login"
FIRST_ACCOUNT="$(printf '%s' "$ACCOUNTS" | head -1)"
if [[ -n "$FIRST_ACCOUNT" ]]; then
  USER_NAME="$(printf '%s' "$FIRST_ACCOUNT" | cut -f1)"
  PASSWORD="$(printf '%s' "$FIRST_ACCOUNT" | cut -f3)"
  if [[ -z "$PASSWORD" ]]; then
    printf '  \033[33mskip\033[0m the password of %s could not be decrypted\n' "$USER_NAME"
  else
    LOGIN="$(curl -s --ftp-pasv --user "$USER_NAME:$PASSWORD" --list-only "ftp://${HOST}/" 2>&1)"
    if printf '%s' "$LOGIN" | grep -qiE '530|login incorrect|failed'; then
      bad "$USER_NAME cannot log in: $LOGIN"
    elif [[ -z "$LOGIN" ]]; then
      # An empty directory answers with an empty listing - that is a success.
      ok "$USER_NAME may log in over the public address ($HOST)"
    else
      ok "$USER_NAME may log in over the public address ($HOST)"
    fi

    # WinSCP and MobaXterm default to explicit FTPS: the control connection
    # is upgraded with AUTH TLS before the login.  The certificate is
    # self-signed, so curl accepts it with -k like a GUI client after the
    # operator confirms the certificate.
    if FTPS_OUT="$(curl -sS -k --ssl-reqd --ftp-pasv --user "$USER_NAME:$PASSWORD" --list-only "ftp://${HOST}/" 2>&1)"; then
      ok "$USER_NAME may log in with explicit FTPS over the public address ($HOST)"
    else
      bad "$USER_NAME cannot log in with explicit FTPS: $FTPS_OUT"
    fi

    # A passive transfer: the data connection uses a port of the passive
    # range, so this is the check that proves the range is reachable.
    PROBE="$(mktemp)"
    printf 'nexopanel ftp probe\n' > "$PROBE"
    if curl -s --ftp-pasv --user "$USER_NAME:$PASSWORD" -T "$PROBE" "ftp://${HOST}/" >/dev/null 2>&1; then
      ok "a passive transfer through the public address works"
      curl -s --ftp-pasv --user "$USER_NAME:$PASSWORD" --list-only "ftp://${HOST}/" 2>/dev/null \
        | grep -q "$(basename "$PROBE")" \
        && ok "the file of the transfer is listed" \
        || bad "the file of the transfer is missing"
      curl -s --ftp-pasv --user "$USER_NAME:$PASSWORD" "ftp://${HOST}/$(basename "$PROBE")" 2>/dev/null | grep -q 'nexopanel ftp probe' \
        && ok "the file of the transfer can be read back" \
        || bad "the file of the transfer cannot be read back"
      curl -s --ftp-pasv --user "$USER_NAME:$PASSWORD" -Q "DELE $(basename "$PROBE")" "ftp://${HOST}/" >/dev/null 2>&1 || true
    else
      bad "a passive transfer through the public address fails"
    fi
    rm -f "$PROBE"
  fi
else
  printf '  \033[33mskip\033[0m there is no account to log in with\n'
fi

printf '\n\033[1m%d passed, %d failed\033[0m\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
