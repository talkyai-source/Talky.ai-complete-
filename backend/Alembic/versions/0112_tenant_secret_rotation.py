"""Let a workspace's stored key be replaced: one CURRENT secret per name, not one active row.

A replaced secret stays active for its grace period next to its successor, and every
revoked one stays as history. ``UNIQUE (tenant_id, secret_name, is_active)`` allowed
neither, so replacing a workspace-owned secret, or revoking the same name twice, failed.
The partial index keeps the rule that matters: a name has one current secret.

Going back to an older release is code-only: the older code runs unchanged on the index.
"""
from alembic import op

revision = "0112_tenant_secret_rotation"
down_revision = "0111_appsumo_licenses"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='5s'")
    # The old rule is stricter than the new one, so the existing rows always fit.
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_tenant_secrets_current_name
            ON public.tenant_secrets (tenant_id, secret_name)
            WHERE is_active AND rotated_to IS NULL
    """)
    op.execute(
        "ALTER TABLE public.tenant_secrets "
        "DROP CONSTRAINT IF EXISTS tenant_secrets_tenant_id_secret_name_is_active_key"
    )


def downgrade():
    raise RuntimeError(
        "Replaced secrets no longer fit the old rule. Roll back the application or use a reviewed forward migration."
    )
