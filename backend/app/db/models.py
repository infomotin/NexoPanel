"""SQLAlchemy 2.0 ORM models for NexoPanel control-plane metadata."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Role(Base):
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    description: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    permissions: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    users: Mapped[list[User]] = relationship("User", back_populates="role")


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    totp_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    recovery_codes_hashed: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    role: Mapped[Role] = relationship("Role", back_populates="users", lazy="joined")


class AuditLog(Base):
    """Immutable, append-only audit log for all mutating actions."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    actor_username: Mapped[str] = mapped_column(String(64), default="system", nullable=False)
    source_ip: Mapped[str] = mapped_column(String(64), default="127.0.0.1", nullable=False)
    permission: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    target_resource: Mapped[str] = mapped_column(String(255), nullable=False)
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="success", nullable=False)


class PanelSetting(Base):
    __tablename__ = "panel_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Website(Base):
    __tablename__ = "websites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    document_root: Mapped[str] = mapped_column(String(512), nullable=False)
    runtime_type: Mapped[str] = mapped_column(String(32), default="static", nullable=False)  # static, php, proxy
    php_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    proxy_upstream: Mapped[str | None] = mapped_column(String(255), nullable=True)
    custom_directives: Mapped[str] = mapped_column(Text, default="", nullable=False)
    ssl_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    force_https: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    app_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    # --- The application hosting plane ------------------------------------
    # The canonical, normalised primary domain of the site.  It mirrors
    # ``domain`` and carries the punycode form of an internationalised name.
    primary_domain: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # The additional domains of the site.  Every entry is an object with a
    # ``domain`` and a ``type`` (``alias``/``redirect_301``/``redirect_302``).
    domain_aliases: Mapped[list[dict]] = mapped_column(JSON, default=list, nullable=False)
    # At most one site of the host may be the default server.
    is_catchall_fallback: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The ACME mode (none/http01/dns01/custom) and the state of the certificate.
    ssl_mode: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    ssl_status: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    ssl_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ssl_cert_path: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    ssl_key_path: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    # The HSTS header of the HTTPS server block.
    hsts: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The runtime of the site: the PHP version or the Python version.
    runtime_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The database instance the site is bound to.
    db_engine_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The entry point of a Python application (``module:attribute``).
    entry_point: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    # The server mode of a Python application.
    python_server_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # The prefix the application is served below.
    mount_path: Mapped[str] = mapped_column(String(128), default="/", nullable=False)
    # The environment of the application, encrypted at rest.
    env_vars: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # The per-application PHP overrides.
    php_settings: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    # The slug and the Linux account of the application on the host.
    app_slug: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    app_user: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The description the operator gave the site.
    description: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    # The category of the site in the panel (the default category of the
    # aaPanel style site list).
    category: Mapped[str] = mapped_column(String(64), default="default", nullable=False)
    # How the site was created: manual, one_click, git or backup.
    source_type: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)
    # The source of the site: the template and its version, the repository or
    # the backup archive the files came from.
    source_reference: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    # The additional ports the site is published on (besides 80 and 443).
    bind_ports: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)

    subdomains: Mapped[list[Subdomain]] = relationship(
        "Subdomain", back_populates="parent_website", cascade="all, delete-orphan"
    )


class DatabaseInstance(Base):
    """A MySQL/MariaDB server the panel may provision databases on.

    Several instances may run on the same host, each with its own port and
    its own Unix socket.  The operator chooses the instance a site is bound
    to.
    """

    __tablename__ = "database_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    engine: Mapped[str] = mapped_column(String(32), nullable=False)  # mariadb | mysql
    version: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    host: Mapped[str] = mapped_column(String(128), default="127.0.0.1", nullable=False)
    port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    socket_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    managed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    def payload(self) -> dict[str, Any]:
        """The API representation of the instance."""
        return {
            "id": self.id,
            "key": self.key,
            "engine": self.engine,
            "version": self.version,
            "host": self.host,
            "port": self.port,
            "socket_path": self.socket_path,
            "managed": self.managed,
            "status": self.status,
        }


class WebsiteDatabase(Base):
    """The database that belongs to a hosted site."""

    __tablename__ = "website_databases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    website_id: Mapped[int] = mapped_column(
        ForeignKey("websites.id", ondelete="CASCADE"), nullable=False, index=True
    )
    instance_key: Mapped[str] = mapped_column(String(64), nullable=False)
    db_name: Mapped[str] = mapped_column(String(64), nullable=False)
    db_user: Mapped[str] = mapped_column(String(64), nullable=False)
    db_password_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Subdomain(Base):
    __tablename__ = "subdomains"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    website_id: Mapped[int] = mapped_column(ForeignKey("websites.id", ondelete="CASCADE"), nullable=False)
    fqdn: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    document_root: Mapped[str] = mapped_column(String(512), nullable=False)
    runtime_type: Mapped[str] = mapped_column(String(32), default="static", nullable=False)
    php_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    proxy_upstream: Mapped[str | None] = mapped_column(String(255), nullable=True)
    dns_record_created: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    parent_website: Mapped[Website] = relationship("Website", back_populates="subdomains")


class DnsZone(Base):
    __tablename__ = "dns_zones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    domain: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    primary_ns: Mapped[str] = mapped_column(String(255), nullable=False)
    admin_email: Mapped[str] = mapped_column(String(255), nullable=False)
    serial: Mapped[int] = mapped_column(Integer, nullable=False)
    refresh: Mapped[int] = mapped_column(Integer, default=3600, nullable=False)
    retry: Mapped[int] = mapped_column(Integer, default=1800, nullable=False)
    expire: Mapped[int] = mapped_column(Integer, default=604800, nullable=False)
    minimum_ttl: Mapped[int] = mapped_column(Integer, default=300, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    records: Mapped[list[DnsRecord]] = relationship(
        "DnsRecord", back_populates="zone", cascade="all, delete-orphan"
    )


class DnsRecord(Base):
    __tablename__ = "dns_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    zone_id: Mapped[int] = mapped_column(ForeignKey("dns_zones.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    record_type: Mapped[str] = mapped_column(String(16), nullable=False)  # A, AAAA, CNAME, MX, TXT, NS, SRV, CAA
    value: Mapped[str] = mapped_column(Text, nullable=False)
    ttl: Mapped[int] = mapped_column(Integer, default=300, nullable=False)
    priority: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    zone: Mapped[DnsZone] = relationship("DnsZone", back_populates="records")


class MailDomain(Base):
    __tablename__ = "mail_domains"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    domain: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    dkim_selector: Mapped[str] = mapped_column(String(64), default="default", nullable=False)
    dkim_public_key: Mapped[str] = mapped_column(Text, default="", nullable=False)
    dkim_private_key_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    outbound_mode: Mapped[str] = mapped_column(String(32), default="direct", nullable=False)  # direct | relay
    relay_host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    relay_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relay_username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    relay_password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    catchall_address: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    mailboxes: Mapped[list[Mailbox]] = relationship(
        "Mailbox", back_populates="mail_domain", cascade="all, delete-orphan"
    )
    aliases: Mapped[list[MailAlias]] = relationship(
        "MailAlias", back_populates="mail_domain", cascade="all, delete-orphan"
    )


class Mailbox(Base):
    __tablename__ = "mailboxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mail_domain_id: Mapped[int] = mapped_column(ForeignKey("mail_domains.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    password_crypt: Mapped[str] = mapped_column(String(255), nullable=False)
    quota_mb: Mapped[int] = mapped_column(Integer, default=1024, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    mail_domain: Mapped[MailDomain] = relationship("MailDomain", back_populates="mailboxes")


class MailAlias(Base):
    __tablename__ = "mail_aliases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mail_domain_id: Mapped[int] = mapped_column(ForeignKey("mail_domains.id", ondelete="CASCADE"), nullable=False)
    source_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    destination_email: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (UniqueConstraint("source_email", "destination_email", name="uq_mail_alias_src_dst"),)
    mail_domain: Mapped[MailDomain] = relationship("MailDomain", back_populates="aliases")


class SslCertificate(Base):
    __tablename__ = "ssl_certificates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    domain: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    san_domains: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    challenge_type: Mapped[str] = mapped_column(String(32), default="http-01", nullable=False)  # http-01 | dns-01
    dns_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cert_path: Mapped[str] = mapped_column(String(512), nullable=False)
    key_path: Mapped[str] = mapped_column(String(512), nullable=False)
    issuer: Mapped[str] = mapped_column(String(255), default="Let's Encrypt", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class DnsProviderCredential(Base):
    __tablename__ = "dns_provider_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    provider_type: Mapped[str] = mapped_column(String(64), nullable=False)  # cloudflare | digitalocean
    credentials_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ManagedDatabase(Base):
    __tablename__ = "managed_databases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    engine: Mapped[str] = mapped_column(String(32), nullable=False)  # mariadb | postgresql
    db_name: Mapped[str] = mapped_column(String(64), nullable=False)
    db_user: Mapped[str] = mapped_column(String(64), nullable=False)
    db_host: Mapped[str] = mapped_column(String(64), default="localhost", nullable=False)
    charset: Mapped[str] = mapped_column(String(32), default="utf8mb4", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (UniqueConstraint("engine", "db_name", name="uq_managed_db_engine_name"),)


class BackupJob(Base):
    __tablename__ = "backup_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)  # website | database | mail | full
    target_identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_backend: Mapped[str] = mapped_column(String(32), default="local", nullable=False)
    cron_expression: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retention_count: Mapped[int] = mapped_column(Integer, default=7, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    manifests: Mapped[list[BackupManifest]] = relationship(
        "BackupManifest", back_populates="job", cascade="all, delete-orphan"
    )


class BackupManifest(Base):
    __tablename__ = "backup_manifests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("backup_jobs.id", ondelete="SET NULL"), nullable=True)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_identifier: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_backend: Mapped[str] = mapped_column(String(32), default="local", nullable=False)
    artifact_path: Mapped[str] = mapped_column(String(512), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="completed", nullable=False)
    error_message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    job: Mapped[BackupJob | None] = relationship("BackupJob", back_populates="manifests")


class InstalledApp(Base):
    __tablename__ = "installed_apps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    app_slug: Mapped[str] = mapped_column(String(64), nullable=False)  # wordpress | laravel | static | nodejs | python
    domain: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    install_path: Mapped[str] = mapped_column(String(512), nullable=False)
    db_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class DeploymentCredential(Base):
    """A reusable repository credential for Git-based deployments.

    The secret is encrypted with the panel master key and is never returned by
    the API. ``scope`` is checked against the normalized repository before the
    material can be used.
    """

    __tablename__ = "deployment_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # pat | ssh_key
    scope: Mapped[str] = mapped_column(String(512), nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class DockerRegistry(Base):
    """A registry the daemon may pull an image from.

    The password is encrypted with the panel master key and is never returned
    by the API - the page only learns whether a password is stored.
    """

    __tablename__ = "docker_registries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    url: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    password_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class DockerContainerNote(Base):
    """The note of a container.

    The note belongs to the container and not to a deployment of it, so it is
    kept in the panel and merged over the label of the container - a label
    cannot be changed without recreating the container.
    """

    __tablename__ = "docker_container_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    container_id: Mapped[str] = mapped_column(String(64), default="", nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    note: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class Deployment(Base):
    """A reviewed and approved application deployment."""

    __tablename__ = "deployments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # The host of the route: a domain name for a name based route, a server
    # address for an address based one.  The route itself is unique together
    # with the port, because two deployments may publish different
    # applications on different ports of the same address.
    domain: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # The kind of the route: ``domain`` (the standard web ports) or
    # ``ip_port`` (a dedicated address and port of the node).
    binding_type: Mapped[str] = mapped_column(String(16), default="domain", nullable=False)
    # The public port of an address based route.  ``0`` marks a name based
    # route, which is served on the standard HTTP ports.
    bind_port: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)  # archive | git
    source_reference: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    source_branch: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    source_revision: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    source_credential_id: Mapped[int | None] = mapped_column(
        ForeignKey("deployment_credentials.id", ondelete="SET NULL"), nullable=True
    )
    source_path: Mapped[str] = mapped_column(Text, default="", nullable=False)
    source_digest: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="review", nullable=False, index=True)
    runtime: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    runtime_version: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    install_path: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    detected_plan: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    plan: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    approved_plan: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    plan_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    approved_plan_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    database_engine: Mapped[str | None] = mapped_column(String(32), nullable=True)
    database_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    container_name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    host_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    previous_vhost: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # Immutable snapshot of the route that existed before this deployment
    # first took the domain over. It is used to restore Nginx when the
    # deployment is deleted, even after several successful redeploys.
    original_vhost: Mapped[str] = mapped_column(Text, default="", nullable=False)
    original_vhost_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # True while the deployment owns the Nginx route for its domain.
    vhost_managed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Deletion claims the row atomically. ``cleanup_pending`` keeps the
    # tracking metadata (and the retry path) when a teardown step fails.
    cleanup_pending: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cleanup_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    # The route of a deployment is unique.  The port is part of the key, so
    # the same address may carry several applications on different ports.
    __table_args__ = (
        Index("ux_deployments_route", "domain", "bind_port", unique=True),
    )


class DeploymentSecret(Base):
    """An encrypted per-deployment environment value.

    Secret values are kept out of the JSON plan so they are neither returned
    by the API nor copied into audit snapshots.
    """

    __tablename__ = "deployment_secrets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    deployment_id: Mapped[int] = mapped_column(
        ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    encrypted_value: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    __table_args__ = (UniqueConstraint("deployment_id", "name", name="uq_deployment_secret_name"),)


class DeploymentJob(Base):
    """One orchestration attempt for a deployment."""

    __tablename__ = "deployment_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    deployment_id: Mapped[int] = mapped_column(
        ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False, index=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeploymentLog(Base):
    """A persisted, redacted deployment log line."""

    __tablename__ = "deployment_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    deployment_id: Mapped[int] = mapped_column(
        ForeignKey("deployments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("deployment_jobs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stream: Mapped[str] = mapped_column(String(16), default="stdout", nullable=False)
    message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class RustComponent(Base):
    """A compiled Rust binary supervised for a website.

    The row is the panel's record of one runtime: where its source lives,
    which Cargo features it needs, how it is built and which systemd unit
    supervises it. Secrets are kept apart from the plain environment so the
    operator can read the configuration without unlocking the credentials.
    """

    __tablename__ = "rust_components"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False, index=True)
    website_id: Mapped[int] = mapped_column(ForeignKey("websites.id", ondelete="CASCADE"), nullable=False)
    domain: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # rust | laravel-rust
    framework: Mapped[str] = mapped_column(String(32), default="rust", nullable=False)
    # Path of the crate inside the site root (usually "app").
    crate_path: Mapped[str] = mapped_column(String(512), default="app", nullable=False)
    # Name of the produced binary, as it appears in target/release.
    binary_name: Mapped[str] = mapped_column(String(128), default="app", nullable=False)
    # Absolute path of the deployed release binary.
    binary_path: Mapped[str] = mapped_column(String(512), nullable=False)
    # Absolute path of the per-site build workspace.
    workspace_path: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    unit_name: Mapped[str] = mapped_column(String(128), nullable=False)
    package_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    profile: Mapped[str] = mapped_column(String(16), default="release", nullable=False)
    # TCP port the runtime listens on.
    port: Mapped[int] = mapped_column(Integer, default=3000, nullable=False)
    # Health endpoint probed after a deployment.
    health_path: Mapped[str] = mapped_column(String(64), default="/up", nullable=False)
    # Source repository (empty when the source is uploaded through the file
    # manager instead of checked out from git).
    repo_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    repo_ref: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    # Cargo features detected in the manifest, stored as a comma separated list.
    cargo_features: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    # Whether the npm build step runs before cargo.
    npm_build: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Command executed after a successful build (for example "migrate --force").
    deploy_command: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    # Plain (non secret) environment variables for the runtime.
    env_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # Secret environment variables, encrypted with the panel master key.
    secrets_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # pending | building | built | running | stopped | failed
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    last_build_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_build_log: Mapped[str] = mapped_column(Text, default="", nullable=False)
    last_build_status: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    last_deploy_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    website: Mapped[Website] = relationship("Website")


class FirewallRule(Base):
    __tablename__ = "firewall_rules"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    port: Mapped[str] = mapped_column(String(32), nullable=False)  # e.g. "80", "443", "8000:8100", "any"
    protocol: Mapped[str] = mapped_column(String(16), default="tcp", nullable=False)  # tcp | udp | any
    action: Mapped[str] = mapped_column(String(16), default="allow", nullable=False)  # allow | deny
    source_ip: Mapped[str] = mapped_column(String(64), default="any", nullable=False)
    comment: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CountryBlock(Base):
    __tablename__ = "country_blocks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    country_code: Mapped[str] = mapped_column(String(8), unique=True, nullable=False, index=True)
    country_name: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(16), default="deny", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class TrustedIp(Base):
    """Operator-trusted source addresses that intrusion protection must never block.

    These are the addresses the administrator manages from the panel itself.
    They are exempt from fail2ban bans and are surfaced in the security
    overview so it is obvious why an address is not being blocked.
    """

    __tablename__ = "trusted_ips"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, index=True, unique=True)
    label: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    comment: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class CronScript(Base):
    """A reusable script stored in the operator's script library."""

    __tablename__ = "cron_scripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    script_type: Mapped[str] = mapped_column(String(16), default="bash", nullable=False)  # bash | python
    return_type: Mapped[str] = mapped_column(String(16), default="string", nullable=False)  # string | float
    remark: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    run_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class PackageOperation(Base):
    """A persisted system package operation.

    Every install, removal, upgrade or source build is recorded here so the
    operator can review what happened after the live stream has been closed.
    The row only ever holds package *names* and command output - never a
    secret.
    """

    __tablename__ = "package_operations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    packages: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    command: Mapped[str] = mapped_column(Text, default="", nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    log: Mapped[str] = mapped_column(Text, default="", nullable=False)
    returncode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor_name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CronJob(Base):
    __tablename__ = "cron_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    job_type: Mapped[str] = mapped_column(String(32), nullable=False)  # shell | url | backup_site | backup_db | log_rotate
    schedule: Mapped[str] = mapped_column(String(64), nullable=False)  # 5-field cron expression
    command_or_target: Mapped[str] = mapped_column(Text, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_output: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    # --- Advanced scheduling (the aaPanel-style task editor) ---------------
    # `schedule` stays the canonical 5-field cron expression; the fields below
    # describe *how* the operator picked it so the UI can round-trip the
    # choice (minute / hour / day / week / month).
    schedule_type: Mapped[str] = mapped_column(String(16), default="day", nullable=False)
    schedule_time: Mapped[str] = mapped_column(String(16), default="01:30", nullable=False)
    week_days: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    month_days: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    # Empty/``nexopanel`` means "run unprivileged"; ``root`` and ``www-data``
    # are executed through the privileged daemon.
    execute_user: Mapped[str] = mapped_column(String(32), default="nexopanel", nullable=False)
    script_type: Mapped[str] = mapped_column(String(16), default="bash", nullable=False)  # bash | python
    script_content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    script_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    multiple_executions: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    run_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    backup_to: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    category: Mapped[str] = mapped_column(String(64), default="system", nullable=False)
    remark: Mapped[str] = mapped_column(String(255), default="", nullable=False)


class CronLog(Base):
    """One execution record for a scheduled task or a library script."""

    __tablename__ = "cron_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    script_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    task_name: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    trigger: Mapped[str] = mapped_column(String(16), default="schedule", nullable=False)
    execute_user: Mapped[str] = mapped_column(String(32), default="nexopanel", nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False)
    exit_code: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output: Mapped[str] = mapped_column(Text, default="", nullable=False)


class FileTrashItem(Base):
    __tablename__ = "file_trash_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    original_path: Mapped[str] = mapped_column(String(512), nullable=False)
    trash_path: Mapped[str] = mapped_column(String(512), nullable=False)
    is_dir: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class FtpAccount(Base):
    __tablename__ = "ftp_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    password_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    home_directory: Mapped[str] = mapped_column(String(512), nullable=False)
    quota_mb: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 0 = unlimited
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    note: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class FtpLogEntry(Base):
    __tablename__ = "ftp_log_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    log_kind: Mapped[str] = mapped_column(String(16), nullable=False)  # login | action
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)  # login_success | login_fail | upload | download | rename | delete
    ip: Mapped[str] = mapped_column(String(64), default="127.0.0.1", nullable=False)
    country: Mapped[str] = mapped_column(String(64), default="Local", nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="Success", nullable=False)
    in_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    out_time: Mapped[str] = mapped_column(String(64), default="", nullable=False)


# ---------------------------------------------------------------------------
# AI assistant
# ---------------------------------------------------------------------------
class AIProvider(Base):
    """An upstream model provider (Anthropic, OpenAI-compatible, Ollama, ...).

    The API key is stored encrypted with the panel master key and is never
    returned by the API; only a masked hint is exposed so an operator can
    tell which key is configured.
    """

    __tablename__ = "ai_providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), default="anthropic", nullable=False)
    base_url: Mapped[str] = mapped_column(String(512), default="", nullable=False)
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    default_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    models: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # The connection of the provider to the OpenCode coding agent. An empty
    # object means "not connected to the agent"; the object carries the
    # catalogue id, the provider id inside ``opencode.json`` and the name of
    # the environment variable that holds the key.
    agent_config: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    note: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AIConversation(Base):
    """A chat thread between the operator and the assistant."""

    __tablename__ = "ai_conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    title: Mapped[str] = mapped_column(String(255), default="New Chat", nullable=False)
    provider_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    chat_type: Mapped[str] = mapped_column(String(32), default="general", nullable=False)
    agent_session_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    messages: Mapped[list["AIMessage"]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="AIMessage.id",
    )

class AIMessage(Base):
    """A single message inside a conversation."""

    __tablename__ = "ai_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ai_conversations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(16), default="user", nullable=False)  # user | assistant | system | tool
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    provider_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tool_calls: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # The snapshot of the files the operator attached to a user message. The
    # files themselves live on disk; this list keeps the name, kind and size
    # so the thread can render the chips after a reload.
    attachments: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    conversation: Mapped[AIConversation] = relationship(back_populates="messages")


class AIAttachment(Base):
    """A file uploaded for a prompt (image, PDF, text document).

    The row is the metadata of the file; the bytes live in
    ``settings.AI_ATTACHMENT_DIR`` under a private name.  Nothing of the
    original name is used as a path, so a crafted name can never escape the
    directory.
    """

    __tablename__ = "ai_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    token: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    filename: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    stored_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream", nullable=False)
    # image | pdf | text | binary
    kind: Mapped[str] = mapped_column(String(16), default="binary", nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AISkill(Base):
    """A reusable skill pack that is injected into the system prompt when
    the operator's request matches it."""

    __tablename__ = "ai_skills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(64), default="local-node-01", nullable=False)
    slug: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    content: Mapped[str] = mapped_column(Text, default="", nullable=False)
    trigger_keywords: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    source: Mapped[str] = mapped_column(String(64), default="catalog", nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AISettings(Base):
    """Singleton row holding the assistant's global configuration."""

    __tablename__ = "ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    system_prompt: Mapped[str] = mapped_column(Text, default="", nullable=False)
    default_provider_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    default_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    temperature: Mapped[float] = mapped_column(Float, default=0.2, nullable=False)
    max_iterations: Mapped[int] = mapped_column(Integer, default=8, nullable=False)
    history_limit: Mapped[int] = mapped_column(Integer, default=40, nullable=False)
    chatops_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    destructive_allowed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    lightweight_mode: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Full agentic mode: the OpenCode CLI agent answers instead of the plain
    # provider loop.
    agentic_mode: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    agent_working_dir: Mapped[str] = mapped_column(
        String(512), default="/var/lib/nexopanel/workspace", nullable=False
    )
    agent_model: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    agent_name: Mapped[str] = mapped_column(String(64), default="build", nullable=False)
    agent_timeout: Mapped[int] = mapped_column(Integer, default=900, nullable=False)
    quota_input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quota_output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quota_requests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quota_window_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


