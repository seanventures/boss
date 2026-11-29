"""Renew eligible MCP grants ahead of use through the vault's single-flight refresh."""
import logging

from sqlalchemy import text

from ..config import get_settings
from ..identity import vault
from . import connection_credentials, mcp_oauth, mcp_registry

log = logging.getLogger(__name__)

_CLAIM = text("""
    WITH due AS (
        SELECT c.id FROM connection_credentials c
        JOIN identity_vault_items v ON v.id = c.vault_item_id
        JOIN mcp_servers s ON s.id = c.server_id AND s.project_id = c.project_id
        JOIN projects p ON p.id = c.project_id
        WHERE p.archived_at IS NULL AND s.enabled AND s.auth->>'type' = 'oauth'
          AND c.kind = 'oauth' AND c.status = 'active' AND v.status = 'active'
          AND v.provider = 'mcp:' || s.id AND v.refresh_enc IS NOT NULL
          AND COALESCE(s.provenance->'trusted' = 'true'::jsonb, s.provenance->>'source' = 'builtin')
          AND v.access_expires_at <= now() + interval '5 minutes'
          AND (v.last_refreshed_at IS NULL OR now() >= v.last_refreshed_at
                + (v.access_expires_at - v.last_refreshed_at) / 2)
          AND (c.renewal_after IS NULL OR c.renewal_after <= now())
          -- ONLY A GRANT SOMEBODY STILL USES. Renewal ahead of use keeps a scheduled read from
          -- waiting on a refresh; it must not keep a person's upstream grant alive forever. A
          -- credential idle past the window is left to the provider's own expiry (the next use
          -- still refreshes on demand), and a disabled, suspended or revoked person's never renews.
          AND COALESCE(v.last_used_at, c.created_at) >= now() - make_interval(days => :idle_days)
          AND NOT (c.subject_kind = 'user' AND EXISTS (
                SELECT 1 FROM identity_principals ip
                 WHERE ip.id = c.subject_id AND ip.status <> 'active'))
        ORDER BY c.renewal_after NULLS FIRST, v.access_expires_at, c.id
        LIMIT 1 FOR UPDATE OF c SKIP LOCKED
    )
    UPDATE connection_credentials c SET renewal_after = now() + interval '60 seconds'
    FROM due WHERE c.id = due.id RETURNING c.id, c.project_id, c.server_id, c.vault_item_id
""")


def sweep(engine, limit=32):
    idle_days = get_settings().mcp_renewal_idle_days
    for _ in range(limit):
        with engine.begin() as db:
            row = db.execute(_CLAIM, {"idle_days": idle_days}).mappings().first()
        if row is None:
            return
        try:
            with engine.begin() as db:
                server, auth = mcp_oauth._server_and_auth(db, row.project_id, row.server_id)
                if not server.get("enabled") or not mcp_registry.reviewed(server):
                    continue
                refresh = mcp_oauth.refresher(db, get_settings(), row.project_id, server, auth)
                vault.renew_connection(row.vault_item_id, provider=connection_credentials.provider_for(row.server_id),
                                       db=db, refresher=refresh)
        except vault.VaultNeedsReauth as error:
            with engine.begin() as db:
                connection_credentials.mark_needs_reauth(db, row.project_id, row.id, reason=error.code,
                                                         vault_item_id=row.vault_item_id)
        except Exception as error:
            log.warning("MCP credential renewal deferred for %s (%s)", row.id, type(error).__name__)
