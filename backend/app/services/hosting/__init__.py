"""The application hosting plane.

The modules in this package implement the isolated, multi-tenant hosting of
applications on one host:

* :mod:`app.services.hosting.domains` - the domain, alias, slug and mount
  path rules.
* :mod:`app.services.hosting.spec` - the declarative description of a site.
* :mod:`app.services.hosting.templates` - the renderer of the configuration
  templates.
* :mod:`app.services.hosting.php_fpm` - the per-application PHP-FPM pools.
* :mod:`app.services.hosting.python_app` - the Python virtualenvs and the
  systemd units that run them.
* :mod:`app.services.hosting.ssl` - the ACME certificate lifecycle.
* :mod:`app.services.hosting.databases` - the multi-version MySQL/MariaDB
  instances and the per-application database.
* :mod:`app.services.hosting.provisioner` - the atomic staging, validation
  and rollback of every host change.
* :mod:`app.services.hosting.verification` - the health check suite.
"""
