"""
Database models for Power BI Flask Embed application.

Domain hierarchy:
  Client (1) → (N) Tenant (1) → (N) Workspace (1) → (N) Report (1) → (N) PublicLink
  Report (M) ↔ (N) Empresa
"""
from datetime import datetime, timezone
import hashlib
import secrets
import uuid
import sqlalchemy as sa
from authlib.oauth2.rfc6749 import AuthorizationCodeMixin, ClientMixin, TokenMixin
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from cryptography.fernet import Fernet, InvalidToken
import os
from sqlalchemy.ext.compiler import compiles

try:
    from pgvector.sqlalchemy import Vector
except ImportError:  # pragma: no cover - fallback for environments without pgvector installed
    class Vector(sa.types.UserDefinedType):
        cache_ok = True

        def __init__(self, dimensions):
            self.dimensions = dimensions

        def get_col_spec(self, **kw):
            return f"VECTOR({self.dimensions})"

from app import db
from app.persistence import chat_run_states, review_states, review_triggers, run_states, schedule_states

FERNET_KEY = os.getenv('FERNET_KEY')
if not FERNET_KEY:
    raise RuntimeError("FERNET_KEY not defined in .env. Generate with cryptography.Fernet.generate_key()")

fernet = Fernet(FERNET_KEY.encode() if isinstance(FERNET_KEY, str) else FERNET_KEY)


def _utcnow():
    """Return current UTC time (timezone-aware)."""
    return datetime.now(timezone.utc)


def _as_utc(value):
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _uuid4():
    return str(uuid.uuid4())


def _bigint_pk():
    return db.BigInteger().with_variant(db.Integer, 'sqlite')


# Association table for many-to-many relationship between User and Role
user_role = db.Table(
    'user_role',
    db.Column('user_id', db.BigInteger, db.ForeignKey('users.id'), primary_key=True),
    db.Column('role_id', db.BigInteger, db.ForeignKey('roles.id'), primary_key=True),
)

# Association table for many-to-many relationship between Role and Permission
role_permission = db.Table(
    'role_permission',
    db.Column('role_id', db.BigInteger, db.ForeignKey('roles.id'), primary_key=True),
    db.Column('permission_id', db.BigInteger, db.ForeignKey('permissions.id'), primary_key=True),
)


class Permission(db.Model):
    """Permission model for role-based access control."""

    __tablename__ = 'permissions'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    name = db.Column(db.String(120), unique=True, nullable=False, index=True)
    description = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    # Relationships
    roles = db.relationship('Role', secondary='role_permission', back_populates='permissions')

    def __repr__(self):
        return f'<Permission {self.name}>'


class Role(db.Model):
    """Role model for grouping permissions."""

    __tablename__ = 'roles'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    name = db.Column(db.String(120), unique=True, nullable=False, index=True)
    description = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    # Relationships
    users = db.relationship('User', secondary='user_role', back_populates='roles')
    permissions = db.relationship('Permission', secondary='role_permission', back_populates='roles')

    def __repr__(self):
        return f'<Role {self.name}>'

    def has_permission(self, permission_name):
        """Check if role has a specific permission."""
        return any(p.name == permission_name for p in self.permissions)


class User(db.Model, UserMixin):
    """Application user model for authentication."""

    __tablename__ = 'users'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    username = db.Column(db.String(120), unique=True, nullable=False)
    email = db.Column(db.String(254), unique=True, nullable=True, index=True)
    password_hash = db.Column(db.String(256), nullable=True)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    # Sudata staff: their activity is internal and is kept apart from client activity
    # (chat sessions, MCP interactions, visits, logs and Langfuse traces).
    is_staff = db.Column(db.Boolean, default=False, nullable=False, server_default=sa.false())
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    # Relationships
    roles = db.relationship('Role', secondary='user_role', back_populates='users')
    empresa_memberships = db.relationship(
        'UserEmpresa', back_populates='user', cascade='all, delete-orphan'
    )
    mcp_grants = db.relationship(
        'McpModelGrant', back_populates='user', cascade='all, delete-orphan'
    )

    def set_password(self, password):
        """Hash and store the password."""
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        """Verify the password against the stored hash."""
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)

    def has_permission(self, permission_name):
        """Check if user has a specific permission through their roles."""
        if self.is_admin:
            return True
        return any(role.has_permission(permission_name) for role in self.roles)

    def has_role(self, role_name):
        """Check if user has a specific role."""
        if self.is_admin:
            return True
        return any(role.name == role_name for role in self.roles)

    def __repr__(self):
        return f'<User {self.username}>'


class Client(db.Model):
    """Azure AD application client configuration."""

    __tablename__ = 'clients'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    name = db.Column(db.String(200), nullable=False)
    client_id = db.Column(db.String(200), nullable=False)
    _client_secret = db.Column("client_secret", db.LargeBinary, nullable=True)

    # Relationships
    tenants = db.relationship('Tenant', back_populates='client', lazy='dynamic')

    def set_secret(self, plain):
        """Encrypt and store the client secret."""
        self._client_secret = fernet.encrypt(plain.encode())

    def get_secret(self):
        """Decrypt and return the client secret."""
        if not self._client_secret:
            return None
        try:
            return fernet.decrypt(self._client_secret).decode()
        except InvalidToken:
            return None


class Tenant(db.Model):
    """Azure AD tenant configuration. Belongs to a Client."""

    __tablename__ = 'tenants'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    name = db.Column(db.String(200), nullable=False)
    tenant_id = db.Column(db.String(120), nullable=False)
    client_id_fk = db.Column(db.BigInteger, db.ForeignKey('clients.id'), nullable=False)

    # Relationships
    client = db.relationship('Client', back_populates='tenants')
    workspaces = db.relationship('Workspace', back_populates='tenant', lazy='dynamic')


class Workspace(db.Model):
    """Power BI workspace configuration. Belongs to a Tenant."""

    __tablename__ = 'workspaces'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    name = db.Column(db.String(200), nullable=False)
    workspace_id = db.Column(db.String(200), nullable=False)
    tenant_id_fk = db.Column(db.BigInteger, db.ForeignKey('tenants.id'), nullable=False)

    # Relationships
    tenant = db.relationship('Tenant', back_populates='workspaces')
    reports = db.relationship('Report', back_populates='workspace', lazy='dynamic')


class UsuarioPBI(db.Model):
    """Power BI user credentials for authentication."""

    __tablename__ = 'usuarios_pbi'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    nombre = db.Column(db.String(200), nullable=False, unique=True)
    username = db.Column(db.String(200), nullable=False)
    _password = db.Column("password", db.LargeBinary, nullable=False)

    def set_password(self, plain):
        """Encrypt and store the password."""
        self._password = fernet.encrypt(plain.encode())

    def get_password(self):
        """Decrypt and return the password."""
        try:
            return fernet.decrypt(self._password).decode()
        except InvalidToken:
            return None


# Association table for many-to-many relationship between Empresa and Report
empresa_report = db.Table(
    'empresa_report',
    db.Column('empresa_id', db.BigInteger, db.ForeignKey('clientes_privados.id'), primary_key=True),
    db.Column('report_id', db.BigInteger, db.ForeignKey('reports.id'), primary_key=True),
    db.Column('created_at', db.DateTime, default=_utcnow),
)


class Report(db.Model):
    """Power BI report. Belongs to a Workspace. Contains privacy settings."""

    __tablename__ = 'reports'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    name = db.Column(db.String(200), nullable=False)
    report_id = db.Column(db.String(200), nullable=False)
    embed_url = db.Column(db.String(1000), nullable=True)

    # Foreign keys
    workspace_id_fk = db.Column(db.BigInteger, db.ForeignKey('workspaces.id'), nullable=False)
    usuario_pbi_id = db.Column(db.BigInteger, db.ForeignKey('usuarios_pbi.id'), nullable=False)
    empresa_facturadora_id = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id'), nullable=True)

    # Privacy fields (moved from former ReportConfig)
    es_publico = db.Column(db.Boolean, default=True, nullable=False)
    es_privado = db.Column(db.Boolean, default=False, nullable=False)

    # Chatbot visibility — disable to hide KLARA for this report's public links
    chatbot_enabled = db.Column(db.Boolean, default=False, nullable=False)

    # Whether to show DAX queries in the chat (off by default for clients)
    show_dax_query = db.Column(db.Boolean, default=False, nullable=False)

    # User-facing actions. They apply to every public link and to the private API.
    # allow_refresh: dataset refresh through the backend (public links only).
    # allow_reset_to_default / allow_refresh_visuals: Power BI client SDK actions
    # (report.resetPersistentFilters() / report.refresh()).
    allow_refresh = db.Column(db.Boolean, default=False, nullable=False)
    allow_reset_to_default = db.Column(db.Boolean, default=False, nullable=False)
    allow_refresh_visuals = db.Column(db.Boolean, default=False, nullable=False)

    # When true, the public links of this report ask for a login with an application
    # user: one with the reports.read permission who belongs to an active empresa
    # associated with the report, or one with backoffice access.
    requires_login = db.Column(db.Boolean, default=False, nullable=False)

    # Fixed schema retrieval limits for KLARA. Null values use runtime defaults.
    schema_retrieval_prompt = db.Column(db.Text, nullable=True)
    schema_table_context_limit = db.Column(db.Integer, nullable=True)
    schema_measure_context_limit = db.Column(db.Integer, nullable=True)

    # Filter configuration for private API access
    filter_enabled = db.Column(db.Boolean, default=False, nullable=False)
    filter_table = db.Column(db.String(200), nullable=True)
    filter_column = db.Column(db.String(200), nullable=True)

    created_at = db.Column(db.DateTime, default=_utcnow)

    # Relationships
    workspace = db.relationship('Workspace', back_populates='reports')
    usuario_pbi = db.relationship('UsuarioPBI')
    public_links = db.relationship('PublicLink', back_populates='report', lazy='dynamic', cascade='all, delete-orphan')
    empresas = db.relationship('Empresa', secondary='empresa_report', back_populates='reports')
    empresa_facturadora = db.relationship('Empresa', foreign_keys=[empresa_facturadora_id], back_populates='reports_facturados')
    schema_embeddings = db.relationship(
        'SchemaEmbedding',
        back_populates='report',
        lazy='dynamic',
        cascade='all, delete-orphan',
    )


class Empresa(db.Model):
    """Company configuration for API access (formerly ClientePrivado)."""

    __tablename__ = 'clientes_privados'  # Keep table name for backward compatibility

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    nombre = db.Column(db.String(200), nullable=False, unique=True)
    cuit = db.Column(db.String(20), nullable=True)
    client_id = db.Column(db.String(200), nullable=False, unique=True)
    client_secret_hash = db.Column(db.String(256), nullable=False)
    estado_activo = db.Column(db.Boolean, default=True, nullable=False)
    whatsapp_enabled = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    # Relationship to reports (many-to-many)
    reports = db.relationship('Report', secondary='empresa_report', back_populates='empresas')
    reports_facturados = db.relationship('Report', foreign_keys='Report.empresa_facturadora_id', back_populates='empresa_facturadora')
    whatsapp_authorized_numbers = db.relationship(
        'WhatsAppAuthorizedNumber', back_populates='empresa', cascade='all, delete-orphan'
    )
    user_memberships = db.relationship(
        'UserEmpresa', back_populates='empresa', cascade='all, delete-orphan'
    )
    mcp_config_links = db.relationship(
        'McpConfigEmpresa', back_populates='empresa', cascade='all, delete-orphan'
    )


# Keep ClientePrivado as an alias for backward compatibility
ClientePrivado = Empresa


class PublicLink(db.Model):
    """Public link for accessing reports without authentication."""

    __tablename__ = 'public_links'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    token = db.Column(db.String(120), unique=True, nullable=False)
    custom_slug = db.Column(db.String(120), unique=True, nullable=True)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id'), nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=_utcnow)

    report = db.relationship('Report', back_populates='public_links')


class Visit(db.Model):
    """Analytics tracking for public link visits."""

    __tablename__ = 'visits'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    link_slug = db.Column(db.String(120), nullable=False, index=True)
    timestamp = db.Column(db.DateTime, default=_utcnow, nullable=False, index=True)
    visitor_id = db.Column(db.String(36), nullable=True, index=True)
    ip_hash = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(500), nullable=True)
    referrer = db.Column(db.String(1000), nullable=True)
    utm_source = db.Column(db.String(100), nullable=True)
    utm_medium = db.Column(db.String(100), nullable=True)
    utm_campaign = db.Column(db.String(100), nullable=True)
    device_type = db.Column(db.String(50), nullable=True)
    browser = db.Column(db.String(100), nullable=True)
    os = db.Column(db.String(100), nullable=True)
    country = db.Column(db.String(2), nullable=True)
    is_bot = db.Column(db.Boolean, default=False, nullable=False)
    # Snapshot of User.is_staff for a logged-in visitor at visit time.
    is_staff = db.Column(db.Boolean, default=False, nullable=False, server_default=sa.false())
    session_duration = db.Column(db.Integer, nullable=True)


class DatasetRefreshLog(db.Model):
    """Tracks the refresh status of Power BI semantic models for each report."""

    __tablename__ = 'dataset_refresh_logs'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id', ondelete='CASCADE'), nullable=False)
    dataset_id = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(50), nullable=False, default='Unknown')
    start_time = db.Column(db.DateTime, nullable=True)
    end_time = db.Column(db.DateTime, nullable=True)
    error_json = db.Column(db.Text, nullable=True)
    refresh_type = db.Column(db.String(50), nullable=True)
    polled_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    retry_attempted = db.Column(db.Boolean, default=False, nullable=False)
    retry_triggered_at = db.Column(db.DateTime, nullable=True)

    report = db.relationship('Report', backref=db.backref('refresh_logs', lazy='dynamic', cascade='all, delete-orphan'))

    __table_args__ = (
        db.Index('ix_refresh_log_report_polled', 'report_id_fk', 'polled_at'),
    )


class SchemaEmbedding(db.Model):
    """Persisted semantic-model embeddings for vector retrieval."""

    __tablename__ = 'schema_embeddings'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    report_id_fk = db.Column(
        db.BigInteger,
        db.ForeignKey('reports.id', ondelete='CASCADE'),
        nullable=False,
        index=True,
    )
    dataset_id = db.Column(db.String(200), nullable=False, index=True)
    item_type = db.Column(db.String(50), nullable=False, index=True)
    item_name = db.Column(db.String(255), nullable=False)
    content_text = db.Column(db.Text, nullable=False)
    embedding = db.Column(Vector(1024), nullable=False)
    last_updated = db.Column(db.DateTime, default=_utcnow, nullable=False)

    report = db.relationship('Report', back_populates='schema_embeddings')


class AnalyticsSkill(db.Model):
    """Operational analytics skill routed by semantic embeddings."""

    __tablename__ = 'analytics_skills'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    skill_key = db.Column(db.String(120), nullable=False, index=True)
    domain_key = db.Column(db.String(120), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    priority = db.Column(db.String(20), nullable=False, default='normal', index=True)
    enforcement_mode = db.Column(db.String(30), nullable=False, default='soft', index=True)
    confidence_label = db.Column(db.String(30), nullable=True, index=True)

    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id', ondelete='CASCADE'), nullable=True, index=True)
    empresa_id_fk = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='CASCADE'), nullable=True, index=True)
    dataset_id = db.Column(db.String(200), nullable=True, index=True)

    routing_text = db.Column(db.Text, nullable=False)
    content = db.Column(db.Text, nullable=False)
    metadata_json = db.Column(db.JSON, nullable=True)
    routing_json = db.Column(db.JSON, nullable=True)
    validation_json = db.Column(db.JSON, nullable=True)

    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    version = db.Column(db.Integer, nullable=False, default=1)

    embedding = db.Column(Vector(1024), nullable=True)
    embedding_model = db.Column(db.String(120), nullable=True)
    embedded_at = db.Column(db.DateTime, nullable=True)
    routing_document_hash = db.Column(db.String(64), nullable=True)

    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    report = db.relationship('Report')
    empresa = db.relationship('Empresa')

    __table_args__ = (
        db.CheckConstraint(
            """
            (
                report_id_fk IS NULL AND empresa_id_fk IS NULL AND dataset_id IS NULL
            ) OR (
                report_id_fk IS NULL AND empresa_id_fk IS NOT NULL AND dataset_id IS NULL
            ) OR (
                report_id_fk IS NULL AND empresa_id_fk IS NULL AND dataset_id IS NOT NULL
            ) OR (
                report_id_fk IS NOT NULL AND empresa_id_fk IS NULL AND dataset_id IS NULL
            )
            """,
            name='ck_analytics_skills_single_scope',
        ),
        db.Index('ix_analytics_skills_scope', 'report_id_fk', 'dataset_id', 'empresa_id_fk'),
    )

    @property
    def scope(self) -> str:
        if self.report_id_fk is not None:
            return 'report'
        if self.dataset_id:
            return 'dataset'
        if self.empresa_id_fk is not None:
            return 'empresa'
        return 'global'


@compiles(Vector, 'sqlite')
def _compile_vector_sqlite(type_, compiler, **kw):
    """Allow metadata creation in SQLite-based tests."""
    return 'BLOB'


class ChatSession(db.Model):
    """Chat conversation session — cabecera del log de KLARA.

    ``channel`` identifies the entry point that originated the conversation
    (``klara_chat``, ``whatsapp``, and in the future other integrations such
    as Telegram/Slack). It is a free-text string (never a Postgres ENUM) so
    new channels can be added without a schema migration, and it is set
    explicitly by the code path that creates the session — never inferred
    from ``slug`` or other telemetry, since the same public slug is used by
    both the web widget and WhatsApp. Historical rows created before this
    column existed are NULL; see ``backfill_chat_channels.py`` for how they
    are retroactively classified (never defaulted to ``klara_chat``).
    """

    __tablename__ = 'chat_sessions'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    slug = db.Column(db.String(120), nullable=True, index=True)
    title = db.Column(db.String(200), nullable=True)
    channel = db.Column(db.String(30), nullable=True, index=True)
    workspace_id_fk = db.Column(db.BigInteger, db.ForeignKey('workspaces.id'), nullable=True, index=True)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id'), nullable=True, index=True)
    empresa_id = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    last_message_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    total_messages = db.Column(db.Integer, default=0, nullable=False)
    had_errors = db.Column(db.Boolean, default=False, nullable=False)
    last_model_key = db.Column(db.String(120), nullable=True)
    # Snapshot of User.is_staff of the logged-in user who chatted in this session.
    is_staff = db.Column(db.Boolean, default=False, nullable=False, server_default=sa.false())
    # HMAC of the authorized context that created the session (signed visitor
    # cookie / user id / verified WhatsApp number). A session is only reused when
    # the requester presents the same owner; NULL (legacy rows) is never reused.
    owner_hash = db.Column(db.String(64), nullable=True, index=True)

    workspace = db.relationship('Workspace')
    report = db.relationship('Report')
    empresa = db.relationship('Empresa')
    messages = db.relationship(
        'ChatMessage', back_populates='session', lazy='dynamic',
        cascade='all, delete-orphan'
    )
    usage_events = db.relationship('AIUsageEvent', back_populates='session', lazy='dynamic')


class ChatMessage(db.Model):
    """Individual message in a KLARA chat session — detalle del log."""

    __tablename__ = 'chat_messages'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    session_id = db.Column(
        db.BigInteger, db.ForeignKey('chat_sessions.id', ondelete='CASCADE'),
        nullable=False, index=True
    )
    role = db.Column(db.String(20), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    latency_ms = db.Column(db.Integer, nullable=True)
    model_used = db.Column(db.String(100), nullable=True)
    requested_model_key = db.Column(db.String(120), nullable=True)
    model_key = db.Column(db.String(120), nullable=True)
    model_provider = db.Column(db.String(50), nullable=True)
    physical_model = db.Column(db.String(200), nullable=True)
    model_gateway = db.Column(db.String(50), nullable=True)
    service_tier = db.Column(db.String(50), nullable=True)
    actual_model = db.Column(db.String(200), nullable=True)
    input_tokens = db.Column(db.Integer, nullable=True)
    output_tokens = db.Column(db.Integer, nullable=True)
    total_cost_usd = db.Column(db.Float, nullable=True, default=0)
    total_input_tokens = db.Column(db.Integer, nullable=True, default=0)
    total_output_tokens = db.Column(db.Integer, nullable=True, default=0)
    mcp_used = db.Column(db.Boolean, nullable=True)
    tools_called = db.Column(db.JSON, nullable=True)
    dax_query = db.Column(db.Text, nullable=True)
    had_error = db.Column(db.Boolean, default=False, nullable=False)
    error_message = db.Column(db.Text, nullable=True)
    # Explicit, non-fragile link from an assistant reply back to the user
    # message it answers. Populated for every new turn (success or error) so
    # pairing never has to guess from ordering alone; NULL on historical rows
    # created before this column existed (see ChatInteractionProvider, which
    # falls back to positional pairing only for those legacy rows).
    reply_to_message_id = db.Column(
        db.BigInteger, db.ForeignKey('chat_messages.id', ondelete='SET NULL'), nullable=True, index=True
    )
    # Effective identity of the turn, recorded internally for audit. These are
    # never returned to public clients; ``diagnostic_id`` is the only opaque
    # handle shared with the browser so support can locate the turn.
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id'), nullable=True, index=True)
    dataset_hash = db.Column(db.String(64), nullable=True)
    workspace_hash = db.Column(db.String(64), nullable=True)
    credential_ref = db.Column(db.String(64), nullable=True)
    dataset_source = db.Column(db.String(20), nullable=True)
    trace_id = db.Column(db.String(120), nullable=True)
    diagnostic_id = db.Column(db.String(32), nullable=True, unique=True, index=True)

    session = db.relationship('ChatSession', back_populates='messages')
    usage_events = db.relationship('AIUsageEvent', back_populates='message', lazy='dynamic')
    replied_to = db.relationship('ChatMessage', remote_side='ChatMessage.id')

    __table_args__ = (
        db.Index('ix_chat_message_session_created', 'session_id', 'created_at'),
    )


class ChatRun(db.Model):
    """One queued KLARA chat question, executed by the ``chat-worker`` instead of inside the HTTP request.

    Transport state only: the conversation itself is still persisted in ``chat_sessions`` /
    ``chat_messages`` by ``chatbot_service``, so finished runs can be purged. The request fields are
    resolved by the web process when it enqueues (access, owner, model) and are frozen here, so the
    worker never needs a request context. ``result_json`` holds ONLY the public payload returned to
    the browser (never report, dataset or workspace identifiers).

    ``status`` / ``stage`` / ``error_code`` are plain strings without CHECKs
    (``app/persistence/chat_run_states.py``): new stages or codes must not need a migration.
    ``id`` is a random UUID: it is never guessable, and reads are additionally scoped by ``owner_hash``.
    """

    __tablename__ = 'chat_runs'

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    # ── frozen request ─────────────────────────────────────────────────────
    slug = db.Column(db.String(120), nullable=False)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id', ondelete='SET NULL'), nullable=True, index=True)
    conversation_id_in = db.Column(db.String(64), nullable=True)
    model_key_in = db.Column(db.String(120), nullable=True)
    question = db.Column(db.Text, nullable=False)
    reset_history = db.Column(db.Boolean, nullable=False, default=False, server_default=sa.false())
    is_staff = db.Column(db.Boolean, nullable=False, default=False, server_default=sa.false())
    # HMAC of the authorized context (see ``session_owner``): the only one allowed to read or cancel the run.
    owner_hash = db.Column(db.String(64), nullable=False)
    user_key = db.Column(db.String(200), nullable=True)
    source = db.Column(db.String(30), nullable=False, default=chat_run_states.SOURCE_CHAT,
                       server_default=chat_run_states.SOURCE_CHAT)
    # ── queue state ────────────────────────────────────────────────────────
    status = db.Column(db.String(30), nullable=False, default=chat_run_states.STATUS_QUEUED,
                       server_default=chat_run_states.STATUS_QUEUED)
    stage = db.Column(db.String(40), nullable=True)
    worker_id = db.Column(db.String(120), nullable=True)
    heartbeat_at = db.Column(db.DateTime, nullable=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True)
    cancel_requested_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    claimed_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    # ── outcome ────────────────────────────────────────────────────────────
    result_json = db.Column(db.JSON, nullable=True)
    error_code = db.Column(db.String(80), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    diagnostic_id = db.Column(db.String(32), nullable=True)

    report = db.relationship('Report')

    __table_args__ = (
        db.Index('ix_chat_runs_status_created', 'status', 'created_at'),
        db.Index('ix_chat_runs_owner_status', 'owner_hash', 'status'),
        db.Index('ix_chat_runs_finished_at', 'finished_at'),
    )


class FuturaEmpresa(db.Model):
    """Pending company approval from external system."""

    __tablename__ = 'futuras_empresas'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    external_id = db.Column(db.String(200), nullable=False, unique=True)
    nombre = db.Column(db.String(200), nullable=False)
    cuit = db.Column(db.String(20), nullable=True)
    email = db.Column(db.String(200), nullable=True)
    telefono = db.Column(db.String(50), nullable=True)
    direccion = db.Column(db.String(500), nullable=True)
    datos_adicionales = db.Column(db.Text, nullable=True)
    estado = db.Column(db.String(20), default='pendiente', nullable=False)
    fecha_recepcion = db.Column(db.DateTime, default=_utcnow, nullable=False)
    fecha_procesamiento = db.Column(db.DateTime, nullable=True)
    procesado_por_user_id = db.Column(db.BigInteger, db.ForeignKey('users.id'), nullable=True)
    empresa_id = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id'), nullable=True)
    notas = db.Column(db.Text, nullable=True)

    procesado_por = db.relationship('User', foreign_keys=[procesado_por_user_id])
    empresa = db.relationship('Empresa', foreign_keys=[empresa_id])


class BillingLimit(db.Model):
    """Persisted billing limits for empresa/global scopes."""

    __tablename__ = 'billing_limits'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    scope_type = db.Column(db.String(20), nullable=False, index=True)
    scope_id = db.Column(db.String(120), nullable=True, index=True)
    period_type = db.Column(db.String(30), nullable=False, default='monthly_anniversary')
    limit_usd = db.Column(db.Float, nullable=False)
    currency = db.Column(db.String(10), nullable=False, default='USD')
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    cycle_anchor_day = db.Column(db.Integer, nullable=True, default=1)
    starts_at = db.Column(db.DateTime, nullable=True)
    ends_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)


class AgentPromptConfig(db.Model):
    """Persisted additional agent instructions for global/empresa/report scopes."""

    __tablename__ = 'agent_prompt_configs'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    scope_type = db.Column(db.String(20), nullable=False, index=True)
    scope_id = db.Column(db.String(120), nullable=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    instructions = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    starts_at = db.Column(db.DateTime, nullable=True)
    ends_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    __table_args__ = (
        db.Index('ix_agent_prompt_configs_scope', 'scope_type', 'scope_id'),
    )


class AIModelPricing(db.Model):
    """Persisted pricing by provider/model/event type."""

    __tablename__ = 'ai_model_pricing'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    provider = db.Column(db.String(50), nullable=False, index=True)
    model = db.Column(db.String(120), nullable=False, index=True)
    event_type = db.Column(db.String(30), nullable=False, index=True)
    service_tier = db.Column(db.String(50), nullable=True, index=True)
    pricing_tier = db.Column(db.String(50), nullable=True, index=True)
    gateway = db.Column(db.String(50), nullable=True, index=True)
    context_band = db.Column(db.String(20), nullable=True, index=True)
    source_url = db.Column(db.String(500), nullable=True)
    currency = db.Column(db.String(10), nullable=False, default='USD')
    input_cost_per_million_usd = db.Column(db.Numeric(20, 9), nullable=True)
    output_cost_per_million_usd = db.Column(db.Numeric(20, 9), nullable=True)
    cache_write_cost_per_million_usd = db.Column(db.Numeric(20, 9), nullable=True)
    cache_read_cost_per_million_usd = db.Column(db.Numeric(20, 9), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    effective_from = db.Column(db.DateTime, default=_utcnow, nullable=False, index=True)
    effective_to = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    usage_events = db.relationship('AIUsageEvent', back_populates='pricing', lazy='dynamic')


class AIModelConfig(db.Model):
    """Provider-neutral model catalog. Secrets always come from environment/config."""

    __tablename__ = 'ai_model_configs'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    model_key = db.Column(db.String(120), nullable=False, unique=True, index=True)
    display_name = db.Column(db.String(160), nullable=False)
    provider = db.Column(db.String(50), nullable=False, index=True)
    physical_model = db.Column(db.String(200), nullable=False)
    gateway = db.Column(db.String(50), nullable=False, default='direct')
    enabled = db.Column(db.Boolean, nullable=False, default=False, index=True)
    client_selectable = db.Column(db.Boolean, nullable=False, default=False, index=True)
    validation_status = db.Column(db.String(30), nullable=False, default='pending', index=True)
    validated_at = db.Column(db.DateTime, nullable=True)
    supports_tools = db.Column(db.Boolean, nullable=False, default=True)
    supports_reasoning = db.Column(db.Boolean, nullable=False, default=False)
    supports_cache_key = db.Column(db.Boolean, nullable=False, default=False)
    supports_flex = db.Column(db.Boolean, nullable=False, default=False)
    context_window = db.Column(db.Integer, nullable=False, default=200000)
    max_output_tokens = db.Column(db.Integer, nullable=False, default=4096)
    default_reasoning_effort = db.Column(db.String(30), nullable=True)
    default_verbosity = db.Column(db.String(10), nullable=True)
    default_service_tier = db.Column(db.String(50), nullable=True)
    pricing_tier = db.Column(db.String(50), nullable=True)
    provider_options_json = db.Column(db.JSON, nullable=True)
    family_key = db.Column(db.String(80), nullable=True, index=True)
    family_options_json = db.Column(db.JSON, nullable=True)
    thinking_mode = db.Column(db.String(10), nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    role_assignments = db.relationship('AIModelRoleAssignment', back_populates='model', cascade='all, delete-orphan')
    grants = db.relationship('AIModelGrant', back_populates='model', cascade='all, delete-orphan')


class AIModelRoleAssignment(db.Model):
    """Model assignment for a KLARA role with report > empresa > global precedence."""

    __tablename__ = 'ai_model_role_assignments'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    model_id = db.Column(db.BigInteger, db.ForeignKey('ai_model_configs.id', ondelete='CASCADE'), nullable=True, index=True)
    role = db.Column(db.String(50), nullable=False, index=True)
    strategy = db.Column(db.String(30), nullable=False, default='model')
    scope_type = db.Column(db.String(20), nullable=False, index=True)
    scope_id = db.Column(db.String(120), nullable=True, index=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    max_output_tokens = db.Column(db.Integer, nullable=True)
    reasoning_effort = db.Column(db.String(30), nullable=True)
    thinking_mode = db.Column(db.String(10), nullable=True)
    service_tier = db.Column(db.String(50), nullable=True)
    provider_options_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    model = db.relationship('AIModelConfig', back_populates='role_assignments')

    __table_args__ = (
        db.Index('ix_ai_model_role_scope', 'role', 'scope_type', 'scope_id', 'is_active'),
    )


class AIModelGrant(db.Model):
    """Allowlist/default policy for models at global, empresa or report scope."""

    __tablename__ = 'ai_model_grants'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    model_id = db.Column(db.BigInteger, db.ForeignKey('ai_model_configs.id', ondelete='CASCADE'), nullable=False, index=True)
    scope_type = db.Column(db.String(20), nullable=False, index=True)
    scope_id = db.Column(db.String(120), nullable=True, index=True)
    allowed = db.Column(db.Boolean, nullable=False, default=True)
    is_default = db.Column(db.Boolean, nullable=False, default=False)
    client_selectable = db.Column(db.Boolean, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    model = db.relationship('AIModelConfig', back_populates='grants')

    __table_args__ = (
        db.Index('ix_ai_model_grant_scope', 'scope_type', 'scope_id', 'allowed'),
    )


class AIUsageEvent(db.Model):
    """Granular persisted AI usage/cost event for billing enforcement."""

    __tablename__ = 'ai_usage_events'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False, index=True)

    session_id = db.Column(db.BigInteger, db.ForeignKey('chat_sessions.id', ondelete='SET NULL'), nullable=True, index=True)
    message_id = db.Column(db.BigInteger, db.ForeignKey('chat_messages.id', ondelete='SET NULL'), nullable=True, index=True)
    workspace_id_fk = db.Column(db.BigInteger, db.ForeignKey('workspaces.id', ondelete='SET NULL'), nullable=True, index=True)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id', ondelete='SET NULL'), nullable=True, index=True)
    empresa_id = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='SET NULL'), nullable=True, index=True)

    billing_scope_type = db.Column(db.String(20), nullable=False, index=True)
    billing_scope_id = db.Column(db.String(120), nullable=True, index=True)

    source_type = db.Column(db.String(30), nullable=False, index=True)
    trigger_type = db.Column(db.String(30), nullable=False)
    provider = db.Column(db.String(50), nullable=False, index=True)
    model = db.Column(db.String(120), nullable=False, index=True)
    model_key = db.Column(db.String(120), nullable=True, index=True)
    gateway = db.Column(db.String(50), nullable=True)
    service_tier = db.Column(db.String(50), nullable=True)
    pricing_tier = db.Column(db.String(50), nullable=True)
    context_band = db.Column(db.String(20), nullable=True)
    billing_status = db.Column(db.String(30), nullable=False, default='verified', index=True)
    reserved_cost_usd = db.Column(db.Numeric(20, 12), nullable=True)
    effective_thinking_mode = db.Column(db.String(10), nullable=True)
    actual_model = db.Column(db.String(200), nullable=True)
    event_type = db.Column(db.String(30), nullable=False, index=True)
    operation_name = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='success')

    input_tokens = db.Column(db.Integer, nullable=True)
    output_tokens = db.Column(db.Integer, nullable=True)
    total_tokens = db.Column(db.Integer, nullable=True)
    cached_input_tokens = db.Column(db.Integer, nullable=True)
    cache_write_tokens = db.Column(db.Integer, nullable=True)
    cache_read_tokens = db.Column(db.Integer, nullable=True)

    input_cost_usd = db.Column(db.Numeric(20, 12), nullable=True)
    output_cost_usd = db.Column(db.Numeric(20, 12), nullable=True)
    cache_write_cost_usd = db.Column(db.Numeric(20, 12), nullable=True)
    cache_read_cost_usd = db.Column(db.Numeric(20, 12), nullable=True)
    total_cost_usd = db.Column(db.Numeric(20, 12), nullable=True)
    currency = db.Column(db.String(10), nullable=False, default='USD')

    pricing_id = db.Column(db.BigInteger, db.ForeignKey('ai_model_pricing.id', ondelete='SET NULL'), nullable=True, index=True)
    trace_id = db.Column(db.String(120), nullable=True)
    observation_id = db.Column(db.String(120), nullable=True)
    metadata_json = db.Column(db.JSON, nullable=True)

    session = db.relationship('ChatSession', back_populates='usage_events')
    message = db.relationship('ChatMessage', back_populates='usage_events')
    workspace = db.relationship('Workspace')
    report = db.relationship('Report')
    empresa = db.relationship('Empresa')
    pricing = db.relationship('AIModelPricing', back_populates='usage_events')

    __table_args__ = (
        db.Index('ix_ai_usage_events_empresa_created', 'empresa_id', 'created_at'),
        db.Index('ix_ai_usage_events_report_created', 'report_id_fk', 'created_at'),
        db.Index('ix_ai_usage_events_workspace_created', 'workspace_id_fk', 'created_at'),
        db.Index('ix_ai_usage_events_provider_model', 'provider', 'model'),
    )


class ModelEvaluationRun(db.Model):
    """A reproducible evaluation of one or more model/decision configurations."""

    __tablename__ = 'model_evaluation_runs'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    name = db.Column(db.String(200), nullable=False)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id', ondelete='SET NULL'), nullable=True, index=True)
    requested_by_user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    mode = db.Column(db.String(30), nullable=False, default='independent')
    cache_mode = db.Column(db.String(30), nullable=False, default='cold')
    status = db.Column(db.String(30), nullable=False, default='pending', index=True)
    configuration_json = db.Column(db.JSON, nullable=True)
    summary_json = db.Column(db.JSON, nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    total_cases = db.Column(db.Integer, nullable=False, default=0)
    completed_cases = db.Column(db.Integer, nullable=False, default=0)
    worker_id = db.Column(db.String(120), nullable=True, index=True)
    heartbeat_at = db.Column(db.DateTime, nullable=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True, index=True)
    cancel_requested_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)

    report = db.relationship('Report')
    requested_by = db.relationship('User', foreign_keys=[requested_by_user_id])
    cases = db.relationship(
        'ModelEvaluationCase', back_populates='run', lazy='dynamic',
        cascade='all, delete-orphan', order_by='ModelEvaluationCase.sequence_index'
    )


class ModelEvaluationCase(db.Model):
    """One model/question execution and its complete observable outcome."""

    __tablename__ = 'model_evaluation_cases'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    run_id = db.Column(db.BigInteger, db.ForeignKey('model_evaluation_runs.id', ondelete='CASCADE'), nullable=False, index=True)
    sequence_index = db.Column(db.Integer, nullable=False)
    question = db.Column(db.Text, nullable=False)
    expected_answer = db.Column(db.Text, nullable=True)
    answer = db.Column(db.Text, nullable=True)
    model_key = db.Column(db.String(120), nullable=False, index=True)
    cache_mode = db.Column(db.String(30), nullable=False, default='cold')
    provider = db.Column(db.String(50), nullable=True)
    physical_model = db.Column(db.String(200), nullable=True)
    actual_model = db.Column(db.String(200), nullable=True)
    gateway = db.Column(db.String(50), nullable=True)
    service_tier = db.Column(db.String(50), nullable=True)
    status = db.Column(db.String(30), nullable=False, default='pending', index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    latency_ms = db.Column(db.Integer, nullable=True)
    input_tokens = db.Column(db.Integer, nullable=True)
    output_tokens = db.Column(db.Integer, nullable=True)
    cache_read_tokens = db.Column(db.Integer, nullable=True)
    cache_write_tokens = db.Column(db.Integer, nullable=True)
    reasoning_tokens = db.Column(db.Integer, nullable=True)
    main_model_cost = db.Column(db.Float, nullable=True)
    decision_layer_cost = db.Column(db.Float, nullable=True)
    pipeline_total_cost = db.Column(db.Float, nullable=True)
    selected_skills_json = db.Column(db.JSON, nullable=True)
    candidate_skills_json = db.Column(db.JSON, nullable=True)
    complexity_assessment_json = db.Column(db.JSON, nullable=True)
    execution_policy_json = db.Column(db.JSON, nullable=True)
    tools_called_json = db.Column(db.JSON, nullable=True)
    dax_query = db.Column(db.Text, nullable=True)
    tool_rounds = db.Column(db.Integer, nullable=True)
    failure_reason = db.Column(db.String(120), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    trace_id = db.Column(db.String(120), nullable=True)
    metrics_json = db.Column(db.JSON, nullable=True)
    review_status = db.Column(db.String(30), nullable=False, default='unreviewed', index=True)
    review_notes = db.Column(db.Text, nullable=True)
    reviewed_by_user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)

    run = db.relationship('ModelEvaluationRun', back_populates='cases')
    reviewed_by = db.relationship('User', foreign_keys=[reviewed_by_user_id])

    __table_args__ = (
        db.Index('ix_model_evaluation_case_run_model', 'run_id', 'model_key'),
        db.UniqueConstraint('run_id', 'sequence_index', name='uq_model_evaluation_case_run_sequence'),
    )


def _sql_in(column, values):
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


# One OPEN run per schedule occurrence (retries keep the finished ones as history). Shared by the model
# and its migration test so both build exactly the same partial index.
OPEN_RUN_PER_OCCURRENCE_WHERE = (
    f"schedule_occurrence_id IS NOT NULL AND {_sql_in('status', run_states.OPEN_STATUSES)}")


class AnalyticalReportDefinition(db.Model):
    """Saved configuration of an analytical report (Reporting domain).

    Not the Power BI ``Report``: it only references it. Editing a definition never
    rewrites history, because every ``ReportRun`` keeps its own snapshot.
    """

    __tablename__ = 'analytical_report_definitions'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    name = db.Column(db.String(200), nullable=False)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id', ondelete='CASCADE'), nullable=False, index=True)
    strategy = db.Column(db.String(30), nullable=False, default='fixed')  # fixed | coordinated
    analysis_model_key = db.Column(db.String(120), nullable=True)
    analysis_service_tier = db.Column(db.String(50), nullable=True)  # None = the model's configured tier
    # Free text typed by the user.
    structure_prompt = db.Column(db.Text, nullable=True)
    # V1.3: the CURRENT interpretation of ``structure_prompt`` (ReportStructureSpec). Written together
    # and atomically by an explicit compile; stale when ``structure_input_hash`` no longer matches the
    # prompt + questions. Execution details of the planner stay in the AI usage ledger, not here.
    structure_spec_json = db.Column(db.JSON, nullable=True)
    structure_schema_version = db.Column(db.String(20), nullable=True)
    structure_input_hash = db.Column(db.String(64), nullable=True)
    structure_compiled_at = db.Column(db.DateTime, nullable=True)
    # {"source": interpreted|fallback, "warnings": [...], "planner": {model_key,...}, "error": {...}|None}
    structure_compile_json = db.Column(db.JSON, nullable=True)
    # Room for future settings so new options do not need a column each.
    config_json = db.Column(db.JSON, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_by_user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    report = db.relationship('Report')
    questions = db.relationship(
        'AnalyticalReportQuestion', back_populates='definition', lazy='select',
        cascade='all, delete-orphan', order_by='AnalyticalReportQuestion.position',
    )


class AnalyticalReportQuestion(db.Model):
    """One question of a definition. ``key`` is its identity; ``position`` is only its order."""

    __tablename__ = 'analytical_report_questions'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    definition_id = db.Column(
        db.BigInteger, db.ForeignKey('analytical_report_definitions.id', ondelete='CASCADE'),
        nullable=False, index=True)
    key = db.Column(db.String(80), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    question = db.Column(db.Text, nullable=False)
    position = db.Column(db.Integer, nullable=False, default=0)
    required_skill_keys_json = db.Column(db.JSON, nullable=False, default=list)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    definition = db.relationship('AnalyticalReportDefinition', back_populates='questions')

    __table_args__ = (
        db.UniqueConstraint('definition_id', 'key', name='uq_analytical_report_question_key'),
    )


class ReportRun(db.Model):
    """One durable execution of a definition.

    ``id`` IS the ``report_run_id`` used by the pipeline, ``AIUsageEvent.metadata_json``
    and ``ReportCostService``: it is created here, before executing, and injected down.
    ``definition_snapshot_json`` freezes what was actually run.
    """

    __tablename__ = 'report_runs'

    id = db.Column(db.String(36), primary_key=True, default=lambda: uuid.uuid4().hex)
    definition_id = db.Column(
        db.BigInteger, db.ForeignKey('analytical_report_definitions.id', ondelete='SET NULL'),
        nullable=True, index=True)
    report_id_fk = db.Column(db.BigInteger, db.ForeignKey('reports.id', ondelete='CASCADE'), nullable=False, index=True)
    requested_by_user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    # queued | running | completed | completed_with_errors | failed | cancel_requested | cancelled
    status = db.Column(db.String(30), nullable=False, default='queued', index=True)
    # preflight | analysis | coordination | writing | rendering (independent of status)
    current_stage = db.Column(db.String(30), nullable=True)
    progress_current = db.Column(db.Integer, nullable=False, default=0)
    progress_total = db.Column(db.Integer, nullable=False, default=0)
    snapshot_schema_version = db.Column(db.Integer, nullable=False, default=1)
    definition_snapshot_json = db.Column(db.JSON, nullable=False)
    # Outcome that is not a section: writer status, coordination debug and (DEPRECATED, legacy
    # fallback only) a mirror of the FinalReport; the source of truth is ReportRunArtifact.
    result_json = db.Column(db.JSON, nullable=True)
    error_code = db.Column(db.String(80), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    worker_id = db.Column(db.String(120), nullable=True, index=True)
    heartbeat_at = db.Column(db.DateTime, nullable=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True, index=True)
    cancel_requested_at = db.Column(db.DateTime, nullable=True)
    # manual | scheduled (``app/persistence/run_states.py``). A scheduled run points at its occurrence; the
    # occurrence has no column back (no FK cycle): its runs are the rows that point at it.
    trigger_source = db.Column(db.String(20), nullable=False, default=run_states.TRIGGER_MANUAL,
                               server_default=run_states.TRIGGER_MANUAL)
    schedule_occurrence_id = db.Column(
        db.BigInteger().with_variant(db.Integer, 'sqlite'),
        db.ForeignKey('report_schedule_occurrences.id', ondelete='SET NULL'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    # AI presentation (ai-html-v1): the HTML artifact of THIS run that is presented. NULL = the original
    # (first intact revision). Checked in code, not with a FK (see migration c0b1a2d3e4f5).
    presented_html_artifact_id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), nullable=True)

    definition = db.relationship('AnalyticalReportDefinition')
    report = db.relationship('Report')
    requested_by = db.relationship('User', foreign_keys=[requested_by_user_id])
    schedule_occurrence = db.relationship('ReportScheduleOccurrence', back_populates='runs')
    sections = db.relationship(
        'ReportRunSection', back_populates='run', lazy='select',
        cascade='all, delete-orphan', order_by='ReportRunSection.position, ReportRunSection.sequence',
    )
    artifacts = db.relationship(
        'ReportRunArtifact', back_populates='run', lazy='select',
        cascade='all, delete-orphan', passive_deletes=True, order_by='ReportRunArtifact.id',
    )
    # No delete cascade and passive_deletes='all': the ORM must never try to nullify or remove a
    # review; deleting a run that has one is refused by the database (ON DELETE RESTRICT).
    reviews = db.relationship(
        'ReportReview', back_populates='run', lazy='select', passive_deletes='all',
        order_by='ReportReview.round',
    )

    __table_args__ = (
        db.Index('ix_report_runs_status_created', 'status', 'created_at'),
        db.Index('uq_report_runs_open_occurrence', 'schedule_occurrence_id', unique=True,
                 postgresql_where=sa.text(OPEN_RUN_PER_OCCURRENCE_WHERE),
                 sqlite_where=sa.text(OPEN_RUN_PER_OCCURRENCE_WHERE)),
    )


class ReportSchedule(db.Model):
    """Recurring configuration that produces ``ReportScheduleOccurrence`` rows (Phase 3).

    Several schedules may point at the same definition. ``next_run_at`` is the next due instant (naive
    UTC, like every column here); it is NULL while the schedule is paused. Policies are plain strings
    (``app/persistence/schedule_states.py``) without CHECKs: new values must not need a migration.
    ``refresh_deadline_hours`` / ``misfire_grace_hours`` NULL = the server default.
    """

    __tablename__ = 'report_schedules'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    definition_id = db.Column(
        db.BigInteger, db.ForeignKey('analytical_report_definitions.id', ondelete='CASCADE'),
        nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    frequency = db.Column(db.String(20), nullable=False)          # weekly | monthly
    weekday = db.Column(db.Integer, nullable=True)                # weekly: 0 = Monday
    day_of_month = db.Column(db.Integer, nullable=True)           # monthly: 1-31 (clamped to the month)
    local_time = db.Column(db.Time, nullable=False)
    timezone = db.Column(db.String(64), nullable=False)           # IANA name
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    next_run_at = db.Column(db.DateTime, nullable=True)
    freshness_policy = db.Column(db.String(60), nullable=False, default=schedule_states.DEFAULT_FRESHNESS_POLICY)
    refresh_deadline_hours = db.Column(db.Integer, nullable=True)
    misfire_policy = db.Column(db.String(40), nullable=False, default=schedule_states.DEFAULT_MISFIRE_POLICY)
    misfire_grace_hours = db.Column(db.Integer, nullable=True)
    config_json = db.Column(db.JSON, nullable=True)
    created_by_user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    definition = db.relationship('AnalyticalReportDefinition')
    occurrences = db.relationship(
        'ReportScheduleOccurrence', back_populates='schedule', lazy='select',
        cascade='all, delete-orphan', passive_deletes=True, order_by='ReportScheduleOccurrence.scheduled_for',
    )

    __table_args__ = (
        db.Index('ix_report_schedules_due', 'is_active', 'next_run_at'),
    )


class ReportScheduleOccurrence(db.Model):
    """One due instance of a schedule, unique per ``(schedule_id, scheduled_for)``.

    Its analytical period and the definition snapshot are frozen when it is materialised, so a definition
    edited while waiting for Power BI never changes what this occurrence runs. ``definition_snapshot_json``
    is NULL only when the definition was not runnable (the occurrence is then ``blocked``).
    """

    __tablename__ = 'report_schedule_occurrences'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    schedule_id = db.Column(
        db.BigInteger().with_variant(db.Integer, 'sqlite'),
        db.ForeignKey('report_schedules.id', ondelete='CASCADE'), nullable=False)
    scheduled_for = db.Column(db.DateTime, nullable=False)
    trigger_source = db.Column(db.String(20), nullable=False,
                               default=schedule_states.OCCURRENCE_SOURCE_SCHEDULED)
    status = db.Column(db.String(30), nullable=False, default=schedule_states.OCCURRENCE_WAITING_DATA)
    period_start = db.Column(db.DateTime, nullable=False)
    period_end_exclusive = db.Column(db.DateTime, nullable=False)
    definition_snapshot_json = db.Column(db.JSON, nullable=True)
    refresh_deadline_at = db.Column(db.DateTime, nullable=True)
    refresh_checked_at = db.Column(db.DateTime, nullable=True)
    refresh_completed_at = db.Column(db.DateTime, nullable=True)
    next_check_at = db.Column(db.DateTime, nullable=True)
    check_attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    last_error_code = db.Column(db.String(80), nullable=True)
    last_error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    schedule = db.relationship('ReportSchedule', back_populates='occurrences')
    runs = db.relationship('ReportRun', back_populates='schedule_occurrence', lazy='select',
                           passive_deletes=True, order_by='ReportRun.created_at')

    __table_args__ = (
        db.UniqueConstraint('schedule_id', 'scheduled_for', name='uq_report_schedule_occurrence_slot'),
        db.Index('ix_report_schedule_occurrences_status_check', 'status', 'next_check_at'),
    )


class ProcessHeartbeat(db.Model):
    """Last sign of life of a background process instance (e.g. ``report-scheduler``), one row per instance.

    Written by the process itself on every poll; read by the admin UI to warn when the process is down.
    ``process`` is a plain string (no CHECK): another process kind is one more value. ``interval_seconds`` is
    the instance's own poll interval, so readers judge staleness without knowing that process's settings.
    """

    __tablename__ = 'process_heartbeats'

    instance_id = db.Column(db.String(200), primary_key=True)
    process = db.Column(db.String(60), nullable=False)
    host = db.Column(db.String(255), nullable=True)
    pid = db.Column(db.Integer, nullable=True)
    started_at = db.Column(db.DateTime, nullable=False)
    last_seen_at = db.Column(db.DateTime, nullable=False)
    interval_seconds = db.Column(db.Integer, nullable=True)
    last_outcome = db.Column(db.String(20), nullable=True)
    details_json = db.Column(db.JSON, nullable=True)

    __table_args__ = (
        db.Index('ix_process_heartbeats_process_seen', 'process', 'last_seen_at'),
    )


class ReportDelivery(db.Model):
    """Distribution of an APPROVED review's PDF to one recipient over one channel (an outbox row).

    Created by the scheduler's ``deliver`` phase for approved reviews of scheduled runs, then sent by
    the same phase with retries. ``UNIQUE(review_id, channel, recipient)`` makes the same person never
    receive the same report twice. ``channel`` and ``status`` are plain strings without CHECKs
    (``app/persistence/delivery_states.py``): another channel (email) must not need a migration.
    ``schedule_id`` has no FK on purpose: deleting a schedule must not erase what was already sent.
    """

    __tablename__ = 'report_deliveries'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    review_id = db.Column(
        db.BigInteger().with_variant(db.Integer, 'sqlite'),
        db.ForeignKey('report_reviews.id', ondelete='RESTRICT'), nullable=False)
    report_run_id = db.Column(db.String(36), nullable=False, index=True)
    schedule_id = db.Column(db.BigInteger, nullable=True, index=True)
    channel = db.Column(db.String(30), nullable=False)
    recipient = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending', server_default='pending')
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    next_attempt_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    lease_until = db.Column(db.DateTime, nullable=True)
    provider_message_id = db.Column(db.String(200), nullable=True)
    last_error_code = db.Column(db.String(80), nullable=True)
    last_error_message = db.Column(db.Text, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('review_id', 'channel', 'recipient', name='uq_report_delivery_review_channel_recipient'),
        db.Index('ix_report_deliveries_due', 'status', 'next_attempt_at'),
    )


class ReportRunSection(db.Model):
    """Result of one analysis of a run, written as soon as it finishes.

    Tokens/costs live in ``AIUsageEvent`` (source of truth); only descriptive
    model info is copied here for display.
    """

    __tablename__ = 'report_run_sections'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    run_id = db.Column(db.String(36), db.ForeignKey('report_runs.id', ondelete='CASCADE'), nullable=False, index=True)
    question_key = db.Column(db.String(80), nullable=False)
    sequence = db.Column(db.Integer, nullable=False, default=0)  # order of COMPLETION within the run (not display order)
    title = db.Column(db.String(300), nullable=False)
    question = db.Column(db.Text, nullable=False)
    position = db.Column(db.Integer, nullable=False, default=0)  # logical/display order in this run (definition snapshot)
    origin = db.Column(db.String(20), nullable=False, default='definition')  # definition | coordinator
    status = db.Column(db.String(20), nullable=False)  # completed | failed
    answer = db.Column(db.Text, nullable=True)
    failure_reason = db.Column(db.String(120), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    recovered_errors_json = db.Column(db.JSON, nullable=True)
    dax_query = db.Column(db.Text, nullable=True)
    tools_called_json = db.Column(db.JSON, nullable=True)
    model_key = db.Column(db.String(120), nullable=True)
    model = db.Column(db.String(200), nullable=True)
    provider = db.Column(db.String(50), nullable=True)
    service_tier = db.Column(db.String(50), nullable=True)
    actual_service_tier = db.Column(db.String(50), nullable=True)
    input_tokens = db.Column(db.Integer, nullable=True)
    output_tokens = db.Column(db.Integer, nullable=True)
    latency_by_component_ms = db.Column(db.JSON, nullable=True)
    trace_id = db.Column(db.String(120), nullable=True)
    semantic_notes_json = db.Column(db.JSON, nullable=True)
    skill_routing_json = db.Column(db.JSON, nullable=True)
    purpose = db.Column(db.Text, nullable=True)
    related_section_keys_json = db.Column(db.JSON, nullable=True)
    # V1.5 structured evidence (facts/series/tables of the DAX result behind ``answer``) as ONE JSON document,
    # plus the version of its own schema so an old payload is never read under a newer contract.
    evidence_json = db.Column(db.JSON, nullable=True)
    evidence_schema_version = db.Column(db.String(10), nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    run = db.relationship('ReportRun', back_populates='sections')

    __table_args__ = (
        db.UniqueConstraint('run_id', 'question_key', name='uq_report_run_section_key'),
    )


class ReportRunArtifact(db.Model):
    """Immutable output derived from a ``ReportRun`` (FinalReport JSON, HTML, later PDF...).

    One table for every kind: ``artifact_type`` + the version columns say which contract
    produced the content. Rows are insert-only; a regeneration (e.g. a newer HTML
    renderer over the same FinalReport) is a NEW row with the next ``revision`` so the
    original keeps existing. Identity = ``(report_run_id, artifact_type, revision)``;
    ``revision`` counts generations per run and type, which avoids NULL-bearing unique
    keys (``renderer_version`` is NULL for a FinalReport).

    Text content (JSON is stored as canonical JSON text, not as a JSON column, so the
    stored bytes are exactly what ``sha256`` covers) goes in ``content_text``; binary
    content (PDF) in ``content_bytes``. Exactly one is set.
    """

    __tablename__ = 'report_run_artifacts'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    report_run_id = db.Column(
        db.String(36), db.ForeignKey('report_runs.id', ondelete='CASCADE'), nullable=False, index=True)
    artifact_type = db.Column(db.String(40), nullable=False)       # final_report | html | (pdf | markdown ...)
    revision = db.Column(db.Integer, nullable=False, default=1)
    schema_version = db.Column(db.String(20), nullable=True)       # FinalReport schema the content follows
    renderer_version = db.Column(db.String(40), nullable=True)     # e.g. html-v1 (derived artifacts only)
    content_type = db.Column(db.String(100), nullable=False)
    content_text = db.Column(db.Text, nullable=True)
    content_bytes = db.Column(db.LargeBinary, nullable=True)
    sha256 = db.Column(db.String(64), nullable=False)
    size_bytes = db.Column(db.Integer, nullable=False)
    metadata_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    run = db.relationship('ReportRun', back_populates='artifacts')

    __table_args__ = (
        db.UniqueConstraint('report_run_id', 'artifact_type', 'revision', name='uq_report_run_artifact_revision'),
        db.Index('ix_report_run_artifacts_run_type', 'report_run_id', 'artifact_type'),
        # Redundant with the primary key; it exists so ``report_reviews`` can reference the PAIR
        # (artifact id, run id) and the database guarantees an artifact belongs to the review's run.
        db.Index('uq_report_run_artifact_id_run', 'id', 'report_run_id', unique=True),
    )


class ReportReview(db.Model):
    """Human review of ONE persisted PDF of a ``ReportRun`` (staff approve/reject).

    Domain rules live in the review service; the database enforces what must hold even if the
    code is wrong: CHECKs for coherence, composite RESTRICT foreign keys (an artifact belongs to
    the review's run and cannot be deleted while referenced) and triggers
    (``app/persistence/review_triggers.py``) for immutability. ``draft`` is the preparation lock:
    the row exists (unique per run and round) before the PDF is rendered.

    ``round`` allows a later re-review of the same run without a schema change; only round 1 is
    used for now. ``submitted_by_user_id`` is nullable by design (users can be deleted, and the
    scheduler will submit without a human actor).
    """

    __tablename__ = 'report_reviews'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    report_run_id = db.Column(
        db.String(36), db.ForeignKey('report_runs.id', ondelete='RESTRICT'), nullable=False)
    round = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    status = db.Column(db.String(20), nullable=False, default=review_states.STATUS_DRAFT,
                       server_default=review_states.STATUS_DRAFT)
    # Artifact references (composite FKs below). Ids only: no ORM relationship, so reading a review
    # never loads PDF bytes.
    pdf_artifact_id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), nullable=True)
    pdf_sha256 = db.Column(db.String(64), nullable=True)
    final_report_artifact_id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), nullable=True)
    html_artifact_id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), nullable=True)
    submitted_by_user_id = db.Column(
        db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    submitted_at = db.Column(db.DateTime, nullable=True)
    decided_by_user_id = db.Column(
        db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    decided_at = db.Column(db.DateTime, nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    run = db.relationship('ReportRun', back_populates='reviews')
    submitted_by = db.relationship('User', foreign_keys=[submitted_by_user_id])
    decided_by = db.relationship('User', foreign_keys=[decided_by_user_id])
    events = db.relationship(
        'ReportReviewEvent', back_populates='review', lazy='select', passive_deletes='all',
        order_by='ReportReviewEvent.id',
    )

    __table_args__ = (
        db.UniqueConstraint('report_run_id', 'round', name='uq_report_review_run_round'),
        db.CheckConstraint(_sql_in('status', review_states.STATUSES), name='ck_report_review_status'),
        db.CheckConstraint("status = 'draft' OR (pdf_artifact_id IS NOT NULL AND pdf_sha256 IS NOT NULL)",
                           name='ck_report_review_pdf_when_submitted'),
        db.CheckConstraint("status = 'draft' OR submitted_at IS NOT NULL",
                           name='ck_report_review_submitted_at'),
        db.CheckConstraint(f"NOT ({_sql_in('status', review_states.DECIDED_STATUSES)}) OR decided_at IS NOT NULL",
                           name='ck_report_review_decided_at'),
        db.CheckConstraint(
            "status <> 'rejected' OR (rejection_reason IS NOT NULL AND length(trim(rejection_reason)) > 0)",
            name='ck_report_review_rejection_reason'),
        db.ForeignKeyConstraint(
            ['pdf_artifact_id', 'report_run_id'],
            ['report_run_artifacts.id', 'report_run_artifacts.report_run_id'],
            ondelete='RESTRICT', name='fk_report_review_pdf'),
        db.ForeignKeyConstraint(
            ['html_artifact_id', 'report_run_id'],
            ['report_run_artifacts.id', 'report_run_artifacts.report_run_id'],
            ondelete='RESTRICT', name='fk_report_review_html'),
        db.ForeignKeyConstraint(
            ['final_report_artifact_id', 'report_run_id'],
            ['report_run_artifacts.id', 'report_run_artifacts.report_run_id'],
            ondelete='RESTRICT', name='fk_report_review_final_report'),
        db.Index('ix_report_reviews_status_submitted', 'status', 'submitted_at'),
    )


class ReportReviewEvent(db.Model):
    """Append-only audit trail of a review (the database refuses UPDATE and DELETE).

    ``actor_user_id`` becomes NULL if the user is deleted, so the actor's identity is also
    snapshotted in ``metadata_json`` by the review service. ``event_type`` has no CHECK on
    purpose: a new kind of event must not need a migration.
    """

    __tablename__ = 'report_review_events'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    review_id = db.Column(
        db.BigInteger().with_variant(db.Integer, 'sqlite'),
        db.ForeignKey('report_reviews.id', ondelete='RESTRICT'), nullable=False)
    actor_user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    event_type = db.Column(db.String(40), nullable=False)
    previous_status = db.Column(db.String(20), nullable=True)
    new_status = db.Column(db.String(20), nullable=True)
    comment = db.Column(db.Text, nullable=True)
    metadata_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    review = db.relationship('ReportReview', back_populates='events')
    actor = db.relationship('User', foreign_keys=[actor_user_id])

    __table_args__ = (
        db.Index('ix_report_review_events_review', 'review_id', 'id'),
    )


review_triggers.install(reviews=ReportReview.__table__, events=ReportReviewEvent.__table__)


class WhatsAppAuthorizedNumber(db.Model):
    """Admin-granted access: a phone number authorized to query a given report."""

    __tablename__ = 'whatsapp_authorized_numbers'

    id = db.Column(db.Integer, primary_key=True)
    phone_number = db.Column(db.String(30), nullable=False, index=True)
    empresa_id_fk = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='CASCADE'), nullable=False)
    report_id_fk = db.Column(db.Integer, db.ForeignKey('reports.id', ondelete='CASCADE'), nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    empresa = db.relationship('Empresa', back_populates='whatsapp_authorized_numbers')
    report = db.relationship('Report')

    __table_args__ = (
        db.UniqueConstraint('phone_number', 'report_id_fk', name='uq_whatsapp_authorized_number_report'),
    )


class WhatsAppContact(db.Model):
    """Live phone↔report binding. report_id_fk is the currently active report;
    it is null while the user is choosing from a multi-report menu."""

    __tablename__ = 'whatsapp_contacts'

    id = db.Column(db.Integer, primary_key=True)
    phone_number = db.Column(db.String(30), unique=True, nullable=False, index=True)
    report_id_fk = db.Column(db.Integer, db.ForeignKey('reports.id', ondelete='CASCADE'), nullable=True)
    awaiting_report_selection = db.Column(db.Boolean, nullable=False, default=False)
    conversation_id = db.Column(db.Integer, db.ForeignKey('chat_sessions.id', ondelete='SET NULL'), nullable=True)
    is_processing = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    last_message_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    report = db.relationship('Report')
    session = db.relationship('ChatSession')

class McpAgentConfig(db.Model):
    """Configuración dinámica para servidores MCP."""

    __tablename__ = 'mcp_agent_configs'

    id = db.Column(db.BigInteger().with_variant(db.Integer, 'sqlite'), primary_key=True, autoincrement=True)
    public_id = db.Column(db.String(36), unique=True, nullable=False, default=_uuid4, index=True)
    api_key_hash = db.Column(db.String(256), unique=True, nullable=False, index=True)
    
    # Contexto Power BI
    workspace_id = db.Column(db.String(120), nullable=False)
    workspace_name = db.Column(db.String(200), nullable=False)
    dataset_id = db.Column(db.String(120), nullable=False)
    dataset_name = db.Column(db.String(200), nullable=False)
    model_key = db.Column(db.String(200), nullable=True, index=True)
    description = db.Column(db.Text, nullable=True)
    domain = db.Column(db.String(200), nullable=True)
    workspace_id_fk = db.Column(
        db.BigInteger, db.ForeignKey('workspaces.id', ondelete='SET NULL'), nullable=True
    )
    credential_report_id_fk = db.Column(
        db.BigInteger, db.ForeignKey('reports.id', ondelete='SET NULL'), nullable=True
    )
    skill_report_id_fk = db.Column(
        db.BigInteger,
        db.ForeignKey('reports.id', ondelete='SET NULL'),
        nullable=True,
        index=True,
    )
    
    # Opcional: Para auditoría o facturación
    empresa_id = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='SET NULL'), nullable=True)
    
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    
    empresa = db.relationship('Empresa')
    workspace = db.relationship('Workspace')
    credential_report = db.relationship(
        'Report', foreign_keys=[credential_report_id_fk]
    )
    skill_report = db.relationship('Report', foreign_keys=[skill_report_id_fk])
    empresa_links = db.relationship(
        'McpConfigEmpresa', back_populates='config', cascade='all, delete-orphan'
    )
    grants = db.relationship(
        'McpModelGrant', back_populates='config', cascade='all, delete-orphan'
    )


class UserEmpresa(db.Model):
    """Explicit company membership used as the MCP tenancy boundary."""

    __tablename__ = 'user_empresa'

    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    empresa_id = db.Column(
        db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='CASCADE'), primary_key=True
    )
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    user = db.relationship('User', back_populates='empresa_memberships')
    empresa = db.relationship('Empresa', back_populates='user_memberships')


class McpConfigEmpresa(db.Model):
    """Companies in which a semantic model can be granted."""

    __tablename__ = 'mcp_config_empresas'

    config_id = db.Column(
        _bigint_pk(), db.ForeignKey('mcp_agent_configs.id', ondelete='CASCADE'), primary_key=True
    )
    empresa_id = db.Column(
        db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='CASCADE'), primary_key=True
    )
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    config = db.relationship('McpAgentConfig', back_populates='empresa_links')
    empresa = db.relationship('Empresa', back_populates='mcp_config_links')


mcp_model_role_permission = db.Table(
    'mcp_model_role_permissions',
    db.Column(
        'role_id', _bigint_pk(), db.ForeignKey('mcp_model_roles.id', ondelete='CASCADE'), primary_key=True
    ),
    db.Column(
        'permission_id',
        _bigint_pk(),
        db.ForeignKey('permissions.id', ondelete='CASCADE'),
        primary_key=True,
    ),
)


class McpModelRole(db.Model):
    """Model-scoped role, intentionally separate from backoffice roles."""

    __tablename__ = 'mcp_model_roles'

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    name = db.Column(db.String(120), unique=True, nullable=False, index=True)
    description = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)

    permissions = db.relationship('Permission', secondary=mcp_model_role_permission)
    grants = db.relationship('McpModelGrant', back_populates='role')

    def has_permission(self, permission_name):
        return any(permission.name == permission_name for permission in self.permissions)


class McpModelGrant(db.Model):
    """A user's permission set for one model in one company context."""

    __tablename__ = 'mcp_model_grants'
    __table_args__ = (
        db.UniqueConstraint(
            'user_id', 'config_id', 'empresa_id', name='uq_mcp_grant_user_config_empresa'
        ),
    )


    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    public_id = db.Column(db.String(36), unique=True, nullable=False, default=_uuid4, index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    config_id = db.Column(
        _bigint_pk(), db.ForeignKey('mcp_agent_configs.id', ondelete='CASCADE'), nullable=False
    )
    empresa_id = db.Column(
        db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='CASCADE'), nullable=False
    )
    role_id = db.Column(
        _bigint_pk(), db.ForeignKey('mcp_model_roles.id', ondelete='RESTRICT'), nullable=False
    )
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    user = db.relationship('User', back_populates='mcp_grants')
    config = db.relationship('McpAgentConfig', back_populates='grants')
    empresa = db.relationship('Empresa')
    role = db.relationship('McpModelRole', back_populates='grants')


class McpOAuthClient(db.Model, ClientMixin):
    """Static or dynamically registered OAuth client for MCP connections."""

    __tablename__ = 'mcp_oauth_clients'
    __table_args__ = (
        db.CheckConstraint(
            "registration_method IN ('static', 'dynamic')",
            name='ck_mcp_oauth_clients_registration_method',
        ),
    )

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    client_id = db.Column(db.String(120), unique=True, nullable=False, index=True)
    client_secret_hash = db.Column(db.String(256), nullable=True)
    name = db.Column(db.String(200), nullable=False)
    redirect_uris = db.Column(db.JSON, nullable=False, default=list)
    allowed_scopes = db.Column(db.JSON, nullable=False, default=list)
    grant_types = db.Column(db.JSON, nullable=False, default=lambda: ['authorization_code', 'refresh_token'])
    response_types = db.Column(db.JSON, nullable=False, default=lambda: ['code'])
    token_endpoint_auth_method = db.Column(db.String(40), nullable=False, default='client_secret_basic')
    registration_method = db.Column(db.String(16), nullable=False, default='static')
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)

    def get_client_id(self):
        return self.client_id

    def get_default_redirect_uri(self):
        return (self.redirect_uris or [None])[0]

    def get_allowed_scope(self, scope):
        requested = (scope or ' '.join(self.allowed_scopes or [])).split()
        allowed = set(self.allowed_scopes or [])
        return ' '.join(item for item in requested if item in allowed)

    def check_redirect_uri(self, redirect_uri):
        return redirect_uri in (self.redirect_uris or [])

    def set_client_secret(self, raw_secret):
        self.client_secret_hash = generate_password_hash(raw_secret)

    def check_client_secret(self, client_secret):
        return bool(client_secret and self.client_secret_hash) and check_password_hash(
            self.client_secret_hash, client_secret
        )

    def check_endpoint_auth_method(self, method, endpoint):
        return endpoint != 'token' or secrets.compare_digest(self.token_endpoint_auth_method, method)

    def check_response_type(self, response_type):
        return response_type in (self.response_types or [])

    def check_grant_type(self, grant_type):
        return grant_type in (self.grant_types or [])


class McpOAuthAuthorizationRequest(db.Model):
    """Short-lived, single-use authorization state kept server-side."""

    __tablename__ = 'mcp_oauth_authorization_requests'

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    request_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    client_id = db.Column(db.String(120), nullable=False, index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    resource = db.Column(db.String(2048), nullable=False)
    request_uri = db.Column(db.Text, nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    consumed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)


class McpAuthorizationCode(db.Model, AuthorizationCodeMixin):
    __tablename__ = 'mcp_authorization_codes'

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    code_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    client_id = db.Column(db.String(120), nullable=False, index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    resource = db.Column(db.String(2048), nullable=False)
    redirect_uri = db.Column(db.Text, nullable=True)
    scope = db.Column(db.Text, nullable=True)
    nonce = db.Column(db.String(255), nullable=True)
    code_challenge = db.Column(db.String(255), nullable=True)
    code_challenge_method = db.Column(db.String(20), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    consumed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    user = db.relationship('User')

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode('utf-8')).hexdigest()

    def get_redirect_uri(self):
        return self.redirect_uri

    def get_scope(self):
        return self.scope

    def get_auth_time(self):
        return int(self.created_at.timestamp())

    def get_nonce(self):
        return self.nonce


class McpOAuthSession(db.Model):
    __tablename__ = 'mcp_oauth_sessions'

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    public_id = db.Column(db.String(36), unique=True, nullable=False, default=_uuid4, index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    client_id = db.Column(db.String(120), nullable=False, index=True)
    resource = db.Column(db.String(2048), nullable=False, index=True)
    scope = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True, index=True)
    revoke_reason = db.Column(db.String(200), nullable=True)

    user = db.relationship('User')

    @property
    def is_active(self):
        return self.revoked_at is None and bool(self.user and self.user.is_active)


class McpRefreshToken(db.Model, TokenMixin):
    __tablename__ = 'mcp_refresh_tokens'

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    session_id = db.Column(
        _bigint_pk(), db.ForeignKey('mcp_oauth_sessions.id', ondelete='CASCADE'), nullable=False
    )
    family_id = db.Column(db.String(36), nullable=False, default=_uuid4, index=True)
    client_id = db.Column(db.String(120), nullable=False, index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    resource = db.Column(db.String(2048), nullable=False)
    scope = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    revoked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    replaced_by_hash = db.Column(db.String(64), nullable=True)

    oauth_session = db.relationship('McpOAuthSession')
    user = db.relationship('User')

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode('utf-8')).hexdigest()

    def check_client(self, client):
        return self.client_id == client.get_client_id()

    def get_scope(self):
        return self.scope

    def get_expires_in(self):
        return max(0, int((_as_utc(self.expires_at) - _utcnow()).total_seconds()))

    def is_expired(self):
        return _as_utc(self.expires_at) <= _utcnow()

    def is_revoked(self):
        return self.revoked_at is not None or not self.oauth_session.is_active

    def get_user(self):
        return self.user

    def get_client(self):
        return McpOAuthClient.query.filter_by(client_id=self.client_id).first()


class McpSecurityAuditLog(db.Model):
    __tablename__ = 'mcp_security_audit_log'

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    event_type = db.Column(db.String(120), nullable=False, index=True)
    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    client_id = db.Column(db.String(120), nullable=True, index=True)
    session_public_id = db.Column(db.String(36), nullable=True, index=True)
    grant_public_id = db.Column(db.String(36), nullable=True, index=True)
    empresa_id = db.Column(db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='SET NULL'))
    outcome = db.Column(db.String(40), nullable=False, default='success')
    details = db.Column(db.JSON, nullable=False, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), default=_utcnow, nullable=False, index=True)


class McpInteraction(db.Model):
    """One logical analytical question captured from an MCP client.

    MCP clients (Claude Desktop, ChatGPT, other hosts) talk to Power BI
    through ``mcp-aklara``, which calls back into this Flask app's private
    broker (``/internal/mcp/*``) to resolve access, list/select skills and
    fetch relevant schema — but ``execute_dax_query`` itself runs directly
    against the Power BI REST API using the token handed out by
    ``/internal/mcp/resolve-access``. This backend never sees the DAX
    execution or the final answer, which may be produced entirely outside
    KLARA by the host MCP client, so only the user's question is persisted
    here — never an answer, cost, tokens or model, which would misrepresent
    something Klara never computed.

    Deduplication: a single user question can drive several broker calls
    (list-skills, select-skills, relevant-schema, possibly repeated). See
    ``app.services.mcp_interaction_service.record_mcp_question`` for the
    correlation/dedup strategy and its documented limitation (no explicit
    request/correlation id is available from mcp-aklara today).
    """

    __tablename__ = 'mcp_interactions'

    id = db.Column(_bigint_pk(), primary_key=True, autoincrement=True)
    created_at = db.Column(db.DateTime, default=_utcnow, nullable=False, index=True)
    question = db.Column(db.Text, nullable=False)

    empresa_id = db.Column(
        db.BigInteger, db.ForeignKey('clientes_privados.id', ondelete='SET NULL'), nullable=True, index=True
    )
    report_id_fk = db.Column(
        db.BigInteger, db.ForeignKey('reports.id', ondelete='SET NULL'), nullable=True, index=True
    )

    user_id = db.Column(db.BigInteger, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    mcp_session_public_id = db.Column(db.String(36), nullable=True, index=True)
    grant_public_id = db.Column(db.String(36), nullable=True, index=True)

    # Which broker call first captured this logical question: 'select_skills'
    # or 'relevant_schema' (the only two calls that carry the raw question).
    source_tool = db.Column(db.String(50), nullable=False)
    # Snapshot of User.is_staff at capture time.
    is_staff = db.Column(db.Boolean, default=False, nullable=False, server_default=sa.false())

    empresa = db.relationship('Empresa')
    report = db.relationship('Report')
    user = db.relationship('User')

    __table_args__ = (
        db.Index('ix_mcp_interactions_session_created', 'mcp_session_public_id', 'created_at'),
    )

