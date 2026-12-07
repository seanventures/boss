from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from sqlalchemy import text
from sqlalchemy.engine import Connection

from ..config import Settings
from ..identity import github_urls
from .core import emit_event, make_id
from .github_adapter import GitHubAdapter
from .receipts import ReceiptService
from .secret_backends import SecretUnavailable, backend_for, resolve_secret_ref
from .secret_refs import SecretRefNotFoundError, SecretRefService


logger = logging.getLogger(__name__)


class GitHubConnectionNotFoundError(RuntimeError):
    pass


class GitHubRepositoryBindingNotFoundError(RuntimeError):
    pass


#: Credential shapes that must never reach a stored message. A provider's own error body can
#: echo the request, and the request carried the token.
_CREDENTIAL_PATTERNS = (
    r"gh[pousr]_[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"sk-[A-Za-z0-9_\-]{16,}",
    r"(?i)bearer\s+[A-Za-z0-9._\-]{12,}",
    r"-----BEGIN[^-]+PRIVATE KEY-----",
    # A clone/remote URL can carry the token in its userinfo
    # (the user:password part before the host); strip the whole userinfo so
    # even a short or unknown-shaped secret never survives, keeping the host.
    r"//[^/\s:@]+:[^/\s@]+@",
    r"[A-Za-z0-9_\-]{40,}",          # anything long enough to be a credential we do not know
)


def _redact_credentials(error: BaseException, limit: int = 300) -> str:
    """The reason a call failed, with anything credential-shaped removed.

    Discarding the reason entirely — which is what this replaced — protects the token and
    costs the operator the one fact they needed. Redacting keeps both: "GitHub has no
    example-user/boss-sandbox visible to this token" is safe to store and is the whole answer.
    """
    text_value = str(error or "").strip() or error.__class__.__name__
    for pattern in _CREDENTIAL_PATTERNS:
        text_value = re.sub(pattern, "[redacted]", text_value)
    return text_value[:limit]


class GitHubConnectionStateError(RuntimeError):
    pass


class GitHubConnectionService:
    """Project-scoped GitHub connection and repository target registry.

    The registry stores only SecretRef pointers. Secret values are resolved at
    execution time and passed directly to the deterministic GitHub adapter.
    """

    AUTH_METHODS = {"github_app", "personal_access_token"}
    CONNECTION_STATUSES = {"configured", "active", "error", "disabled", "revoked"}
    REPOSITORY_ROLES = {"primary", "source", "upstream", "mirror"}
    REPOSITORY_STATUSES = {"active", "disabled"}
    REPOSITORY_PERMISSIONS = {"pull", "triage", "push", "maintain", "admin"}
    _REPOSITORY_PART = re.compile(r"^[A-Za-z0-9_.-]+$")

    def __init__(
        self,
        settings: Settings,
        *,
        adapter_factory: Optional[Callable[..., GitHubAdapter]] = None,
        secret_resolver: Optional[Callable[[dict[str, Any]], str]] = None,
    ) -> None:
        self.settings = settings
        self.receipts = ReceiptService()
        self.secret_refs = SecretRefService()
        self.adapter_factory = adapter_factory or GitHubAdapter
        self._custom_secret_resolver = secret_resolver
        self.secret_resolver = secret_resolver or self._resolve_secret
        self._active_connection: Optional[Connection] = None

    def list_connections(
        self, connection: Connection, project_id: str
    ) -> list[dict[str, Any]]:
        rows = connection.execute(
            text(
                """
                SELECT id, project_id, connection_label, auth_method,
                       credential_ref, app_id, installation_id, api_base_url,
                       status, required_permissions, granted_permissions,
                       missing_permissions, account_login, metadata,
                       last_test_status, last_tested_at, last_error,
                       disabled_at, disabled_by, revoked_at, revoked_by,
                       created_by, created_at, updated_at
                FROM github_connections
                WHERE project_id = :project_id
                ORDER BY connection_label, created_at
                """
            ),
            {"project_id": project_id},
        ).mappings().all()
        return [self._serialize_connection(row) for row in rows]

    def get_connection(
        self,
        connection: Connection,
        project_id: str,
        connection_id: str,
    ) -> dict[str, Any]:
        row = connection.execute(
            text(
                """
                SELECT id, project_id, connection_label, auth_method,
                       credential_ref, app_id, installation_id, api_base_url,
                       status, required_permissions, granted_permissions,
                       missing_permissions, account_login, metadata,
                       last_test_status, last_tested_at, last_error,
                       disabled_at, disabled_by, revoked_at, revoked_by,
                       created_by, created_at, updated_at
                FROM github_connections
                WHERE project_id = :project_id AND id = :connection_id
                """
            ),
            {"project_id": project_id, "connection_id": connection_id},
        ).mappings().first()
        if row is None:
            raise GitHubConnectionNotFoundError("GitHub connection not found.")
        return self._serialize_connection(row)

    def _retire_primary_binding(
        self, connection: Connection, *, project_id: str, repository: str, role: str,
        actor: str,
    ) -> None:
        """Stand down the current primary, when a DIFFERENT one is being connected as primary.

        Disabled rather than deleted: which repository this project used to build in is worth
        keeping, and re-enabling is a row update instead of a re-connect. Does nothing when
        the same repository is being reconnected — that is a retry, and its binding is reused.
        """
        if (role or "primary").strip().lower() != "primary":
            return
        try:
            _owner, _name, full_name = self._normalize_repository(repository)
        except ValueError:
            return                                  # the binding call will report it properly
        rows = connection.execute(
            text("SELECT id, full_name FROM github_repository_bindings "
                 " WHERE project_id = :p AND role = 'primary' AND status = 'active'"),
            {"p": project_id},
        ).mappings().all()
        for row in rows:
            if (row["full_name"] or "").lower() == full_name.lower():
                continue                            # reconnecting the same repository
            connection.execute(
                text("UPDATE github_repository_bindings "
                     "   SET status = 'disabled', updated_at = now() "
                     " WHERE id = :id"),
                {"id": row["id"]},
            )
            emit_event(
                connection, project_id, "github.primary_repository_replaced", actor,
                "github_repository_binding", row["id"],
                {"was": row["full_name"], "now": full_name},
            )

    def _connection_by_label(
        self, connection: Connection, project_id: str, label: str,
    ) -> Optional[dict[str, Any]]:
        """The connection this project already has under that label, if any."""
        row = connection.execute(
            text("SELECT * FROM github_connections "
                 " WHERE project_id = :p AND lower(connection_label) = lower(:l) LIMIT 1"),
            {"p": project_id, "l": (label or "").strip()},
        ).mappings().first()
        return self._serialize_connection(row) if row else None

    def _existing_repository_binding(
        self,
        connection: Connection,
        *,
        project_id: str,
        repository: str,
    ) -> Optional[dict[str, Any]]:
        """The binding this project already has for that repository, if any."""
        _owner, _name, full_name = self._normalize_repository(repository)
        row = connection.execute(
            text(
                """
                SELECT id FROM github_repository_bindings
                 WHERE project_id = :p AND lower(full_name) = lower(:fn)
                 LIMIT 1
                """
            ),
            {"p": project_id, "fn": full_name},
        ).first()
        if row is None:
            return None
        return self.get_repository_binding(connection, project_id, row[0])

    def repoint_connection(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
        credential_ref: str,
        auth_method: str,
        app_id: Optional[str],
        installation_id: Optional[str],
        api_base_url: str,
        actor: str,
    ) -> dict[str, Any]:
        """Point an existing connection at a new credential, keeping everything else.

        This is what "press Connect again with a better token" means. The id, the repository
        bindings and the history stay; the credential and the failed test state do not. The
        previous credential_ref is recorded in the event, because "which credential was this
        using when it worked" is a question somebody asks later.
        """
        current = self.get_connection(connection, project_id, connection_id)
        # STRAIGHT FROM THE TABLE. `_serialize_connection` does not expose credential_ref —
        # rightly, it is an internal pointer — so reading it from the serialized dict would
        # record "previous_credential_ref: null" in the event and lose the one fact the event
        # exists for.
        previous_ref = connection.execute(
            text("SELECT credential_ref FROM github_connections "
                 " WHERE project_id = :p AND id = :id"),
            {"p": project_id, "id": connection_id}).scalar()
        method = (auth_method or current["auth_method"]).strip().lower()
        if method not in self.AUTH_METHODS:
            raise ValueError(
                "auth_method must be one of: " + ", ".join(sorted(self.AUTH_METHODS)) + ".")
        self.secret_refs.parse_credential_ref(credential_ref)
        # The SAME checks as create (BOSSAPP-1286): a normalised API base, a usable GitHub
        # SecretRef of the right kind, and a credential that may belong to that host.
        api_base_url = self._normalize_api_base_url(api_base_url)
        secret_ref = self.secret_refs.require_usable(
            connection, project_id=project_id, credential_ref=credential_ref)
        self._check_connection_secret(secret_ref, method, app_id or current.get("app_id"),
                                      installation_id or current.get("installation_id"),
                                      api_base_url, project_id, connection_id,
                                      fresh=self._is_fresh_slot(project_id, credential_ref))
        connection.execute(
            text("""
                UPDATE github_connections
                   SET credential_ref = :ref,
                       auth_method = :method,
                       app_id = :app_id,
                       installation_id = :installation_id,
                       api_base_url = :api_base_url,
                       -- 'configured' is the state BEFORE a passing test; a pass sets
                       -- 'active' and a failure 'error'. 'enabled' is not in this column's
                       -- CHECK constraint at all — see the note below on the query that
                       -- filtered by it.
                       status = 'configured',
                       last_test_status = NULL,
                       last_error = NULL,
                       updated_at = now()
                 WHERE project_id = :p AND id = :id
            """),
            {"ref": credential_ref, "method": method, "app_id": app_id,
             "installation_id": installation_id, "api_base_url": api_base_url,
             "p": project_id, "id": connection_id},
        )
        emit_event(
            connection, project_id, "github.connection_repointed", actor,
            "github_connection", connection_id,
            # The REFERENCE, never a value: these are `<kind>:<key>` pointers.
            {"previous_credential_ref": previous_ref,
             "credential_ref": credential_ref, "auth_method": method},
        )
        self._bind_connection_slot(connection, project_id=project_id,
                                   credential_ref=credential_ref, connection_id=connection_id,
                                   api_base_url=api_base_url)
        return self.get_connection(connection, project_id, connection_id)

    def create_connection(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_label: str,
        auth_method: str,
        credential_ref: str,
        app_id: Optional[str],
        installation_id: Optional[str],
        api_base_url: str,
        required_permissions: list[str],
        metadata: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        label = self._required_text(connection_label, "connection_label")
        method = auth_method.strip().lower()
        if method not in self.AUTH_METHODS:
            raise ValueError(
                "auth_method must be one of: "
                + ", ".join(sorted(self.AUTH_METHODS))
                + "."
            )
        safe_api_base = self._normalize_api_base_url(api_base_url)
        secret_ref = self.secret_refs.require_usable(
            connection,
            project_id=project_id,
            credential_ref=credential_ref,
        )
        self._check_connection_secret(secret_ref, method, app_id, installation_id,
                                      safe_api_base, project_id,
                                      fresh=self._is_fresh_slot(project_id, credential_ref))
        permissions = self._normalize_permissions(required_permissions or ["pull"])
        safe_metadata = self.secret_refs._validate_metadata(metadata)
        duplicate = connection.execute(
            text(
                """
                SELECT id
                FROM github_connections
                WHERE project_id = :project_id
                  AND lower(connection_label) = lower(:connection_label)
                """
            ),
            {"project_id": project_id, "connection_label": label},
        ).first()
        if duplicate:
            raise ValueError(
                "Project already has a GitHub connection with this label."
            )
        connection_id = make_id("ghconn")
        connection.execute(
            text(
                """
                INSERT INTO github_connections (
                    id, project_id, connection_label, auth_method, credential_ref,
                    app_id, installation_id, api_base_url, status,
                    required_permissions, metadata, created_by
                )
                VALUES (
                    :id, :project_id, :connection_label, :auth_method,
                    :credential_ref, :app_id, :installation_id, :api_base_url,
                    'configured', CAST(:required_permissions AS JSONB),
                    CAST(:metadata AS JSONB), :actor
                )
                """
            ),
            {
                "id": connection_id,
                "project_id": project_id,
                "connection_label": label,
                "auth_method": method,
                "credential_ref": credential_ref,
                "app_id": app_id.strip() if app_id else None,
                "installation_id": (
                    installation_id.strip() if installation_id else None
                ),
                "api_base_url": safe_api_base,
                "required_permissions": json.dumps(permissions),
                "metadata": json.dumps(safe_metadata),
                "actor": actor,
            },
        )
        emit_event(
            connection,
            project_id,
            "github.connection_created",
            actor,
            "github_connection",
            connection_id,
            {
                "connection_label": label,
                "auth_method": method,
                "api_base_url": safe_api_base,
                "required_permissions": permissions,
                "credential_configured": True,
            },
        )
        self._bind_connection_slot(connection, project_id=project_id,
                                   credential_ref=credential_ref, connection_id=connection_id,
                                   api_base_url=safe_api_base)
        return self.get_connection(connection, project_id, connection_id)

    def transition_connection(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
        action: str,
        actor: str,
    ) -> dict[str, Any]:
        existing = self.get_connection(connection, project_id, connection_id)
        normalized_action = action.strip().lower()
        if normalized_action not in {"enable", "disable", "revoke"}:
            raise ValueError("action must be enable, disable, or revoke.")
        if existing["status"] == "revoked":
            raise GitHubConnectionStateError(
                "Revoked GitHub connections cannot be re-enabled or changed."
            )
        if normalized_action == "enable":
            self.secret_refs.require_usable(
                connection,
                project_id=project_id,
                credential_ref=self._credential_ref(
                    connection, project_id, connection_id
                ),
            )
            next_status = "configured"
        elif normalized_action == "disable":
            next_status = "disabled"
        else:
            next_status = "revoked"
        connection.execute(
            text(
                """
                UPDATE github_connections
                SET status = :status,
                    last_test_status = CASE
                        WHEN :status = 'configured' THEN NULL
                        ELSE last_test_status
                    END,
                    disabled_at = CASE
                        WHEN :status = 'disabled' THEN now()
                        WHEN :status = 'configured' THEN NULL
                        ELSE disabled_at
                    END,
                    disabled_by = CASE
                        WHEN :status = 'disabled' THEN :actor
                        WHEN :status = 'configured' THEN NULL
                        ELSE disabled_by
                    END,
                    revoked_at = CASE
                        WHEN :status = 'revoked' THEN now()
                        ELSE revoked_at
                    END,
                    revoked_by = CASE
                        WHEN :status = 'revoked' THEN :actor
                        ELSE revoked_by
                    END,
                    updated_at = now()
                WHERE project_id = :project_id AND id = :connection_id
                """
            ),
            {
                "project_id": project_id,
                "connection_id": connection_id,
                "status": next_status,
                "actor": actor,
            },
        )
        if next_status == "revoked":
            connection.execute(
                text(
                    """
                    UPDATE github_repository_bindings
                    SET status = 'disabled', updated_at = now()
                    WHERE project_id = :project_id
                      AND connection_id = :connection_id
                    """
                ),
                {"project_id": project_id, "connection_id": connection_id},
            )
        emit_event(
            connection,
            project_id,
            f"github.connection_{normalized_action}d",
            actor,
            "github_connection",
            connection_id,
            {"previous_status": existing["status"], "status": next_status},
        )
        return self.get_connection(connection, project_id, connection_id)

    def list_repository_bindings(
        self,
        connection: Connection,
        project_id: str,
        *,
        connection_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        filters = ["project_id = :project_id"]
        params: dict[str, Any] = {"project_id": project_id}
        if connection_id:
            filters.append("connection_id = :connection_id")
            params["connection_id"] = connection_id
        rows = connection.execute(
            text(
                f"""
                SELECT id, project_id, connection_id, repository_id, host, owner, name,
                       full_name, role, default_branch, visibility, archived,
                       status, permissions, capabilities, metadata, last_synced_at,
                       created_by, created_at, updated_at
                FROM github_repository_bindings
                WHERE {" AND ".join(filters)}
                ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END,
                         full_name, created_at
                """
            ),
            params,
        ).mappings().all()
        return self._with_allow_list(
            connection, project_id, [self._serialize_binding(row) for row in rows])

    def get_repository_binding(
        self,
        connection: Connection,
        project_id: str,
        binding_id: str,
    ) -> dict[str, Any]:
        row = connection.execute(
            text(
                """
                SELECT id, project_id, connection_id, repository_id, host, owner, name,
                       full_name, role, default_branch, visibility, archived,
                       status, permissions, capabilities, metadata, last_synced_at,
                       created_by, created_at, updated_at
                FROM github_repository_bindings
                WHERE project_id = :project_id AND id = :binding_id
                """
            ),
            {"project_id": project_id, "binding_id": binding_id},
        ).mappings().first()
        if row is None:
            raise GitHubRepositoryBindingNotFoundError(
                "GitHub repository binding not found."
            )
        return self._with_allow_list(
            connection, project_id, [self._serialize_binding(row)])[0]

    def _with_allow_list(self, connection: Connection, project_id: str,
                         items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The allow-list is what egress clones. Say so when a healthy registration disagrees."""
        from ..multirepo import registry
        from ..multirepo.common import org_of_project

        try:
            org_id = org_of_project(connection, project_id)
        except Exception:  # noqa: BLE001
            org_id = None
        conn_by_id: dict[Any, Any] = {}
        try:
            found = connection.execute(
                text("SELECT id, status, last_test_status FROM github_connections "
                     "WHERE project_id = :p"),
                {"p": project_id}).mappings().all()
            conn_by_id = {row["id"]: row for row in found}
        except Exception:  # noqa: BLE001 — the binding list still loads
            conn_by_id = {}
        out = []
        for item in items:
            conn = conn_by_id.get(item.get("connection_id")) or {}
            out.append({**item, **registry.clone_note(
                connection, org_id, full_name=item.get("full_name") or "",
                binding_status=item.get("status"),
                connection_status=conn.get("status"),
                last_test_status=conn.get("last_test_status"))})
        return out

    def create_repository_binding(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
        repository: str,
        role: str,
        default_branch: Optional[str],
        metadata: dict[str, Any],
        actor: str,
    ) -> dict[str, Any]:
        github_connection = self.get_connection(
            connection, project_id, connection_id
        )
        if github_connection["status"] in {"disabled", "revoked"}:
            raise GitHubConnectionStateError(
                f"GitHub connection is {github_connection['status']}."
            )
        owner, name, full_name = self._normalize_repository(repository)
        # A `local_<project>` owner is BOSS's own repository of that project, read from its
        # directory: it is bound by local_projects for its own project, never as a GitHub
        # repository (a project naming another's would read that project's code; BOSSAPP-1576).
        from .local_repo import is_local_owner

        if is_local_owner(owner):
            raise ValueError("A local repository cannot be bound as a GitHub repository.")
        normalized_role = role.strip().lower()
        if normalized_role not in self.REPOSITORY_ROLES:
            raise ValueError(
                "role must be one of: "
                + ", ".join(sorted(self.REPOSITORY_ROLES))
                + "."
            )
        if normalized_role == "primary":
            primary = connection.execute(
                text(
                    """
                    SELECT id
                    FROM github_repository_bindings
                    WHERE project_id = :project_id
                      AND role = 'primary'
                      AND status = 'active'
                    """
                ),
                {"project_id": project_id},
            ).first()
            if primary:
                raise ValueError("Project already has an active primary repository.")
        duplicate = connection.execute(
            text(
                """
                SELECT id
                FROM github_repository_bindings
                WHERE project_id = :project_id
                  AND lower(full_name) = lower(:full_name)
                """
            ),
            {"project_id": project_id, "full_name": full_name},
        ).first()
        if duplicate:
            raise ValueError("Repository is already bound to this project.")
        safe_metadata = self.secret_refs._validate_metadata(metadata)
        binding_id = make_id("ghrepo")
        connection.execute(
            text(
                """
                INSERT INTO github_repository_bindings (
                    id, project_id, connection_id, owner, name, full_name, role,
                    default_branch, metadata, created_by
                )
                VALUES (
                    :id, :project_id, :connection_id, :owner, :name, :full_name,
                    :role, :default_branch, CAST(:metadata AS JSONB), :actor
                )
                """
            ),
            {
                "id": binding_id,
                "project_id": project_id,
                "connection_id": connection_id,
                "owner": owner,
                "name": name,
                "full_name": full_name,
                "role": normalized_role,
                "default_branch": (
                    self._required_text(default_branch, "default_branch")
                    if default_branch
                    else None
                ),
                "metadata": json.dumps(safe_metadata),
                "actor": actor,
            },
        )
        emit_event(
            connection,
            project_id,
            "github.repository_bound",
            actor,
            "github_repository_binding",
            binding_id,
            {
                "connection_id": connection_id,
                "repository": full_name,
                "role": normalized_role,
            },
        )
        # The operator picking this repository IS the org allow action (BOSSAPP-1030): a registry
        # in use hears about it, or egress refuses every mint for it (repo_not_allowed).
        from ..multirepo import registry as repo_registry

        repo_registry.register_binding(
            connection, project_id, full_name, actor=actor, connection_id=connection_id
        )
        return self.get_repository_binding(connection, project_id, binding_id)

    def update_repository_binding(
        self,
        connection: Connection,
        *,
        project_id: str,
        binding_id: str,
        role: Optional[str],
        status: Optional[str],
        default_branch: Optional[str],
        metadata: Optional[dict[str, Any]],
        actor: str,
    ) -> dict[str, Any]:
        existing = self.get_repository_binding(connection, project_id, binding_id)
        github_connection = self.get_connection(
            connection, project_id, existing["connection_id"]
        )
        next_role = (role or existing["role"]).strip().lower()
        next_status = (status or existing["status"]).strip().lower()
        if next_role not in self.REPOSITORY_ROLES:
            raise ValueError(
                "role must be one of: "
                + ", ".join(sorted(self.REPOSITORY_ROLES))
                + "."
            )
        if next_status not in self.REPOSITORY_STATUSES:
            raise ValueError("status must be active or disabled.")
        if next_status == "active" and github_connection["status"] == "revoked":
            raise GitHubConnectionStateError(
                "A binding on a revoked GitHub connection cannot be activated."
            )
        if next_role == "primary" and next_status == "active":
            primary = connection.execute(
                text(
                    """
                    SELECT id
                    FROM github_repository_bindings
                    WHERE project_id = :project_id
                      AND role = 'primary'
                      AND status = 'active'
                      AND id <> :binding_id
                    """
                ),
                {"project_id": project_id, "binding_id": binding_id},
            ).first()
            if primary:
                raise ValueError("Project already has an active primary repository.")
        next_metadata = (
            self.secret_refs._validate_metadata(metadata)
            if metadata is not None
            else existing["metadata"]
        )
        next_default_branch = (
            self._required_text(default_branch, "default_branch")
            if default_branch is not None
            else existing["default_branch"]
        )
        if default_branch is not None and next_default_branch != existing["default_branch"]:
            # A branch a person chose is kept even when the host's default moves
            # (build_base_branch, BOSSAPP-1439); one read from the host is followed.
            next_metadata = {**(next_metadata or {}), "default_branch_from": "person"}
        connection.execute(
            text(
                """
                UPDATE github_repository_bindings
                SET role = :role,
                    status = :status,
                    default_branch = :default_branch,
                    metadata = CAST(:metadata AS JSONB),
                    updated_at = now()
                WHERE project_id = :project_id AND id = :binding_id
                """
            ),
            {
                "project_id": project_id,
                "binding_id": binding_id,
                "role": next_role,
                "status": next_status,
                "default_branch": next_default_branch,
                "metadata": json.dumps(next_metadata),
            },
        )
        emit_event(
            connection,
            project_id,
            "github.repository_binding_updated",
            actor,
            "github_repository_binding",
            binding_id,
            {
                "role": next_role,
                "status": next_status,
                "default_branch": next_default_branch,
            },
        )
        if next_status == "active" and existing["status"] != "active":
            # Reactivating is the same explicit pick as binding (BOSSAPP-1030); an operator's
            # earlier registry untick still wins inside register_binding.
            from ..multirepo import registry as repo_registry

            repo_registry.register_binding(
                connection,
                project_id,
                existing["full_name"],
                actor=actor,
                connection_id=existing["connection_id"],
            )
        return self.get_repository_binding(connection, project_id, binding_id)

    def test_connection(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
        binding_id: str,
        dedupe_key: str,
        actor: str,
    ) -> dict[str, Any]:
        github_connection = self.get_connection(
            connection, project_id, connection_id
        )
        if github_connection["status"] in {"disabled", "revoked"}:
            raise GitHubConnectionStateError(
                f"GitHub connection is {github_connection['status']}."
            )
        binding = self.get_repository_binding(connection, project_id, binding_id)
        if binding["connection_id"] != connection_id:
            raise ValueError(
                "Repository binding does not belong to the GitHub connection."
            )
        if binding["status"] != "active":
            raise GitHubConnectionStateError("GitHub repository binding is disabled.")
        safe_dedupe_key = self._required_text(dedupe_key, "dedupe_key")
        scope = self._scope(connection, project_id)
        receipt, created = self.receipts.create_or_reuse(
            connection,
            scope["org_id"],
            scope["workspace_id"],
            project_id,
            safe_dedupe_key,
            "github.repository.read",
            {
                "connection_id": connection_id,
                "repository_binding_id": binding_id,
                "repository": binding["full_name"],
            },
            {"operation": "test_connection"},
            data_boundary="internal",
        )
        if not created:
            receipt_scope = receipt.get("effect_scope") or {}
            if (
                receipt.get("project_id") != project_id
                or receipt.get("effect_kind") != "github.repository.read"
                or receipt_scope.get("connection_id") != connection_id
                or receipt_scope.get("repository_binding_id") != binding_id
                or receipt_scope.get("repository") != binding["full_name"]
            ):
                raise ValueError(
                    "dedupe_key is already bound to a different GitHub connection test."
                )
        if not created and receipt["status"] == "succeeded":
            return {
                "status": (receipt.get("result") or {}).get("status", "passed"),
                "duplicate": True,
                "receipt_id": receipt["id"],
                "connection": github_connection,
                "repository_binding": binding,
                "detail": receipt.get("result") or {},
            }

        try:
            adapter = self._make_adapter(
                connection,
                project_id=project_id,
                github_connection=github_connection,
                binding=binding,
            )
            try:
                repository = adapter.repo_metadata()
            except Exception as probe_error:
                # A 404 ON A PRIVATE REPOSITORY IS A SCOPE PROBLEM WEARING A NOT-FOUND SIGN.
                # GitHub refuses to say a private repository exists to a token that cannot see
                # it, so "404" is what a correctly-scoped-to-the-wrong-repositories token
                # returns — and the operator, looking at the repository in their browser,
                # reasonably concludes BOSS is broken. Measured: a valid fine-grained token
                # belonging to the right account, scoped to two OTHER repositories.
                raise RuntimeError(self._explain_repository_failure(
                    connection, project_id=project_id,
                    github_connection=github_connection, binding=binding,
                    error=probe_error)) from probe_error
            returned_full_name = str(repository.get("full_name") or "").strip()
            if returned_full_name.casefold() != binding["full_name"].casefold():
                raise RuntimeError("GitHub returned a different repository identity.")
            permission_map = {
                str(key): bool(value)
                for key, value in (repository.get("permissions") or {}).items()
                if str(key) in self.REPOSITORY_PERMISSIONS
            }
            granted = sorted(key for key, value in permission_map.items() if value)
            missing = sorted(
                permission
                for permission in github_connection["required_permissions"]
                if permission not in granted
            )
            capabilities = self._capabilities(granted)
            status = "passed" if not missing else "failed"
            # WHAT EACH FLOW CAN DO (BOSSAPP-1160). The repository-level answer above says what
            # the token may do IN this repository; creating a repository needs a permission no
            # repository can grant (a classic token's `repo` scope, an App's `administration`).
            # Recorded beside it so Setup says "can create repos: no (missing:
            # administration)" instead of green — and never fails the test: builds do not create.
            flows = self._flow_permissions(connection, project_id, github_connection)
            granted = sorted(set(granted) | set(flows["granted"]))
            missing = sorted(set(missing) | set(flows["missing"]))
            safe_result = {
                "status": status,
                "repository": returned_full_name,
                "repository_id": repository.get("id"),
                "default_branch": repository.get("default_branch"),
                "visibility": repository.get("visibility"),
                "archived": bool(repository.get("archived", False)),
                "account_login": (
                    (repository.get("owner") or {}).get("login")
                    if isinstance(repository.get("owner"), dict)
                    else None
                ),
                "granted_permissions": granted,
                "missing_permissions": missing,
                "capabilities": capabilities,
                "can_create_repos": flows["can_create"],
                "flow_words": flows["words"],
            }
            self.receipts.mark_succeeded(
                connection,
                receipt["id"],
                str(repository.get("html_url") or binding["full_name"]),
                safe_result,
            )
            self._record_test_result(
                connection,
                project_id=project_id,
                connection_id=connection_id,
                binding_id=binding_id,
                status=status,
                result=safe_result,
                actor=actor,
            )
            return {
                "status": status,
                "duplicate": False,
                "receipt_id": receipt["id"],
                "connection": self.get_connection(
                    connection, project_id, connection_id
                ),
                "repository_binding": self.get_repository_binding(
                    connection, project_id, binding_id
                ),
                "detail": safe_result,
            }
        except Exception as error:
            # SAY WHY. This recorded a constant — "GitHub connection test failed." — and threw
            # the reason away, so a failed test was unactionable for the operator AND for
            # BOSS's own agent, which could only report the same four words back. The caution
            # was right and the remedy was too blunt: a GitHub error body can echo the token,
            # so the message is REDACTED rather than discarded.
            safe_error = {
                "type": error.__class__.__name__,
                # ROOM FOR THE EXPLANATION. The default cap is 300, which is right for an
                # unknown provider error and cut this one off mid-sentence — the message here
                # is one BOSS composed itself, naming the account and the repositories the
                # token can reach. Still bounded; just bounded above what it has to say.
                "message": ("GitHub connection test failed: "
                            f"{_redact_credentials(error, limit=1200)}"),
            }
            self.receipts.mark_failed(connection, receipt["id"], safe_error)
            self._record_test_failure(
                connection,
                project_id=project_id,
                connection_id=connection_id,
                actor=actor,
                error=safe_error,
            )
            return {
                "status": "failed",
                "duplicate": False,
                "receipt_id": receipt["id"],
                "connection": self.get_connection(
                    connection, project_id, connection_id
                ),
                "repository_binding": binding,
                "detail": {"status": "failed", "message": safe_error["message"]},
            }

    def _flow_permissions(self, connection: Connection, project_id: str,
                          github_connection: dict[str, Any]) -> dict[str, Any]:
        """The connection's FLOW permissions (repo_creation.FLOW_PERMISSIONS) from GitHub's own
        answer about ITS token (the adapter may have pushed with the App's instead):
        {granted, missing, can_create, words}. Only a personal access token says its scopes; the
        App's are verified by github_setup.verify. Never raises."""
        empty = {"granted": [], "missing": [], "can_create": None, "words": ""}
        if github_connection.get("auth_method") != "personal_access_token":
            return empty
        try:
            from .repo_creation import pat_abilities

            token = self.token_for_connection(connection, project_id=project_id,
                                              connection_id=str(github_connection["id"]))
            if not token:
                return empty
            got = pat_abilities(token, api_base=github_urls.api_base(github_connection.get("api_base_url")))
            return {"granted": list(got.get("granted") or []), "missing": list(got.get("missing") or []),
                    "can_create": got.get("can_create"), "words": str(got.get("words") or "")}
        except Exception:  # noqa: BLE001 — the repository test stands on its own
            logger.debug("github: the token's flow permissions were not read", exc_info=True)
            return empty

    def ensure_env_credential_ref(
        self,
        connection: Connection,
        *,
        project_id: str,
        env_key: str,
        auth_method: str,
        actor: str,
    ) -> str:
        """Ensure an env SecretRef exists and return credential_ref (env:KEY).

        Easy project link never accepts raw tokens — only environment names.
        """
        key = self._required_text(env_key, "env_credential_key").upper()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError(
                "env_credential_key must be an environment variable name "
                "(letters, digits, underscore)."
            )
        method = auth_method.strip().lower()
        secret_kind = (
            "private_key" if method == "github_app" else "api_token"
        )
        credential_ref = f"env:{key}"
        existing = self.secret_refs.list_secret_refs(
            connection, project_id, provider="github", status="active", limit=200
        )
        for item in existing:
            if item.get("ref_kind") == "env" and item.get("ref_key") == key:
                if item.get("secret_kind") not in {
                    secret_kind,
                    "api_token",
                    "private_key",
                    "client_secret",
                    "access_key",
                    "session",
                }:
                    raise ValueError(
                        f"SecretRef {credential_ref} exists with incompatible secret_kind."
                    )
                return credential_ref
        # Also accept any provider=None github-ish active env ref
        any_refs = self.secret_refs.list_secret_refs(
            connection, project_id, status="active", limit=200
        )
        for item in any_refs:
            if item.get("ref_kind") == "env" and item.get("ref_key") == key:
                if item.get("provider") not in {None, "github"}:
                    raise ValueError(
                        f"SecretRef {credential_ref} already belongs to provider "
                        f"{item.get('provider')}."
                    )
                return credential_ref
        self.secret_refs.create_secret_ref(
            connection,
            project_id=project_id,
            ref_kind="env",
            ref_key=key,
            provider="github",
            status="active",
            metadata={"purpose": "github_project_link"},
            actor=actor,
            secret_kind=secret_kind,
        )
        return credential_ref

    def token_for_repository(
        self,
        connection: Connection,
        *,
        project_id: str,
        owner: str,
        repo: str,
    ) -> Optional[str]:
        """The token this PROJECT registered for owner/repo, or None.

        WHY THIS EXISTS. The setup wizard writes a connection and a repository binding, and
        `create_code_task` already resolves the repo NAME through that registry — but every path
        that actually pushes took `settings.github_token`, an environment variable. So a
        wizard-connected install reported "Connected — owner/name is the build target" and its
        first build died at push with "BOSS_GITHUB_TOKEN is not set". The registry recorded
        intent the runtime ignored.

        Exact binding first, then the project's primary: a project with one repo should not have
        to spell it out, and a project with several must not hand over the wrong account's token.
        Returns None rather than raising — the caller has an environment fallback, and a missing
        registry is not an error.
        """
        wanted = f"{owner}/{repo}".strip().lower()
        # Exactly one exact-match filter and one order-by, applied unconditionally. There is no
        # strict/non-strict kill switch: an unbound repository must never borrow the primary's
        # token, so the exact match on full_name is always required and is not gated by any
        # setting or ternary. Two connections on one project therefore each resolve only their
        # own bound repository's token, never each other's.
        exact_filter = "AND LOWER(b.full_name) = :want"
        order_by = "(b.role = 'primary') DESC, b.updated_at DESC"
        try:
            rows = connection.execute(
                text(
                    f"""
                    SELECT b.full_name, b.role, c.id AS connection_id
                    FROM github_repository_bindings b
                    JOIN github_connections c ON c.id = b.connection_id
                    WHERE b.project_id = :p AND b.status = 'active'
                      -- 'configured' and 'active' ARE the healthy states. This said
                      -- `c.status = 'enabled'`, a value the column's CHECK constraint does
                      -- not permit — so the condition could never be true and this lookup
                      -- always found nothing, silently, and fell through to whatever the
                      -- caller does without a repository.
                      AND c.status IN ('configured', 'active')
                      {exact_filter}
                    ORDER BY {order_by}
                    LIMIT 1
                    """
                ),
                {"p": project_id, "want": wanted},
            ).mappings().first()
        except Exception as error:  # noqa: BLE001 — an older schema must not break the build
            logger.debug("github: registry lookup failed for %s: %s", wanted, error)
            return None
        if not rows:
            return None
        try:
            ref = self._credential_ref(connection, project_id, str(rows["connection_id"]))
            if str(ref) == "identity_github:app":
                # THE SETUP APP: a token for THIS repository only. Resolving the reference itself
                # mints one for every repository the installation reaches, so a build of one
                # repository (one lane of a multi-repo change) wrote with a credential that could
                # also write to its siblings. A one-repo mint, as the Setup App's own control-plane
                # path does; None (not the wide token) when the App cannot mint for it.
                from boss_engine.identity import github_setup

                with connection.begin_nested():
                    return github_urls.tag(
                        github_setup.control_plane_token(connection, owner, repo), "")
            # Tagged with ITS connection's host (BOSSAPP-1286): a GHES token never leaves GHES.
            return self._tag_by_origin(
                self._resolve_connection_secret(connection, project_id, ref), ref,
                self._connection_api_base(connection, project_id, str(rows["connection_id"])),
                connection=connection, project_id=project_id,
                connection_id=str(rows["connection_id"]))
        except (GitHubConnectionStateError, GitHubConnectionNotFoundError) as error:
            # A bound connection whose secret cannot be read here is not a reason to fail the
            # build: the environment may still have a usable token.
            logger.debug("github: could not resolve the registered credential: %s", error)
            return None

    def token_for_connection(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
    ) -> Optional[str]:
        """The token ONE connection holds, by its id — no repository needed (BOSSAPP-1160: a
        personal access token creates repositories under its own account, before any binding
        exists). The Setup App's reference (`identity_github:app`) is not a token of its own; it
        answers None here (repo_creation mints the App's token through github_setup)."""
        try:
            ref = self._credential_ref(connection, project_id, connection_id)
            if str(ref) == "identity_github:app":
                return None
            return self._tag_by_origin(
                self._resolve_connection_secret(connection, project_id, ref), ref,
                self._connection_api_base(connection, project_id, connection_id),
                connection=connection, project_id=project_id,
                connection_id=connection_id) or None
        except (GitHubConnectionStateError, GitHubConnectionNotFoundError) as error:
            logger.debug("github: could not resolve the connection's credential: %s", error)
            return None

    def _tag_by_origin(self, value: Any, ref: Any, conn_base: Any, *,
                       connection: Optional[Connection] = None,
                       project_id: Optional[str] = None,
                       connection_id: Optional[str] = None) -> Any:
        """A resolved credential tagged with its host by THE RULE (credential_host_for): the
        connection's non-install base only for a slot bound to that very connection; the
        install's for everything else. A GitHub-bound env name is judged by
        env_refs.assert_may_send first (rc6 N-1)."""
        if not value:
            return value
        record = ref if isinstance(ref, dict) and "storage_backend" in ref else None
        if record is None and connection is not None and project_id and isinstance(ref, str):
            try:
                with connection.begin_nested():
                    record = self.secret_refs.get_by_credential_ref(
                        connection, project_id=project_id, credential_ref=ref)
            except Exception:  # noqa: BLE001 — unknown origin: the install's host (below)
                record = None
        kind, name = _ref_origin(record if record is not None else ref)
        if kind == "env":
            from .env_refs import assert_may_send, binding_for

            binding = binding_for(name)
            if binding is not None and binding.provider == "github":
                assert_may_send(name, github_urls.api_base(conn_base))
        host = credential_host_for(record, conn_base, project_id or (record or {}).get("project_id"),
                                   connection_id)
        return github_urls.tag(value, host)

    @staticmethod
    def _check_connection_secret(secret_ref: dict[str, Any], method: str, app_id: Any,
                                 installation_id: Any, api_base: str, project_id: str,
                                 connection_id: Optional[str] = None, *,
                                 fresh: bool = False) -> None:
        """THE checks a connection's credential passes, at create AND repoint: a GitHub
        SecretRef of the right kind, and — on a host other than the install's — a slot this
        connection's own flow just wrote (store_token_credential's pending slot) or one already
        bound to this connection (BOSSAPP-1286). Never a named reference of any kind."""
        if secret_ref.get("provider") not in {None, "github"}:
            raise ValueError("GitHub connections require a GitHub SecretRef.")
        _refuse_env_ref_on_another_host(secret_ref, api_base)
        if github_urls.api_base(api_base) != github_urls.api_base() and \
                not _is_connection_slot_for(secret_ref, project_id, connection_id,
                                            api_base=api_base, fresh=fresh):
            raise ValueError(
                f"A credential for {github_urls.web_host(api_base)} must be saved through this "
                "connection: paste that host's token here (Setup › GitHub access) instead of "
                "naming an existing secret.")
        # BOSSAPP-1490: a slot already bound to a specific host cannot be repointed to a different
        # host (even back to github.com or to another GHES host) without saving a new token.
        meta = secret_ref.get("metadata") if isinstance(secret_ref.get("metadata"), dict) else {}
        slot = meta.get(CONNECTION_SLOT_KEY) if isinstance(meta, dict) else None
        if isinstance(slot, dict) and slot.get("api_base") and not fresh:
            if github_urls.api_base(slot["api_base"]) != github_urls.api_base(api_base):
                raise ValueError(
                    f"This credential slot is bound to {github_urls.web_host(slot['api_base'])} "
                    f"and cannot be repointed to {github_urls.web_host(api_base)}; paste a new "
                    "token for the target host."
                )
        if method == "github_app":
            if not (app_id and str(app_id).strip()):
                raise ValueError("github_app connections require app_id.")
            if not (installation_id and str(installation_id).strip()):
                raise ValueError("github_app connections require installation_id.")
            if secret_ref.get("secret_kind") not in {"private_key", "client_secret"}:
                raise ValueError(
                    "github_app connections require a private_key SecretRef."
                )
        elif secret_ref.get("secret_kind") not in {"api_token", "access_key", "session"}:
            raise ValueError(
                "personal_access_token connections require an api_token SecretRef."
            )

    @staticmethod
    def _connection_api_base(connection: Connection, project_id: str, connection_id: str) -> str:
        """The REST base of ONE connection (its credential's host)."""
        try:
            with connection.begin_nested():
                value = connection.execute(text(
                    "SELECT api_base_url FROM github_connections WHERE id = :i"),
                    {"i": connection_id}).scalar()
        except Exception:  # noqa: BLE001 — an older schema: the install's host
            value = None
        return github_urls.api_base(value)

    def _resolve_connection_secret(self, connection: Connection, project_id: str, ref: str) -> str:
        """A connection's SecretRef pointer → its value (never logged). The one lookup both the
        repository path and the connection path use."""
        record = None
        if hasattr(self.secret_refs, "get_by_credential_ref"):
            try:
                record = self.secret_refs.get_by_credential_ref(
                    connection, project_id=project_id, credential_ref=ref,
                )
            except SecretRefNotFoundError:
                record = None
        if record is None:
            kind, _, key = str(ref).partition(":")
            record = {"ref_kind": kind, "ref_key": key}
            for item in self.secret_refs.list_secret_refs(
                    connection, project_id, status="active", limit=200):
                if item.get("ref_kind") == kind and item.get("ref_key") == key:
                    record = item
                    break
        return self._resolve_secret(record, connection)

    def store_token_credential(
        self,
        connection: Connection,
        *,
        project_id: str,
        token: str,
        auth_method: str,
        label: str,
        actor: str,
        connection_id: Optional[str] = None,
    ) -> str:
        """Write a pasted token into THIS CONNECTION'S OWN SLOT; return its credential_ref.

        The slot's key is ``ghconn-<random ref id>`` (connection_slot_key): a form secrets_service
        .ref_key_for never emits (it only makes ``BOSS_[A-Z0-9_]``) and no named reference may
        take (SecretRefService refuses it), so no other project, scope or label can ever write
        to it (BOSSAPP-1286). A re-save for ``connection_id`` whose current credential is its own
        bound slot overwrites that slot in place and stays bound; otherwise a fresh slot is made.
        The value leaves BOSS in the backend's ``put`` and is never written to a column, logged,
        or returned. ``label`` only names the event.
        """
        method = (auth_method or "").strip().lower()
        secret_kind = "private_key" if method == "github_app" else "api_token"
        current = self._own_bound_slot(connection, project_id, connection_id) \
            if connection_id else None
        ref = self._write_connection_slot(connection, project_id=project_id,
                                          value=token.strip(), secret_kind=secret_kind,
                                          actor=actor, label=label, existing=current)
        self.__dict__.setdefault("_fresh_slots", set()).add((str(project_id), ref))
        return ref

    def _own_bound_slot(self, connection: Connection, project_id: str,
                        connection_id: str) -> Optional[dict[str, Any]]:
        """The connection's current secret_refs row when it is that connection's own bound slot."""
        row = connection.execute(text(
            "SELECT g.api_base_url, r.id, r.ref_kind, r.ref_key, r.storage_backend, r.project_id, "
            "r.scope_type, r.metadata FROM github_connections g JOIN secret_refs r "
            "ON r.project_id = g.project_id "
            "AND g.credential_ref = r.ref_kind || ':' || r.ref_key "
            "WHERE g.project_id = :p AND g.id = :c"), {"p": project_id, "c": connection_id}
        ).mappings().first()
        if row is None:
            return None
        record = dict(row)
        conn_base = record.get("api_base_url") or github_urls.PUBLIC_API
        return record if credential_host_for(record, conn_base, project_id,
                                             connection_id) else None

    def _write_connection_slot(self, connection: Connection, *, project_id: str, value: str,
                               secret_kind: str, actor: str, label: str,
                               existing: Optional[dict[str, Any]] = None) -> str:
        """THE write-through for a connection slot: the material goes to the slot's own unique
        key, and the reference row records it — never through a name-derived key."""
        from .secret_access_log import record_version
        from .secret_backends import put_owned
        from .secrets_service import _KIND_MAP, _metadata

        meta = _metadata(value, secret_kind)
        owner = f"project:{project_id}"
        if existing is not None:
            ref_id, backend, key = existing["id"], existing["storage_backend"], existing["ref_key"]
            put_owned(backend_for(backend, self.settings), key, value, owner_scope=owner)
            connection.execute(text(
                "UPDATE secret_refs SET metadata = metadata || CAST(:m AS JSONB) || "
                "jsonb_build_object(CAST(:k AS TEXT), jsonb_build_object('pending', true, "
                "'project_id', CAST(:p AS TEXT), 'connection_id', "
                "metadata -> CAST(:k AS TEXT) ->> 'connection_id', "
                "'api_base', metadata -> CAST(:k AS TEXT) ->> 'api_base')), "
                "status = 'active', updated_at = now() WHERE id = :id"),
                {"m": json.dumps(meta), "k": CONNECTION_SLOT_KEY, "p": project_id, "id": ref_id})
        else:
            import uuid

            ref_id = f"sref_{uuid.uuid4().hex}"
            backend, key = self._preferred_backend(), connection_slot_key(ref_id)
            put_owned(backend_for(backend, self.settings), key, value, owner_scope=owner)
            meta[CONNECTION_SLOT_KEY] = {"pending": True, "project_id": project_id}
            connection.execute(text(
                "INSERT INTO secret_refs (id, project_id, scope_type, scope_id, ref_kind, "
                "ref_key, provider, secret_kind, storage_backend, status, metadata, created_by, "
                "created_at, updated_at) VALUES (:id, :p, 'project', :p, :b, :key, 'github', "
                ":sk, :b, 'active', CAST(:m AS JSONB), :by, now(), now())"),
                {"id": ref_id, "p": project_id, "b": backend, "key": key,
                 "sk": _KIND_MAP.get(secret_kind, "api_token"), "m": json.dumps(meta),
                 "by": actor})
        version = record_version(connection, secret_ref_id=ref_id,
                                 fingerprint=meta["fingerprint"], last4=meta["last4"], actor=actor)
        emit_event(connection, project_id, "secret.written", actor, "secret_ref", ref_id,
                   {"name": f"github connection {label or ''}".strip(), "backend": backend,
                    "kind": secret_kind, "fingerprint": meta["fingerprint"],
                    **({"version": version} if version else {})})
        return f"{backend}:{key}"

    def _is_fresh_slot(self, project_id: str, credential_ref: str) -> bool:
        """This service instance's own store_token_credential wrote it, in this flow."""
        return (str(project_id), str(credential_ref)) in self.__dict__.get("_fresh_slots", set())

    def _bind_connection_slot(self, connection: Connection, *, project_id: str,
                              credential_ref: str, connection_id: str,
                              api_base_url: Optional[str] = None) -> None:
        """Bind the slot THIS flow just wrote (pending) to the connection and its host (api_base),
        at write time (BOSSAPP-1490). Only a fresh slot is bound."""
        if not self._is_fresh_slot(project_id, credential_ref):
            return
        kind, _, key = str(credential_ref or "").partition(":")
        others = connection.execute(text(
            "SELECT count(*) FROM secret_refs WHERE storage_backend = :rk AND ref_key = :key"),
            {"rk": kind, "key": key}).scalar_one()
        if int(others or 0) != 1:
            # Another reference (any project, any scope) names this slot's material: it is not
            # this connection's alone, so it is never bound.
            raise ValueError("This connection's credential slot is named by another reference; "
                             "paste the token again.")
        if not api_base_url:
            api_base_url = connection.execute(text(
                "SELECT api_base_url FROM github_connections WHERE project_id = :p AND id = :c"),
                {"p": project_id, "c": connection_id}).scalar()
        bound_base = github_urls.api_base(api_base_url) if api_base_url else ""
        slot_obj = {"connection_id": connection_id, "project_id": project_id}
        if bound_base:
            slot_obj["api_base"] = bound_base
        connection.execute(text(
            "UPDATE secret_refs SET metadata = metadata || jsonb_build_object(CAST(:k AS TEXT), "
            "CAST(:slot AS JSONB)) "
            "WHERE project_id = :p AND ref_kind = :rk AND ref_key = :key "
            "AND metadata -> CAST(:k AS TEXT) ->> 'pending' = 'true'"),
            {"k": CONNECTION_SLOT_KEY, "slot": json.dumps(slot_obj), "p": project_id, "rk": kind,
             "key": key})
        self.__dict__.get("_fresh_slots", set()).discard((str(project_id), str(credential_ref)))

    def _preferred_backend(self) -> str:
        """Where a pasted secret goes: the best store that works on this installation."""
        from .secret_backends import default_secret_backend

        return default_secret_backend(self.settings)

    def easy_connect(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_label: str,
        auth_method: str,
        env_credential_key: str,
        app_id: Optional[str],
        installation_id: Optional[str],
        api_base_url: str,
        required_permissions: list[str],
        repository: Optional[str],
        role: str,
        test_after_link: bool,
        metadata: dict[str, Any],
        actor: str,
        #: A token pasted into the setup wizard. Stored through the secret backend; only the
        #: reference is kept. Absent, the env-var path is used exactly as before.
        token: Optional[str] = None,
    ) -> dict[str, Any]:
        """One-shot project GitHub connect: SecretRef → connection → optional repo bind/test.

        Two ways in, deliberately. An operator who owns the server names an environment
        variable. An operator setting up self-hosted BOSS for the first time pastes a token into
        the wizard — because "set an env var on the API container and restart it" is not a first
        step anybody should have to take to try a product, and it is the step that ends most
        open-source evaluations.
        """
        if token and token.strip():
            prior = self._connection_by_label(connection, project_id, connection_label)
            credential_ref = self.store_token_credential(
                connection,
                project_id=project_id,
                token=token,
                auth_method=auth_method,
                label=connection_label,
                actor=actor,
                connection_id=(prior or {}).get("id"),
            )
        else:
            credential_ref = self.ensure_env_credential_ref(
                connection,
                project_id=project_id,
                env_key=env_credential_key,
                auth_method=auth_method,
                actor=actor,
            )
        # A SECOND ATTEMPT IS A RETRY, NOT A SECOND CONNECTION.
        #
        # Measured: the first attempt stored the connection and then failed its access test —
        # correctly, the token could not see the repository. Fixing the token and pressing
        # Connect again was refused with "Project already has a GitHub connection with this
        # label", because the label is fixed at "GitHub" and this path only ever created. So
        # the one screen whose job is to get this right could not be used twice, and the
        # operator was told to go and find another page.
        #
        # Re-pointing the existing connection at the new credential is what they meant, and it
        # keeps its id, its bindings and its history.
        existing = self._connection_by_label(connection, project_id, connection_label)
        if existing is not None:
            created_connection = self.repoint_connection(
                connection,
                project_id=project_id,
                connection_id=existing["id"],
                credential_ref=credential_ref,
                auth_method=auth_method,
                app_id=app_id,
                installation_id=installation_id,
                api_base_url=github_urls.api_base(api_base_url),
                actor=actor,
            )
        else:
            created_connection = self.create_connection(
                connection,
                project_id=project_id,
                connection_label=connection_label,
                auth_method=auth_method,
                credential_ref=credential_ref,
                app_id=app_id,
                installation_id=installation_id,
                api_base_url=github_urls.api_base(api_base_url),
                required_permissions=required_permissions
                or ["pull", "push", "triage"],
                metadata={
                    **(metadata or {}),
                    "setup": "easy_connect",
                    "env_credential_key": env_credential_key.strip().upper()
                    if env_credential_key
                    else None,
                },
                actor=actor,
            )
        binding = None
        test_result = None
        if repository and repository.strip():
            # CONNECTING A REPOSITORY HERE REPLACES THE ONE THIS PROJECT BUILDS IN.
            #
            # That is what the wizard says — "Connecting something below replaces what is here
            # for this project" — and what it did was raise "Project already has an active
            # primary repository", a dead end with no control anywhere to resolve it. Same
            # shape as the connection-label collision: the screen's promise and the service's
            # rule disagreed, and the operator was the one who found out.
            #
            # The guard stays for the general binding API, where a multi-repo customer binding
            # a second primary by mistake should be stopped. Here the intent is explicit.
            self._retire_primary_binding(
                connection, project_id=project_id, repository=repository,
                role=role or "primary", actor=actor)
            # A RETRY ALREADY HAS THIS BINDING. The first Connect created it, then the
            # access test failed — that is a committed 201, not a rollback. Creating it
            # again raises "Project already has an active primary repository.", the API
            # transaction rolls back the new credential, and Connect can never finish.
            # Keeping the binding is what the retry promised.
            binding = self._existing_repository_binding(
                connection, project_id=project_id, repository=repository,
            )
            if binding is not None and binding["status"] != "active":
                binding = self.update_repository_binding(
                    connection, project_id=project_id, binding_id=binding["id"],
                    role=role or "primary", status="active", default_branch=None,
                    metadata=None, actor=actor,
                )
            if binding is None:
                binding = self.create_repository_binding(
                    connection,
                    project_id=project_id,
                    connection_id=created_connection["id"],
                    repository=repository,
                    role=role or "primary",
                    default_branch=None,
                    metadata={"setup": "easy_connect"},
                    actor=actor,
                )
            if test_after_link:
                test_result = self.test_connection(
                    connection,
                    project_id=project_id,
                    connection_id=created_connection["id"],
                    binding_id=binding["id"],
                    dedupe_key=(
                        f"github-easy-connect:{project_id}:"
                        f"{created_connection['id']}:{binding['id']}"
                    ),
                    actor=actor,
                )
                created_connection = test_result.get("connection") or self.get_connection(
                    connection, project_id, created_connection["id"]
                )
                binding = test_result.get("repository_binding") or binding
        emit_event(
            connection,
            project_id,
            "github.easy_connect_completed",
            actor,
            "github_connection",
            created_connection["id"],
            {
                "auth_method": created_connection["auth_method"],
                "repository": (binding or {}).get("full_name"),
                "tested": bool(test_result),
                "test_status": (test_result or {}).get("status"),
            },
        )
        return {
            "connection": created_connection,
            "repository_binding": binding,
            "test": test_result,
            "credential_ref": credential_ref,
        }

    def list_accessible_repositories(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List GitHub repositories visible to a project connection (for easy linking)."""
        github_connection = self.get_connection(
            connection, project_id, connection_id
        )
        if github_connection["status"] in {"disabled", "revoked"}:
            raise GitHubConnectionStateError(
                f"GitHub connection is {github_connection['status']}."
            )
        if github_connection["auth_method"] != "personal_access_token":
            raise ValueError(
                "Repository listing is available for personal_access_token "
                "connections. For GitHub App installs, bind repositories by "
                "owner/name from the installation."
            )
        page_limit = max(1, min(int(limit), 100))
        # Binding-less adapter: use a placeholder repo identity; list uses /user/repos.
        placeholder = {
            "owner": "_",
            "name": "_",
            "full_name": "_/_",
        }
        adapter = self._make_adapter(
            connection,
            project_id=project_id,
            github_connection=github_connection,
            binding=placeholder,
        )
        return adapter.list_accessible_repositories(
            per_page=min(page_limit, 50),
            max_pages=max(1, (page_limit + 49) // 50),
        )[:page_limit]

    def adapter_for_binding(
        self,
        connection: Connection,
        *,
        project_id: str,
        binding_id: str,
    ) -> tuple[GitHubAdapter, dict[str, Any], dict[str, Any]]:
        """Resolve a live project binding to an execution-scoped adapter."""
        binding = self.get_repository_binding(connection, project_id, binding_id)
        from . import local_repo

        if binding.get("host") == "local" or local_repo.is_local_owner(binding.get("owner")):
            # BOSSAPP-918: a repository BOSS keeps on this machine — no connection, no credential.
            from .local_repo_host import LocalGitAdapter

            return (LocalGitAdapter(self.settings, owner=binding["owner"], repo=binding["name"],
                                    project_id=project_id),
                    {}, binding)
        github_connection = self.get_connection(
            connection, project_id, binding["connection_id"]
        )
        if github_connection["status"] != "active":
            raise GitHubConnectionStateError(
                "GitHub connection must pass its connection test before branch operations."
            )
        if binding["status"] != "active":
            raise GitHubConnectionStateError("GitHub repository binding is disabled.")
        return (
            self._make_adapter(
                connection,
                project_id=project_id,
                github_connection=github_connection,
                binding=binding,
            ),
            github_connection,
            binding,
        )

    def _explain_repository_failure(
        self,
        connection: Connection,
        *,
        project_id: str,
        github_connection: dict[str, Any],
        binding: dict[str, Any],
        error: BaseException,
    ) -> str:
        """Why GitHub would not show us this repository, in terms the operator can act on.

        The raw message is a URL and a status code. What the operator needs is which account
        the token belongs to and which repositories it can actually reach — one extra call on
        a path that has already failed, and it turns "404 Not Found" into the sentence that
        names the fix.
        """
        base = _redact_credentials(error)
        full_name = binding.get("full_name") or ""
        if "404" not in base and "Not Found" not in base:
            return base
        hint = (f"GitHub will not confirm that {full_name} exists to this token. For a PRIVATE "
                f"repository that is what a token without access returns — it is a scope "
                f"answer, not a missing repository.")
        try:
            record = self.secret_refs.require_usable(
                connection, project_id=project_id,
                credential_ref=self._credential_ref(connection, project_id, github_connection["id"]))
            api = github_urls.api_base(github_connection.get("api_base_url"))
            credential = self._tag_by_origin(self._resolve_secret(record, connection), record, api,
                                             connection=connection, project_id=project_id,
                                             connection_id=str(github_connection["id"]))
            who = self._github_get("/user", credential, api_base=api) or {}
            login = str(who.get("login") or "").strip()
            repos = self._github_get(
                "/user/repos?per_page=100&affiliation=owner,collaborator,"
                "organization_member", credential, api_base=api)
            if login:
                hint += f" The token belongs to {login}."
            if isinstance(repos, list):
                names = sorted(str(r.get("full_name") or "") for r in repos)
                shown = ", ".join(names[:10]) or "none"
                hint += (f" It can reach {len(names)} repositor"
                         f"{'y' if len(names) == 1 else 'ies'}: {shown}.")
                if full_name and full_name not in names:
                    hint += (f" {full_name} is not among them — add it under Repository "
                             f"access on the token, or pick a repository it already covers. "
                             f"Editing the token keeps its value, so nothing needs pasting "
                             f"again.")
        except Exception as exc:  # noqa: BLE001 — the hint is a bonus, never the failure
            hint += f" (could not ask GitHub what the token covers: {type(exc).__name__})"
        return f"{base} — {hint}"

    @staticmethod
    def _github_get(path: str, credential: str, timeout: int = 15, api_base: str = "") -> Any:
        """A read against GitHub with the connection's own credential. Returns None on error."""
        import urllib.error
        import urllib.request

        url = f"{github_urls.api_base(api_base)}{path}"
        github_urls.check_send(credential, url, where="github_connections")
        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {credential}",
                     "Accept": "application/vnd.github+json",
                     "User-Agent": "boss-setup-check"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode() or "null")
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def _make_adapter(
        self,
        connection: Connection,
        *,
        project_id: str,
        github_connection: dict[str, Any],
        binding: dict[str, Any],
    ) -> GitHubAdapter:
        credential_ref = self._credential_ref(
            connection, project_id, github_connection["id"]
        )
        secret_ref = self.secret_refs.require_usable(
            connection,
            project_id=project_id,
            credential_ref=credential_ref,
        )
        # ASK THE QUESTION DIRECTLY. `self.secret_resolver is self._resolve_secret` is always
        # False: line 61 stored a bound method and this created a NEW one to compare it
        # against, and bound methods are never identical under `is`. So the branch that passes
        # the live connection never ran, resolution fell back to `_active_connection`, and on
        # the setup path — where nothing had set it — the token could not be read at all. The
        # operator saw "Connected, but the check failed: failed".
        #
        # `_custom_secret_resolver` is the thing actually being asked about: did the caller
        # inject a resolver, or is this our own?
        credential = None
        if self._custom_secret_resolver is None and github_connection.get("auth_method") != "github_app":
            # THE APP FIRST, THE CONNECTION'S CREDENTIAL AS THE FALLBACK — the order repo_token
            # and token_for_repository already follow. When the Setup App is connected, push with
            # ITS token for THIS binding's repository and permissions (control_plane_token: one
            # repository, `workflows: write` while that repository opted in). This adapter read
            # the connection's credential first: on the laptop a fine-grained PAT without the
            # Workflows permission, so a finished Order API build was refused 403 on
            # .github/workflows/order-api.yml at every delivery and redelivery (D2,
            # crun_4eec9642) while the App's installation granted workflows. When the reference
            # IS the App (`identity_github:app`) resolving it would mint one token for every
            # repository from a fixed set, which is wider than the work. None here (no Setup
            # App, or it does not cover the repository): the connection's credential, as before.
            owner, _, name = str(binding.get("full_name") or "").partition("/")
            # The Setup App lives on the INSTALL's GitHub; its token never goes to another host
            # (a GHES connection's API base) and vice versa (BOSSAPP-1286).
            same_host = github_urls.api_base(github_connection.get("api_base_url")) == \
                github_urls.api_base()
            if owner and name and same_host:
                try:
                    from boss_engine.identity import github_setup

                    with connection.begin_nested():
                        credential = github_setup.control_plane_token(connection, owner, name)
                except Exception:  # noqa: BLE001 — the connection's credential still works
                    credential = None
        if credential:
            credential = github_urls.tag(credential, "")   # the Setup App: the install's host
        if not credential and self._custom_secret_resolver is None:
            credential = self._tag_by_origin(self._resolve_secret(secret_ref, connection),
                                             secret_ref, github_connection.get("api_base_url"),
                                             connection=connection, project_id=project_id,
                                             connection_id=str(github_connection["id"]))
        elif not credential:
            credential = self._tag_by_origin(self.secret_resolver(secret_ref), secret_ref,
                                             github_connection.get("api_base_url"),
                                             connection=connection, project_id=project_id,
                                             connection_id=str(github_connection["id"]))
        if not credential:
            raise GitHubConnectionStateError(
                "GitHub SecretRef could not be resolved by this execution node."
            )
        conn_base = github_urls.api_base(github_connection.get("api_base_url"))
        if conn_base != github_urls.api_base() and \
                github_urls.credential_api_base(credential) != conn_base:
            # BOSSAPP-1286: a token for another GitHub host is accepted only from this
            # connection's own slot. A connection made before that rule must re-save its token.
            raise GitHubConnectionStateError(
                f"Re-save this connection's token: a token for {github_urls.web_host(conn_base)} "
                "must be saved through the connection itself (Setup › GitHub access › Replace "
                "token). BOSS will not send another stored secret to that host.")
        if github_connection["auth_method"] == "github_app":
            scoped_settings = self.settings.model_copy(
                update={
                    "github_token": None,
                    "github_app_id": github_connection["app_id"],
                    "github_app_installation_id": github_connection[
                        "installation_id"
                    ],
                    "github_app_private_key": credential,
                    "github_app_private_key_path": None,
                }
            )
            return self.adapter_factory(
                scoped_settings,
                owner=binding["owner"],
                repo=binding["name"],
                api_base_url=github_connection["api_base_url"],
            )
        return self.adapter_factory(
            self.settings,
            owner=binding["owner"],
            repo=binding["name"],
            token=credential,
            api_base_url=github_connection["api_base_url"],
        )

    def _record_test_result(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
        binding_id: str,
        status: str,
        result: dict[str, Any],
        actor: str,
    ) -> None:
        connection.execute(
            text(
                """
                UPDATE github_connections
                SET status = :connection_status,
                    account_login = :account_login,
                    granted_permissions = CAST(:granted_permissions AS JSONB),
                    missing_permissions = CAST(:missing_permissions AS JSONB),
                    last_test_status = :test_status,
                    last_tested_at = now(),
                    last_error = NULL,
                    updated_at = now()
                WHERE project_id = :project_id AND id = :connection_id
                """
            ),
            {
                "project_id": project_id,
                "connection_id": connection_id,
                "connection_status": "active" if status == "passed" else "error",
                "account_login": result.get("account_login"),
                "granted_permissions": json.dumps(
                    result.get("granted_permissions") or []
                ),
                "missing_permissions": json.dumps(
                    result.get("missing_permissions") or []
                ),
                "test_status": status,
            },
        )
        connection.execute(
            text(
                """
                UPDATE github_repository_bindings
                SET repository_id = :repository_id,
                    default_branch = :default_branch,
                    -- read from the host: a later move of it is followed (build_base_branch)
                    metadata = CASE WHEN CAST(:default_branch AS TEXT) IS NULL THEN metadata
                               ELSE metadata || '{"default_branch_from": "host"}'::jsonb END,
                    visibility = :visibility,
                    archived = :archived,
                    permissions = CAST(:permissions AS JSONB),
                    capabilities = CAST(:capabilities AS JSONB),
                    last_synced_at = now(),
                    updated_at = now()
                WHERE project_id = :project_id AND id = :binding_id
                """
            ),
            {
                "project_id": project_id,
                "binding_id": binding_id,
                "repository_id": result.get("repository_id"),
                "default_branch": result.get("default_branch"),
                "visibility": result.get("visibility"),
                "archived": result.get("archived", False),
                "permissions": json.dumps(
                    {
                        key: True
                        for key in result.get("granted_permissions") or []
                    }
                ),
                "capabilities": json.dumps(result.get("capabilities") or []),
            },
        )
        emit_event(
            connection,
            project_id,
            f"github.connection_test_{status}",
            actor,
            "github_connection",
            connection_id,
            {
                "repository_binding_id": binding_id,
                "granted_permissions": result.get("granted_permissions") or [],
                "missing_permissions": result.get("missing_permissions") or [],
            },
        )

    def _record_test_failure(
        self,
        connection: Connection,
        *,
        project_id: str,
        connection_id: str,
        actor: str,
        error: dict[str, Any],
    ) -> None:
        connection.execute(
            text(
                """
                UPDATE github_connections
                SET status = 'error',
                    last_test_status = 'failed',
                    last_tested_at = now(),
                    last_error = CAST(:error AS JSONB),
                    updated_at = now()
                WHERE project_id = :project_id AND id = :connection_id
                """
            ),
            {
                "project_id": project_id,
                "connection_id": connection_id,
                "error": json.dumps(error),
            },
        )
        emit_event(
            connection,
            project_id,
            "github.connection_test_failed",
            actor,
            "github_connection",
            connection_id,
            {"error": error},
        )

    def _credential_ref(
        self, connection: Connection, project_id: str, connection_id: str
    ) -> str:
        value = connection.execute(
            text(
                """
                SELECT credential_ref
                FROM github_connections
                WHERE project_id = :project_id AND id = :connection_id
                """
            ),
            {"project_id": project_id, "connection_id": connection_id},
        ).scalar_one_or_none()
        if value is None:
            raise GitHubConnectionNotFoundError("GitHub connection not found.")
        return str(value)

    def _resolve_secret(
        self,
        secret_ref: dict[str, Any],
        connection: Optional[Connection] = None,
    ) -> str:
        """Resolve a GitHub SecretRef at use time. Never logs secret material.

        Dicts with an id go through ``resolve_secret_ref`` (every backend).
        Env refs still resolve via ``backend_for("environment")``.
        Unusable refs fail closed as ``GitHubConnectionStateError``.
        """
        if not isinstance(secret_ref, dict):
            raise GitHubConnectionStateError(
                "GitHub SecretRef could not be resolved by this execution node."
            )
        conn = connection if connection is not None else self._active_connection
        try:
            ref_id = str(secret_ref.get("id") or "").strip()
            if ref_id and conn is not None:
                value = resolve_secret_ref(conn, ref_id, self.settings)
            elif str(secret_ref.get("ref_kind") or "").strip().lower() in {
                "env",
                "environment",
            } and secret_ref.get("ref_key"):
                value = backend_for("environment", self.settings).get(
                    str(secret_ref["ref_key"])
                )
            else:
                raise GitHubConnectionStateError(
                    "GitHub SecretRef could not be resolved by this execution node."
                )
        except SecretUnavailable as error:
            raise GitHubConnectionStateError(
                "GitHub SecretRef could not be resolved by this execution node."
            ) from error
        if not str(value or "").strip():
            raise GitHubConnectionStateError(
                "GitHub SecretRef could not be resolved by this execution node."
            )
        return value

    @staticmethod
    def _scope(connection: Connection, project_id: str) -> dict[str, str]:
        row = connection.execute(
            text(
                """
                SELECT w.id AS workspace_id, w.org_id
                FROM projects p
                JOIN workspaces w ON w.id = p.workspace_id
                WHERE p.id = :project_id
                """
            ),
            {"project_id": project_id},
        ).mappings().first()
        if row is None:
            raise ValueError("Project not found.")
        return dict(row)

    @classmethod
    def _normalize_permissions(cls, permissions: list[str]) -> list[str]:
        normalized = sorted(
            {
                str(permission).strip().lower()
                for permission in permissions
                if str(permission).strip()
            }
        )
        invalid = [
            permission
            for permission in normalized
            if permission not in cls.REPOSITORY_PERMISSIONS
        ]
        if invalid:
            raise ValueError(
                "required_permissions contains unsupported values: "
                + ", ".join(invalid)
                + "."
            )
        if not normalized:
            raise ValueError("required_permissions must contain at least one value.")
        return normalized

    @classmethod
    def _normalize_repository(cls, repository: str) -> tuple[str, str, str]:
        """owner/name, from whatever form of it somebody actually has to hand.

        A person told "the repository" reaches for the thing in their address bar, because that
        is where the repository is. Refusing a pasted GitHub URL with "repository must use a
        valid 'owner/name' format" makes them retype what they had already given us correctly,
        and the field cannot say which two words of the URL it wanted. Every form below names
        the same repository unambiguously, so all of them are accepted:

            example-user/boss-sandbox
            https://github.com/example-user/boss-sandbox
            https://github.com/example-user/boss-sandbox/tree/main/docs
            git@github.com:example-user/boss-sandbox.git
        """
        text_value = (repository or "").strip()
        # A URL or an SSH remote: take the first two path segments after the host, which is
        # where owner and name are in every GitHub address shape.
        match = re.match(
            r"^(?:https?://|git\+ssh://|ssh://)?(?:[^@/]+@)?[^/:]*github[^/:]*[/:]"
            r"(?P<owner>[^/]+)/(?P<name>[^/#?]+)",
            text_value, flags=re.IGNORECASE)
        if match:
            owner, name = match.group("owner"), match.group("name")
            # `.git` belongs to the clone URL, not to the repository's name.
            if name.endswith(".git"):
                name = name[: -len(".git")]
            text_value = f"{owner}/{name}"
        owner, separator, name = text_value.partition("/")
        # Trailing path — /tree/main, /pull/3 — is a place IN the repository, not part of it.
        name = name.split("/", 1)[0]
        if (
            not separator
            or not cls._REPOSITORY_PART.fullmatch(owner)
            or not cls._REPOSITORY_PART.fullmatch(name)
        ):
            raise ValueError("repository must use a valid 'owner/name' format.")
        return owner, name, f"{owner}/{name}"

    @staticmethod
    def _normalize_api_base_url(value: str) -> str:
        parsed = urlparse(value.strip().rstrip("/"))
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "api_base_url must be an HTTPS origin without credentials, query, or fragment."
            )
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")

    @classmethod
    def capabilities_for(cls, granted_permissions: list[str]) -> list[str]:
        """Deterministic map from GitHub repository permissions to BOSS capabilities.

        The connection test records this on the binding and the setup UI shows it, so both
        surfaces need to answer "what can this token actually do" in BOSS's own vocabulary and
        get the SAME answer. Exposing the mapping as a named, public method — rather than
        leaving it private to ``test_connection`` — is what lets every caller ask once.

        Permissions are normalized the same way the connection stores them, so a caller may
        pass GitHub's raw permission names in any case without changing the result.
        """
        granted = {
            str(permission).strip().lower()
            for permission in (granted_permissions or [])
            if str(permission).strip()
        }
        capabilities = ["repository.read"]
        if granted.intersection({"push", "maintain", "admin"}):
            capabilities.extend(
                [
                    "contents.write",
                    "branches.write",
                    "pull_requests.write",
                    "issues.write",
                ]
            )
        if granted.intersection({"triage", "push", "maintain", "admin"}):
            capabilities.append("issues.triage")
        if granted.intersection({"maintain", "admin"}):
            capabilities.append("repository.maintain")
        if "admin" in granted:
            capabilities.append("repository.admin")
        return sorted(set(capabilities))

    @staticmethod
    def _capabilities(granted_permissions: list[str]) -> list[str]:
        return GitHubConnectionService.capabilities_for(granted_permissions)

    @staticmethod
    def _required_text(value: Optional[str], field: str) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError(f"{field} must be non-empty.")
        return normalized

    @staticmethod
    def _serialize_connection(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "connection_label": row["connection_label"],
            "auth_method": row["auth_method"],
            "credential_configured": bool(row["credential_ref"]),
            "app_id": row["app_id"],
            "installation_id": row["installation_id"],
            "api_base_url": row["api_base_url"],
            "status": row["status"],
            "required_permissions": row["required_permissions"] or [],
            "granted_permissions": row["granted_permissions"] or [],
            "missing_permissions": row["missing_permissions"] or [],
            # BOSSAPP-1160: can this connection make repositories? From the recorded flow
            # permissions; None until a test said (an untested or fine-grained token).
            "can_create_repos": can_create_repos(row["granted_permissions"], row["missing_permissions"]),
            "account_login": row["account_login"],
            "metadata": row["metadata"] or {},
            "last_test_status": row["last_test_status"],
            "last_tested_at": (
                row["last_tested_at"].isoformat() if row["last_tested_at"] else None
            ),
            "last_error": row["last_error"],
            "disabled_at": (
                row["disabled_at"].isoformat() if row["disabled_at"] else None
            ),
            "disabled_by": row["disabled_by"],
            "revoked_at": (
                row["revoked_at"].isoformat() if row["revoked_at"] else None
            ),
            "revoked_by": row["revoked_by"],
            "created_by": row["created_by"],
            "created_at": row["created_at"].isoformat(),
            "updated_at": row["updated_at"].isoformat(),
        }

    @staticmethod
    def _serialize_binding(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "connection_id": row["connection_id"],
            "repository_id": row["repository_id"],
            # BOSSAPP-918: where the code is — github, or a repository BOSS keeps locally.
            "host": (row.get("host") if hasattr(row, "get") else None) or "github",
            "owner": row["owner"],
            "name": row["name"],
            "full_name": row["full_name"],
            "role": row["role"],
            "default_branch": row["default_branch"],
            "visibility": row["visibility"],
            "archived": bool(row["archived"]),
            "status": row["status"],
            "permissions": row["permissions"] or {},
            "capabilities": row["capabilities"] or [],
            "metadata": row["metadata"] or {},
            "last_synced_at": (
                row["last_synced_at"].isoformat() if row["last_synced_at"] else None
            ),
            "created_by": row["created_by"],
            "created_at": row["created_at"].isoformat(),
            "updated_at": row["updated_at"].isoformat(),
        }


def can_create_repos(granted: Any, missing: Any) -> dict[str, Any]:
    """{ok: True|False|None, missing: [...]} from a connection's recorded permissions: `ok` is
    None until a test recorded the flow permission (BOSSAPP-1160)."""
    granted_set = {str(p) for p in (granted or [])}
    missing_set = {str(p) for p in (missing or [])}
    if "administration" in granted_set:
        return {"ok": True, "missing": []}
    if "administration" in missing_set:
        return {"ok": False, "missing": ["administration"]}
    return {"ok": None, "missing": []}


#: How long the install's GHES host list is reused (egress asks per request).
GHES_HOSTS_TTL_S = 60.0
_GHES_HOSTS_CACHE: dict[str, Any] = {}
#: Seam for tests: replaces the database read, ``(db) -> iterable of api_base_url values``.
GHES_BASES_LOOKUP: Optional[Callable[[Any], Any]] = None


def reset_ghes_hosts_cache() -> None:
    _GHES_HOSTS_CACHE.clear()


def _connection_api_bases(db: Any) -> list[str]:
    if GHES_BASES_LOOKUP is not None:
        return [str(b) for b in (GHES_BASES_LOOKUP(db) or ()) if b]
    sql = text("SELECT DISTINCT api_base_url FROM github_connections "
               "WHERE status IN ('configured', 'active') AND api_base_url IS NOT NULL")
    if hasattr(db, "execute") and not hasattr(db, "connect"):      # a Connection
        with db.begin_nested():
            return [str(r[0]) for r in db.execute(sql)]
    with db.connect() as c:                                          # an Engine
        return [str(r[0]) for r in c.execute(sql)]


def ghes_hosts(db: Any) -> dict[str, str]:
    """THE GitHub Enterprise Server hosts this install reaches (BOSSAPP-1286), as
    ``{host: REST base}``: the install's own (BOSS_GITHUB_API_URL / _WEB_URL) and every active or
    configured connection's ``api_base_url`` that is not github.com. Both the web host and the API
    host of each map to its REST base. Egress fences, routes and rewrites exactly these; cached
    for GHES_HOSTS_TTL_S. A database that cannot be read keeps the last answer."""
    import time
    from urllib.parse import urlsplit

    now = time.monotonic()
    hit = _GHES_HOSTS_CACHE.get("hosts")
    if hit is not None and now < hit[0]:
        return dict(hit[1])
    bases = [github_urls.install_api_base()]
    try:
        bases += _connection_api_bases(db)
    except Exception as error:  # noqa: BLE001 — keep the last known list (or the install's)
        logger.warning("github: could not read the connections' API bases: %s", type(error).__name__)
        if hit is not None:
            return dict(hit[1])
    out: dict[str, str] = {}
    for raw in bases:
        api = github_urls.api_base(raw)
        if api == github_urls.PUBLIC_API:
            continue
        for url in (api, github_urls.web_base_for(api)):
            host = (urlsplit(url).hostname or "").lower()
            if host and host not in github_urls.PUBLIC_HOSTS:
                out.setdefault(host, api)
    _GHES_HOSTS_CACHE["hosts"] = (now + GHES_HOSTS_TTL_S, out)
    return dict(out)


#: The metadata key a connection's own flow (create / repoint / rotate) writes on the secret it
#: stored for that connection. It is RESERVED: SecretRefService refuses it in any metadata a
#: person or agent supplies, so only BOSS's connection flow can bind a slot (BOSSAPP-1286).
CONNECTION_SLOT_KEY = "connection_slot"
#: The ONLY key form a connection slot's material lives at: ``ghconn-<its own ref id>``. Lower
#: case and a hyphen: secrets_service.ref_key_for only ever emits ``BOSS_[A-Z0-9_]``, and
#: SecretRefService refuses this prefix for any named reference.
CONNECTION_SLOT_PREFIX = "ghconn-"


#: The stores BOSS itself writes a connection slot's material to (never a host variable, a
#: host file or the Setup App).
SLOT_STORES = frozenset({"database", "local_vault", "vault", "infisical",
                         "platform_secret_store"})


def connection_slot_key(ref_id: str) -> str:
    return f"{CONNECTION_SLOT_PREFIX}{ref_id}"


def _in_slot_form(record: Any) -> bool:
    """The reference's material lives at its own unique slot key, in a store BOSS writes."""
    backend = str(record.get("storage_backend") or "").lower()
    return bool(record.get("id")) and backend in SLOT_STORES \
        and str(record.get("ref_kind") or "").lower() == backend \
        and str(record.get("ref_key") or "") == connection_slot_key(str(record["id"]))


def _is_connection_slot_for(record: Any, project_id: str, connection_id: Optional[str], *,
                            api_base: Any = None, fresh: bool = False) -> bool:
    """A slot this connection's flow wrote: pending AND written by this very flow (``fresh``:
    the same service call chain that just stored it), or already bound to this connection and
    the same host ``api_base`` (BOSSAPP-1490)."""
    meta = record.get("metadata") if isinstance(record, dict) and isinstance(
        record.get("metadata"), dict) else {}
    slot = meta.get(CONNECTION_SLOT_KEY)
    if not isinstance(record, dict) or not _in_slot_form(record):
        return False
    if not isinstance(slot, dict) or str(slot.get("project_id") or "") != str(project_id) or \
            str(record.get("project_id") or "") != str(project_id):
        return False
    if fresh and bool(slot.get("pending")):
        return True
    if not (bool(connection_id) and str(slot.get("connection_id") or "") == str(connection_id)):
        return False
    # BOSSAPP-1490: if api_base was recorded on the slot, it must match the target api_base.
    if api_base and slot.get("api_base"):
        if github_urls.api_base(slot["api_base"]) != github_urls.api_base(api_base):
            return False
    return True


def credential_host_for(record: Any, conn_base: Any, project_id: Optional[str],
                        connection_id: Optional[str] = None) -> str:
    """THE RULE (BOSSAPP-1286, BOSSAPP-1490): the REST base a resolved credential belongs to.
    A connection's non-install base ONLY for a credential in a slot BOUND TO THAT CONNECTION AND
    HOST — written by BOSS through the connection's own create/repoint/rotate flow, which records
    ``metadata.connection_slot = {connection_id, project_id, api_base}`` at write time."""
    if not isinstance(record, dict) or not connection_id or not project_id:
        return ""
    if not _in_slot_form(record):
        return ""
    meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    slot = meta.get(CONNECTION_SLOT_KEY) if isinstance(meta, dict) else None
    if not isinstance(slot, dict):
        return ""
    if str(slot.get("connection_id") or "") != str(connection_id) or \
            str(slot.get("project_id") or "") != str(project_id) or \
            str(record.get("project_id") or "") != str(project_id) or \
            str(record.get("scope_type") or "project").lower() != "project":
        return ""
    target_base = github_urls.api_base(conn_base)
    if slot.get("api_base") and github_urls.api_base(slot["api_base"]) != target_base:
        # BOSSAPP-1490: slot is bound to a different host -> refuse sending to conn_base.
        return ""
    return target_base


def _ref_origin(ref: Any) -> tuple[str, str]:
    """(kind, key) of where a credential reference's secret lives: a SecretRef record
    (``ref_kind``/``ref_key``) or a ``kind:key`` string such as ``env:BOSS_GITHUB_TOKEN``."""
    if isinstance(ref, dict):
        return str(ref.get("ref_kind") or "").lower(), str(ref.get("ref_key") or "")
    kind, _, key = str(ref or "").partition(":")
    return kind.lower(), key


def _refuse_env_ref_on_another_host(ref: Any, api_base_url: Any) -> None:
    """A host environment credential (env:NAME) belongs to the INSTALL's GitHub: a connection
    may not pair it with another API base (BOSSAPP-1286, rc6 N-1) — the token would otherwise be
    sent to whatever host the connection names."""
    kind, name = _ref_origin(ref)
    if kind == "env" and github_urls.api_base(api_base_url) != github_urls.api_base():
        raise ValueError(
            f"{name or 'This environment credential'} is the install's own GitHub credential; it "
            f"goes only to {github_urls.web_host()}. Paste a token for the other host instead.")


def api_base_for_repository(connection: Connection, project_id: Optional[str], owner: str = "",
                            repo: str = "") -> str:
    """THE REST base for a repository (BOSSAPP-1286): the ``api_base_url`` of the connection
    owner/repo is BOUND through (a GitHub Enterprise Server connection answers
    ``https://<host>/api/v3``), else the install's (github_urls.api_base()). Never another
    connection's base: the base and the token must come from the same place (repo_access.resolve
    pairs them), so there is no "primary/newest connection" fallback here."""
    wanted = f"{owner}/{repo}".strip("/").lower()
    if project_id and "/" in wanted:
        try:
            with connection.begin_nested():
                row = connection.execute(text(
                    """
                    SELECT c.api_base_url
                    FROM github_repository_bindings b
                    JOIN github_connections c ON c.id = b.connection_id
                    WHERE b.project_id = :p AND b.status = 'active'
                      AND c.status IN ('configured', 'active')
                      AND LOWER(b.full_name) = :want
                    ORDER BY (b.role = 'primary') DESC, b.updated_at DESC
                    LIMIT 1
                    """), {"p": project_id, "want": wanted}).first()
            if row is not None and row[0]:
                return github_urls.api_base(row[0])
        except Exception as error:  # noqa: BLE001 — an older schema: the install's base
            logger.debug("github: api base lookup failed: %s", type(error).__name__)
    return github_urls.api_base()


def github_access_for(connection: Connection, settings: Settings, project_id: str, owner: str,
                      repo: str) -> tuple[str, str]:
    """(token, REST base) for owner/repo, chosen TOGETHER by the one resolver under the build's
    rule (github_token_for): the token is only ever sent to the base it belongs to. ("", base)
    when no credential of that host is held."""
    try:
        from .repo_access import resolve

        got = resolve(connection, settings, project_id, owner, repo, bound_only=True,
                      verify=False)
        return got.token or "", got.api_base or api_base_for_repository(connection, project_id,
                                                                        owner, repo)
    except Exception:  # noqa: BLE001 — no token is an answer; the caller reports it
        logger.debug("no usable GitHub credential for %s", project_id, exc_info=True)
        return "", api_base_for_repository(connection, project_id, owner, repo)


def build_credential(connection: Connection, settings: Settings, project_id: Optional[str],
                     owner: str, repo: str) -> tuple[str, str]:
    """(token, REST base) a BUILD clones and pushes with. On the install's own GitHub host the
    shared decision stays (github_app_adapter.repo_token: the App's installation token where it
    covers the repository, else the PAT, else the project's registered credential); on any
    other host (a GHES connection) only that host's credential, from the one resolver. The two
    are never mixed (BOSSAPP-1286)."""
    base = api_base_for_repository(connection, project_id, owner, repo)
    if base == github_urls.api_base():
        from .github_app_adapter import repo_token

        try:
            token = repo_token(settings, owner, repo, connection=connection,
                               project_id=project_id or "") or ""
            # The base the token itself belongs to (its tag), never a separately chosen one.
            return token, github_urls.credential_api_base(token) if token else base
        except Exception:  # noqa: BLE001 — the resolver below is the fallback
            logger.debug("github: repo_token failed for %s/%s", owner, repo, exc_info=True)
    return github_access_for(connection, settings, project_id or "", owner, repo)


def github_credential(engine: Any, settings: Settings, project_id: Optional[str], owner: str,
                      repo: str, *, prefer_app: bool = False) -> Callable[[], tuple[str, str]]:
    """A deferred (token, REST base) pair for identity.runs.repo_access and the like: resolved
    when called, in its own transaction, by github_access_for. ``prefer_app`` uses the install's
    App installation token instead — only when the repository's host IS the install's."""

    def pair() -> tuple[str, str]:
        with engine.begin() as connection:
            token, base = github_access_for(connection, settings, project_id or "", owner, repo)
        if prefer_app and github_urls.api_base(base) == github_urls.api_base():
            try:
                from .github_app_adapter import repo_token

                token = repo_token(settings, owner, repo) or token
            except Exception:  # noqa: BLE001 — the paired token still answers
                logger.debug("github: no App token for %s/%s", owner, repo, exc_info=True)
        return token or "", base

    return pair


def github_token_for(connection: Connection, settings: Settings, project_id: str, owner: str,
                     repo: str) -> str:
    """The credential this project's repository is actually connected with.

    `owner`/`repo` resolve the token through `token_for_repository`, so a project holding
    SEVERAL GitHub connections (several accounts) hands each repository its own connection's
    token rather than "whichever connection was updated most recently".

    THE ENVIRONMENT FIELD IS THE OLD WAY. `settings.github_token` configures a target repo
    install-wide, and it is empty on any install that connected one through the wizard — there
    the credential belongs to the project's GitHub connection and its value lives in a secret
    store. Code that read the setting directly got an empty string, handed git an anonymous
    HTTPS URL for a private repository, and failed with git asking for a username on a terminal
    nobody is sitting at:

        fatal: could not read Username for 'https://github.com': No such device or address

    Which reads as a broken GitHub connection and is not one. Measured on a live install: the
    connection reported `active` with `last_test_status: passed` while every preview clone on
    the run failed this way, fifty-some times.

    The environment still wins where it is set, so an install configured the old way keeps
    working unchanged. No token is a legitimate answer — a public repository clones without
    one, and for a private one the clone's own error is the honest report.
    """
    # THE ONE RESOLVER (repo_access, BOSSAPP-1338) under the build's rule: the environment
    # token, else this project's own binding of owner/repo — never another repository's token,
    # and nothing asked of GitHub.
    try:
        from .repo_access import resolve

        got = resolve(connection, settings, project_id, owner, repo, bound_only=True,
                      verify=False)
        return got.token or ""
    except Exception:  # noqa: BLE001 — no token is an answer; the clone reports it
        logger.debug("no usable GitHub credential for %s", project_id, exc_info=True)
        return ""
