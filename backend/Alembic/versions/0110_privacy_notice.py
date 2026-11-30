"""Record a person's privacy notice dismissal and email outcome for each policy version.

The tables carry no GRANT of their own: the application's role gets its rights because
the same role creates them (or through the default privileges set by
backend/database/runtime_role_grants.sql). A release must check that the application's
role can read and add rows in both tables.

Going back to an older release is code-only: the downgrade refuses on purpose and the
two tables stay.
"""
from alembic import op

revision = "0110_privacy_notice"
down_revision = "0109_plan_retention_line"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("""
        CREATE TABLE IF NOT EXISTS public.privacy_notice_dismissals (
            id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id        UUID NOT NULL REFERENCES public.user_profiles(id) ON DELETE CASCADE,
            policy_version TEXT NOT NULL CHECK (policy_version ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
            dismissed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT privacy_notice_dismissals_user_version UNIQUE (user_id, policy_version)
        )
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS public.privacy_notice_emails (
            id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id        UUID NOT NULL REFERENCES public.user_profiles(id) ON DELETE CASCADE,
            policy_version TEXT NOT NULL CHECK (policy_version ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'),
            outcome        TEXT NOT NULL CHECK (outcome IN ('sent', 'failed', 'skipped')),
            sent_at        TIMESTAMPTZ,
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT privacy_notice_emails_sent_time CHECK ((outcome = 'sent') = (sent_at IS NOT NULL)),
            CONSTRAINT privacy_notice_emails_user_version UNIQUE (user_id, policy_version)
        )
    """)


def downgrade():
    raise RuntimeError(
        "Privacy notice history must be retained. Roll back the application or use a reviewed forward migration."
    )
