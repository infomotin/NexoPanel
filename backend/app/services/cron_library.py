"""The built-in script library that ships with the Cron module.

The operator gets a small catalogue of ready-made maintenance scripts (the
same idea as the aaPanel script library): service restarts, status probes and
memory meters. Every entry is a normal, editable script - the library only
provides a useful starting point, the operator is free to change or remove
any of them.

The scripts are intentionally conservative:

* they never use ``rm -rf`` or any destructive file operation,
* they never embed credentials,
* they degrade gracefully when a service is managed by a different unit name
  (``mysql`` vs. ``mariadb``, ``apache2`` vs. ``httpd``).
"""
from __future__ import annotations

from typing import Any

# Each entry: name, script type, return type, remark, content.
BUILTIN_SCRIPTS: tuple[dict[str, Any], ...] = (
    {
        "name": "Restart Nginx",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains done, it indicates success",
        "content": """#!/bin/bash
# Restart the Nginx web server.
# Success: the output contains "done".
systemctl restart nginx
if [ $? -eq 0 ]; then
  echo "done"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Restart MySQL",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains done, it indicates success",
        "content": """#!/bin/bash
# Restart the MySQL/MariaDB database server.
# Success: the output contains "done".
systemctl restart mysql 2>/dev/null || systemctl restart mariadb
if [ $? -eq 0 ]; then
  echo "done"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Get MySQL Status",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains ' dead ', it means it has stopped",
        "content": """#!/bin/bash
# Report the MySQL/MariaDB service status.
# If the output contains " dead " the service has stopped.
if systemctl is-active --quiet mysql || systemctl is-active --quiet mariadb; then
  systemctl status mysql --no-pager 2>/dev/null || systemctl status mariadb --no-pager 2>/dev/null
else
  echo "mysql is dead"
  systemctl status mariadb --no-pager 2>/dev/null || true
fi
""",
    },
    {
        "name": "Get Nginx Status",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains 'stopped', it means it has stopped",
        "content": """#!/bin/bash
# Report the Nginx service status.
# If the output contains "stopped" the service has stopped.
if systemctl is-active --quiet nginx; then
  systemctl status nginx --no-pager 2>/dev/null
else
  echo "nginx is stopped"
fi
""",
    },
    {
        "name": "Reload MySQL",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains done, it indicates success",
        "content": """#!/bin/bash
# Reload the MySQL/MariaDB database server configuration.
# Success: the output contains "done".
systemctl reload mysql 2>/dev/null || systemctl reload mariadb
if [ $? -eq 0 ]; then
  echo "done"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Reload Nginx",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains done, it indicates success",
        "content": """#!/bin/bash
# Reload the Nginx configuration without dropping connections.
# Success: the output contains "done".
systemctl reload nginx
if [ $? -eq 0 ]; then
  echo "done"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Start MySQL",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains Starting, it indicates success",
        "content": """#!/bin/bash
# Start the MySQL/MariaDB database server.
# Success: the output contains "Starting".
systemctl start mysql 2>/dev/null || systemctl start mariadb
if [ $? -eq 0 ]; then
  echo "Starting"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Start Nginx",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains Starting, it indicates success",
        "content": """#!/bin/bash
# Start the Nginx web server.
# Success: the output contains "Starting".
systemctl start nginx
if [ $? -eq 0 ]; then
  echo "Starting"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Restart PHP Service",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains done, it indicates success (version number needs to be entered)",
        "content": """#!/bin/bash
# Restart a PHP-FPM service.
# Success: the output contains "done".
# The version number needs to be entered, for example: php8.3-fpm
PHP_VERSION="${1:-php8.3-fpm}"
systemctl restart "$PHP_VERSION"
if [ $? -eq 0 ]; then
  echo "done"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Overloading PHP Configuration Files",
        "script_type": "bash",
        "return_type": "string",
        "remark": "If the output contains done, it indicates success",
        "content": """#!/bin/bash
# Reload (overload) the PHP configuration files.
# Success: the output contains "done".
# The version number needs to be entered, for example: php8.3-fpm
PHP_VERSION="${1:-php8.3-fpm}"
systemctl reload "$PHP_VERSION" 2>/dev/null || systemctl restart "$PHP_VERSION"
if [ $? -eq 0 ]; then
  echo "done"
else
  echo "failed"
fi
""",
    },
    {
        "name": "Get MySQL Memory Usage",
        "script_type": "python",
        "return_type": "float",
        "remark": "Only mysqld process, Unit (MB)",
        "content": '''#!/usr/bin/env python3
"""Return the resident memory of the mysqld/mariadbd process in MB."""
import os

TARGETS = {"mysqld", "mariadbd"}


def _read_int(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return 0


def total_memory_mb() -> float:
    page_size = os.sysconf("SC_PAGE_SIZE")
    total = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/comm", "r", encoding="utf-8") as handle:
                if handle.read().strip() not in TARGETS:
                    continue
        except OSError:
            continue
        total += _read_int(f"/proc/{entry}/statm") * page_size
    return round(total / (1024 * 1024), 2)


print(total_memory_mb())
''',
    },
    {
        "name": "Get Nginx Memory Usage",
        "script_type": "python",
        "return_type": "float",
        "remark": "Only nginx process, Unit (MB)",
        "content": '''#!/usr/bin/env python3
"""Return the resident memory of every nginx process in MB."""
import os

TARGETS = {"nginx"}


def _read_int(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return 0


def total_memory_mb() -> float:
    page_size = os.sysconf("SC_PAGE_SIZE")
    total = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/comm", "r", encoding="utf-8") as handle:
                if handle.read().strip() not in TARGETS:
                    continue
        except OSError:
            continue
        total += _read_int(f"/proc/{entry}/statm") * page_size
    return round(total / (1024 * 1024), 2)


print(total_memory_mb())
''',
    },
    {
        "name": "Get Apache Memory Usage",
        "script_type": "python",
        "return_type": "float",
        "remark": "Only apache2/httpd process, Unit (MB)",
        "content": '''#!/usr/bin/env python3
"""Return the resident memory of every Apache process in MB."""
import os

TARGETS = {"apache2", "httpd"}


def _read_int(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return 0


def total_memory_mb() -> float:
    page_size = os.sysconf("SC_PAGE_SIZE")
    total = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/comm", "r", encoding="utf-8") as handle:
                if handle.read().strip() not in TARGETS:
                    continue
        except OSError:
            continue
        total += _read_int(f"/proc/{entry}/statm") * page_size
    return round(total / (1024 * 1024), 2)


print(total_memory_mb())
''',
    },
    {
        "name": "Get PHP Memory Usage",
        "script_type": "python",
        "return_type": "float",
        "remark": "Only php-fpm process, Unit (MB)",
        "content": '''#!/usr/bin/env python3
"""Return the resident memory of every PHP-FPM process in MB."""
import os

TARGETS = {"php-fpm", "php-fpm8.3", "php-fpm8.2", "php-fpm8.1", "php-fpm8.4"}


def _read_int(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return 0


def total_memory_mb() -> float:
    page_size = os.sysconf("SC_PAGE_SIZE")
    total = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/comm", "r", encoding="utf-8") as handle:
                if handle.read().strip() not in TARGETS:
                    continue
        except OSError:
            continue
        total += _read_int(f"/proc/{entry}/statm") * page_size
    return round(total / (1024 * 1024), 2)


print(total_memory_mb())
''',
    },
)
