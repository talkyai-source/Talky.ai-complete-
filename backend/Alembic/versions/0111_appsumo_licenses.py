"""Add an empty versioned deal catalog, private license bindings and replay receipts.

No commercial terms, plan rows or customer grants are installed by this migration.
The application must explicitly publish approved versions before processing grants.
"""
from alembic import op

revision = "0111_appsumo_licenses"
down_revision = "0110_privacy_notice"
branch_labels = None
depends_on = None

_SERVICE = "COALESCE(NULLIF(current_setting('app.bypass_rls', true), '')::boolean, false)"
_TENANT = "tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid"


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("""
        CREATE TABLE public.appsumo_tiers (
            version varchar(32) PRIMARY KEY CHECK (version ~ '^[a-z0-9][a-z0-9_-]{0,31}$'),
            partner_plan_name varchar(150) NOT NULL CHECK (btrim(partner_plan_name) <> ''),
            tier integer NOT NULL CHECK (tier > 0),
            effective_from timestamptz NOT NULL,
            minutes integer NOT NULL CHECK (minutes > 0),
            agents integer NOT NULL CHECK (agents > 0),
            users integer NOT NULL CHECK (users > 0),
            campaigns integer NOT NULL CHECK (campaigns > 0),
            concurrent_calls integer NOT NULL CHECK (concurrent_calls > 0),
            allow_topups boolean NOT NULL,
            UNIQUE (partner_plan_name, tier, effective_from)
        )
    """)
    op.execute("""
        CREATE TABLE public.appsumo_licenses (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            version varchar(32) NOT NULL REFERENCES public.appsumo_tiers(version),
            state text NOT NULL CHECK (state IN ('inactive', 'active', 'deactivated')),
            purchased_at timestamptz NOT NULL,
            event_ms bigint NOT NULL CHECK (event_ms > 0),
            tenant_id uuid REFERENCES public.tenants(id),
            bound_by uuid,
            buyer_digest bytea CHECK (octet_length(buyer_digest) = 32),
            bound_at timestamptz,
            paid_resumed_at timestamptz,
            updated_at timestamptz NOT NULL DEFAULT now(),
            CHECK (paid_resumed_at IS NULL OR (tenant_id IS NOT NULL AND state='deactivated')),
            CHECK ((tenant_id IS NULL) = (buyer_digest IS NULL)),
            CHECK ((tenant_id IS NULL) = (bound_at IS NULL)),
            CHECK ((tenant_id IS NULL) = (bound_by IS NULL)),
            CHECK (tenant_id IS NULL OR state <> 'inactive')
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX appsumo_active_tenant ON public.appsumo_licenses(tenant_id)
        WHERE tenant_id IS NOT NULL AND state = 'active'
    """)
    op.execute("""
        CREATE INDEX appsumo_tenant_history ON public.appsumo_licenses(tenant_id, bound_at DESC)
        WHERE tenant_id IS NOT NULL
    """)
    op.execute("""
        CREATE TABLE public.appsumo_license_refs (
            fingerprint bytea PRIMARY KEY CHECK (octet_length(fingerprint) = 32),
            license_id uuid NOT NULL REFERENCES public.appsumo_licenses(id),
            retired_at timestamptz
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX appsumo_current_ref ON public.appsumo_license_refs(license_id)
        WHERE retired_at IS NULL
    """)
    op.execute("""
        CREATE TABLE public.appsumo_events (
            receipt bytea PRIMARY KEY CHECK (octet_length(receipt) = 32),
            license_id uuid NOT NULL REFERENCES public.appsumo_licenses(id),
            event_kind text NOT NULL CHECK (event_kind IN (
                'purchase', 'activate', 'upgrade', 'downgrade', 'deactivate', 'migrate', 'bind', 'resume'
            )),
            version varchar(32) NOT NULL REFERENCES public.appsumo_tiers(version),
            event_ms bigint NOT NULL CHECK (event_ms > 0),
            result text NOT NULL CHECK (result IN ('applied', 'stale', 'unchanged')),
            refund boolean NOT NULL DEFAULT false CHECK (NOT refund OR event_kind='deactivate'),
            actor_id uuid CHECK (actor_id IS NULL OR event_kind IN ('bind','resume')),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE INDEX appsumo_events_license ON public.appsumo_events(license_id, recorded_at DESC)
    """)
    op.execute("""
        CREATE TABLE public.appsumo_signouts (
            buyer_digest bytea PRIMARY KEY CHECK (octet_length(buyer_digest) = 32),
            signed_out_at bigint NOT NULL CHECK (signed_out_at >= 0)
        )
    """)
    op.execute("""
        CREATE TABLE public.appsumo_logout_receipts (
            receipt bytea PRIMARY KEY CHECK (octet_length(receipt) = 32),
            expires_at timestamptz NOT NULL
        )
    """)
    op.execute("CREATE INDEX appsumo_logout_expiry ON public.appsumo_logout_receipts(expires_at)")
    op.execute("""
        CREATE TABLE public.appsumo_claims (
            ticket bytea PRIMARY KEY CHECK (octet_length(ticket) = 32),
            buyer_digest bytea NOT NULL REFERENCES public.appsumo_signouts(buyer_digest),
            signed_in_at bigint NOT NULL CHECK (signed_in_at > 0),
            fingerprint bytea NOT NULL REFERENCES public.appsumo_license_refs(fingerprint),
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            CHECK (expires_at > created_at AND expires_at <= created_at + interval '30 minutes')
        )
    """)
    op.execute("CREATE INDEX appsumo_claim_expiry ON public.appsumo_claims(expires_at)")
    op.execute("""
        CREATE TABLE public.appsumo_oauth_states (
            state_digest bytea PRIMARY KEY CHECK (octet_length(state_digest) = 32),
            browser_digest bytea NOT NULL CHECK (octet_length(browser_digest) = 32),
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            CHECK (expires_at > created_at AND expires_at <= created_at + interval '15 minutes')
        )
    """)
    op.execute("CREATE INDEX appsumo_oauth_expiry ON public.appsumo_oauth_states(expires_at)")
    for table in (
        "appsumo_tiers", "appsumo_licenses", "appsumo_license_refs",
        "appsumo_events", "appsumo_claims", "appsumo_oauth_states",
        "appsumo_signouts", "appsumo_logout_receipts",
    ):
        name = f"public.{table}"
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
        if table in {"appsumo_tiers", "appsumo_events"}:
            op.execute(f"CREATE POLICY service_read ON {name} FOR SELECT USING ({_SERVICE})")
            op.execute(f"CREATE POLICY service_add ON {name} FOR INSERT WITH CHECK ({_SERVICE})")
        else:
            op.execute(
                f"CREATE POLICY service_write ON {name} FOR ALL USING ({_SERVICE}) WITH CHECK ({_SERVICE})"
            )
    op.execute(f"CREATE POLICY tenant_read ON public.appsumo_licenses FOR SELECT USING ({_TENANT})")
    op.execute("""
        CREATE POLICY owned_tier ON public.appsumo_tiers FOR SELECT USING (
            EXISTS (SELECT 1 FROM public.appsumo_licenses l WHERE l.version = appsumo_tiers.version)
        )
    """)

    _supplier_allocations()
    _catalog_routines()
    _provider_routines()
    _redemption_routines()
    _review_routines()
    _projected_minutes()

    # The same tenant row serializes grants and new resource reservations.
    # Each campaign owns one agent configuration, including inbound campaigns.
    op.execute("""
        CREATE FUNCTION public.appsumo_enforce_limits() RETURNS trigger
        LANGUAGE plpgsql SET search_path=pg_catalog,public AS $limits$
        DECLARE
            plan text;
            terms record;
            finished text[] := ARRAY['ended','completed','failed','cancelled','canceled',
                                     'rejected','busy','no_answer'];
        BEGIN
            IF TG_OP='UPDATE' AND NEW.tenant_id=OLD.tenant_id THEN
                IF TG_TABLE_NAME='tenant_users' AND OLD.status IN ('pending','active') THEN
                    RETURN NEW;
                ELSIF TG_TABLE_NAME='campaigns' AND OLD.status <> 'deleted'
                    AND (OLD.status IN ('running','scheduled') OR NEW.status NOT IN ('running','scheduled')) THEN
                    RETURN NEW;
                ELSIF TG_TABLE_NAME='calls' AND OLD.status <> ALL(finished) THEN
                    RETURN NEW;
                END IF;
            END IF;
            IF TG_TABLE_NAME='calls' AND NEW.status = ANY(finished) THEN
                RETURN NEW;
            END IF;
            -- Serialize first activation against an insert on a previously ordinary tenant.
            SELECT t.plan_id INTO plan FROM public.tenants t WHERE t.id=NEW.tenant_id FOR KEY SHARE;
            IF NOT FOUND OR plan IS NULL OR (
                plan NOT LIKE 'appsumo-%' AND
                (plan<>'appsumo:paused' OR TG_TABLE_NAME<>'calls')
            ) THEN
                RETURN NEW;
            END IF;
            SELECT t.plan_id INTO plan FROM public.tenants t WHERE t.id=NEW.tenant_id FOR NO KEY UPDATE;
            IF plan='appsumo:paused' THEN
                RAISE EXCEPTION 'license_revoked' USING ERRCODE='23514';
            END IF;
            SELECT d.users,d.campaigns,d.agents,d.concurrent_calls INTO terms
            FROM public.appsumo_licenses l JOIN public.appsumo_tiers d ON d.version=l.version
            WHERE l.tenant_id=NEW.tenant_id AND l.state='active' AND plan='appsumo-'||l.version;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'deal_unavailable' USING ERRCODE='23514';
            END IF;
            IF TG_TABLE_NAME='tenant_users' THEN
                IF NEW.status IN ('pending','active') AND (SELECT COUNT(*) FROM public.tenant_users m
                    WHERE m.tenant_id=NEW.tenant_id AND m.id<>NEW.id AND m.status IN ('active','pending')) >= terms.users THEN
                    RAISE EXCEPTION 'deal_users' USING ERRCODE='23514';
                END IF;
            ELSIF TG_TABLE_NAME='campaigns' THEN
                IF NEW.status <> 'deleted' AND (TG_OP='INSERT' OR OLD.status='deleted' OR OLD.tenant_id<>NEW.tenant_id)
                   AND (SELECT COUNT(*) FROM public.campaigns c
                        WHERE c.tenant_id=NEW.tenant_id AND c.id<>NEW.id AND c.status <> 'deleted') >= terms.campaigns THEN
                    RAISE EXCEPTION 'deal_campaigns' USING ERRCODE='23514';
                END IF;
                IF NEW.status IN ('running','scheduled') AND (SELECT COUNT(*) FROM public.campaigns c
                    WHERE c.tenant_id=NEW.tenant_id AND c.id<>NEW.id AND c.status IN ('running','scheduled')) >= terms.agents THEN
                    RAISE EXCEPTION 'deal_agents' USING ERRCODE='23514';
                END IF;
            ELSIF TG_TABLE_NAME='calls' THEN
                -- Browser rehearsals use their own limits and no phone line.
                -- Revocation and grant checks above still apply to them.
                IF NEW.is_test THEN
                    RETURN NEW;
                END IF;
                -- Preserve existing records after a downgrade. No new dials until usage fits.
                IF (SELECT COUNT(*) FROM public.tenant_users m WHERE m.tenant_id=NEW.tenant_id
                    AND m.status IN ('active','pending')) > terms.users THEN
                    RAISE EXCEPTION 'deal_users' USING ERRCODE='23514';
                END IF;
                IF (SELECT COUNT(*) FROM public.campaigns c WHERE c.tenant_id=NEW.tenant_id
                    AND c.status <> 'deleted') > terms.campaigns THEN
                    RAISE EXCEPTION 'deal_campaigns' USING ERRCODE='23514';
                END IF;
                IF (SELECT COUNT(*) FROM public.campaigns c WHERE c.tenant_id=NEW.tenant_id
                    AND c.status IN ('running','scheduled')) > terms.agents THEN
                    RAISE EXCEPTION 'deal_agents' USING ERRCODE='23514';
                END IF;
                IF (SELECT COUNT(*) FROM public.calls c WHERE c.tenant_id=NEW.tenant_id AND c.id<>NEW.id
                    AND c.is_test IS NOT TRUE
                    AND ((c.status <> ALL(finished) AND c.ended_at IS NULL AND c.duration_seconds IS NULL)
                         OR (c.direction='inbound' AND c.billing_status IN ('reserved','held')))) >= terms.concurrent_calls THEN
                    RAISE EXCEPTION 'deal_concurrency' USING ERRCODE='23514';
                END IF;
            END IF;
            RETURN NEW;
        END
        $limits$
    """)
    for table in ("tenant_users", "campaigns", "calls"):
        op.execute(f"""
            CREATE TRIGGER appsumo_limits BEFORE INSERT OR UPDATE OF status,tenant_id
            ON public.{table} FOR EACH ROW EXECUTE FUNCTION public.appsumo_enforce_limits()
        """)


def _supplier_allocations():
    """Keep financial evidence readable only by a verified platform operator."""
    op.execute("""
        CREATE TABLE public.supplier_charge_statements (
            invoice_digest bytea PRIMARY KEY CHECK (octet_length(invoice_digest)=32),
            source_digest bytea UNIQUE NOT NULL CHECK (octet_length(source_digest)=32),
            allocation_digest bytea UNIQUE NOT NULL CHECK (octet_length(allocation_digest)=32),
            period_start timestamptz NOT NULL,
            period_end timestamptz NOT NULL CHECK (period_start<period_end AND period_end<=now()),
            total_usd numeric(22,9) NOT NULL CHECK (total_usd>0 AND total_usd<10000000000),
            unassigned_usd numeric(22,9) NOT NULL CHECK (unassigned_usd>=0 AND unassigned_usd<total_usd),
            line_count integer NOT NULL CHECK (line_count BETWEEN 1 AND 10000),
            imported_by uuid NOT NULL,
            imported_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE(invoice_digest,line_count)
        )
    """)
    op.execute("""
        CREATE TABLE public.tenant_supplier_charges (
            tenant_id uuid NOT NULL,
            call_id uuid NOT NULL,
            occurred_at timestamptz NOT NULL,
            component text NOT NULL CHECK (component IN ('stt','llm','tts','realtime','carrier')),
            amount_usd numeric(22,9) NOT NULL CHECK (amount_usd>0 AND amount_usd<10000000000),
            invoice_digest bytea NOT NULL,
            line_digest bytea NOT NULL CHECK (octet_length(line_digest)=32),
            line_count integer NOT NULL,
            ordinal integer NOT NULL CHECK (ordinal BETWEEN 1 AND line_count),
            PRIMARY KEY (invoice_digest,ordinal),
            UNIQUE (line_digest),
            FOREIGN KEY (invoice_digest,line_count)
                REFERENCES public.supplier_charge_statements(invoice_digest,line_count) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE INDEX tenant_supplier_charges_period
            ON public.tenant_supplier_charges (tenant_id,occurred_at DESC)
    """)
    op.execute(f"""
        CREATE FUNCTION public.supplier_allocation_operator() RETURNS boolean
        LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $check$
            SELECT {_SERVICE} AND EXISTS (
                SELECT 1 FROM public.user_profiles up
                 WHERE up.id=NULLIF(current_setting('app.current_user_id',TRUE),'')::uuid
                   AND up.role='platform_admin' AND up.is_active IS TRUE AND up.is_verified IS TRUE
            )
        $check$
    """)
    for table in ("supplier_charge_statements", "tenant_supplier_charges"):
        guard = "public.supplier_allocation_operator()"
        if table == "supplier_charge_statements":
            guard += " AND imported_by=NULLIF(current_setting('app.current_user_id',TRUE),'')::uuid"
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY supplier_staff_read ON public.{table}
                FOR SELECT USING (public.supplier_allocation_operator())
        """)
        op.execute(f"CREATE POLICY supplier_staff_add ON public.{table} FOR INSERT WITH CHECK ({guard})")
        op.execute(f"""
            CREATE TRIGGER supplier_charges_immutable BEFORE UPDATE OR DELETE ON public.{table}
                FOR EACH ROW EXECUTE FUNCTION public.reject_supplier_evidence_rewrite()
        """)
    op.execute("""
        CREATE FUNCTION public.check_supplier_allocation() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $check$
        DECLARE checked_rows integer;
        BEGIN
            IF NOT public.supplier_allocation_operator() OR
                NEW.imported_by IS DISTINCT FROM NULLIF(current_setting('app.current_user_id',TRUE),'')::uuid THEN
                RAISE EXCEPTION 'supplier_operator_required' USING ERRCODE='42501';
            END IF;
            IF NOT (SELECT count(*)=NEW.line_count
                    AND sum(s.amount_usd)+NEW.unassigned_usd=NEW.total_usd
                    AND min(s.occurred_at)>=NEW.period_start AND max(s.occurred_at)<NEW.period_end
                    FROM public.tenant_supplier_charges s WHERE s.invoice_digest=NEW.invoice_digest) THEN
                RAISE EXCEPTION 'supplier_amount_or_period_mismatch' USING ERRCODE='23514';
            END IF;
            PERFORM c.id FROM public.tenant_supplier_charges s
                JOIN public.calls c ON c.tenant_id=s.tenant_id AND c.id=s.call_id
                WHERE s.invoice_digest=NEW.invoice_digest AND c.is_test IS FALSE
                  AND c.started_at<=s.occurred_at AND c.ended_at>=s.occurred_at AND c.ended_at<=now()
                  AND c.status IN ('ended','completed','failed','cancelled','canceled','rejected','busy','no_answer')
                ORDER BY c.id FOR SHARE OF c;
            GET DIAGNOSTICS checked_rows = ROW_COUNT;
            IF checked_rows<>NEW.line_count THEN
                RAISE EXCEPTION 'supplier_call_unconfirmed' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END
        $check$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER supplier_statement_balanced AFTER INSERT
        ON public.supplier_charge_statements DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.check_supplier_allocation()
    """)


    _routine(
        "supplier_statement_status(bytea,bytea,bytea,bytea[])", "text",
        """
        IF NOT public.supplier_allocation_operator() THEN
            RAISE EXCEPTION 'supplier_operator_required' USING ERRCODE='42501';
        END IF;
        IF EXISTS (SELECT 1 FROM public.supplier_charge_statements
                    WHERE invoice_digest=$1 AND source_digest=$2 AND allocation_digest=$3) THEN
            RETURN 'recorded';
        END IF;
        IF EXISTS (SELECT 1 FROM public.supplier_charge_statements WHERE invoice_digest=$1 OR source_digest=$2)
           OR EXISTS (SELECT 1 FROM public.tenant_supplier_charges WHERE line_digest=ANY($4)) THEN
            RETURN 'conflict';
        END IF;
        RETURN 'new';
        """,
    )
    _routine(
        "supplier_open_statement(bytea,bytea,bytea,timestamptz,timestamptz,numeric,numeric,integer,uuid)", "void",
        """
        IF NOT public.supplier_allocation_operator()
           OR $9 IS DISTINCT FROM NULLIF(current_setting('app.current_user_id',TRUE),'')::uuid THEN
            RAISE EXCEPTION 'supplier_operator_required' USING ERRCODE='42501';
        END IF;
        INSERT INTO public.supplier_charge_statements
            (invoice_digest,source_digest,allocation_digest,period_start,period_end,total_usd,
             unassigned_usd,line_count,imported_by) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9);
        """,
    )


def _routine(signature, returns, body, *, declarations=""):
    """Only narrowly scoped provider actions can process an unbound purchase.

    Keep the ordinary role's privileges and forced policies. A tenant-scoped
    connection may not perform these actions, even when it owns the license.
    """
    op.execute(f"""
        CREATE FUNCTION public.{signature} RETURNS {returns}
        LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $operation$
        DECLARE {declarations}
        BEGIN
            IF NOT ({_SERVICE}) THEN
                RAISE EXCEPTION 'service_context_required' USING ERRCODE='42501';
            END IF;
            {body}
        END
        $operation$
    """)


def _catalog_routines():
    # A workspace may see only the terms allowed by owned_tier, and never a buyer identifier.
    op.execute("""
        CREATE FUNCTION public.appsumo_read_terms(text) RETURNS SETOF public.appsumo_tiers
        LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $terms$
            SELECT d.* FROM public.appsumo_tiers d WHERE d.version=$1
        $terms$
    """)
    _routine(
        "appsumo_offer_at(text,integer,timestamptz)", "SETOF public.appsumo_tiers",
        """RETURN QUERY SELECT d.* FROM public.appsumo_tiers d
             WHERE d.partner_plan_name=$1 AND d.tier=$2 AND d.effective_from<=$3
             ORDER BY d.effective_from DESC LIMIT 1;""",
    )
    _routine(
        "appsumo_current_offers()", "SETOF public.appsumo_tiers",
        # By plan name and tier, like appsumo_offer_at: a shared tier number must not hide a plan.
        """RETURN QUERY SELECT DISTINCT ON (d.tier,d.partner_plan_name) d.* FROM public.appsumo_tiers d
             WHERE d.effective_from<=now()
             ORDER BY d.tier,d.partner_plan_name,d.effective_from DESC,d.version;""",
    )
    _routine(
        "appsumo_publish(text,text,integer,timestamptz,integer,integer,integer,integer,integer,boolean)",
        "boolean",
        """
        INSERT INTO public.plans(id,name,price,minutes,agents,concurrent_calls,billing_model)
            VALUES('appsumo:paused','Calling paused',0,0,1,1,'prepaid') ON CONFLICT (id) DO NOTHING;
        INSERT INTO public.appsumo_tiers(
            version,partner_plan_name,tier,effective_from,minutes,agents,users,campaigns,concurrent_calls,allow_topups)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT DO NOTHING;
        IF NOT EXISTS (
            SELECT 1 FROM public.appsumo_tiers d WHERE d.version=$1 AND d.partner_plan_name=$2
              AND d.tier=$3 AND d.effective_from=$4 AND d.minutes=$5 AND d.agents=$6 AND d.users=$7
              AND d.campaigns=$8 AND d.concurrent_calls=$9 AND d.allow_topups=$10
        ) THEN
            RETURN false;
        END IF;
        INSERT INTO public.plans(id,name,price,minutes,agents,concurrent_calls,billing_model)
            VALUES('appsumo-'||$1,'AppSumo Tier '||$3::text,0,$5,$6,$9,'prepaid')
            ON CONFLICT (id) DO NOTHING;
        RETURN (SELECT count(*)=2 FROM public.plans p
            WHERE p.price=0 AND p.billing_model='prepaid' AND p.stripe_price_id IS NULL
              AND p.stripe_product_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM public.plan_price_options o WHERE o.plan_id=p.id)
              AND ((p.id='appsumo:paused' AND p.minutes=0)
                OR (p.id='appsumo-'||$1 AND p.name='AppSumo Tier '||$3::text
                    AND p.minutes=$5 AND p.agents=$6 AND p.concurrent_calls=$9)));
        """,
    )


def _provider_routines():
    _routine(
        "appsumo_seen(bytea)", "boolean",
        "RETURN EXISTS (SELECT 1 FROM public.appsumo_events e WHERE e.receipt=$1);",
    )
    _routine(
        "appsumo_record(bytea,uuid,text,text,bigint,text,boolean,uuid)", "void",
        """INSERT INTO public.appsumo_events(receipt,license_id,event_kind,version,event_ms,result,refund,actor_id)
           VALUES($1,$2,$3,$4,$5,$6,$7,$8);""",
    )
    _routine(
        "appsumo_lock_reference(bytea)",
        """TABLE(id uuid, version varchar, state text, event_ms bigint, tenant_id uuid,
                 buyer_digest bytea, retired_at timestamptz)""",
        """RETURN QUERY SELECT l.id,l.version,l.state,l.event_ms,l.tenant_id,l.buyer_digest,r.retired_at
            FROM public.appsumo_license_refs r JOIN public.appsumo_licenses l ON l.id=r.license_id
           WHERE r.fingerprint=$1 FOR UPDATE OF l,r;""",
    )
    _routine(
        "appsumo_register(text,text,timestamptz,bigint,bytea)", "uuid",
        """INSERT INTO public.appsumo_licenses(version,state,purchased_at,event_ms)
               VALUES($1,$2,$3,$4) RETURNING id INTO created;
           INSERT INTO public.appsumo_license_refs(fingerprint,license_id) VALUES($5,created);
           RETURN created;""",
        declarations="created uuid;",
    )
    _routine(
        "appsumo_transition(uuid,uuid,bytea,bytea,text,text,text,bigint)", "boolean",
        """
        IF NOT EXISTS (
            SELECT 1 FROM public.appsumo_license_refs r
            WHERE r.license_id=$1 AND r.fingerprint=$3 AND r.retired_at IS NULL
        ) OR ($3<>$4 AND EXISTS (SELECT 1 FROM public.appsumo_license_refs r WHERE r.fingerprint=$4)) THEN
            RETURN false;
        END IF;
        UPDATE public.appsumo_licenses l SET state=$6,version=$7,event_ms=$8,updated_at=clock_timestamp()
            WHERE l.id=$1 AND l.tenant_id IS NOT DISTINCT FROM $2 AND l.version=$5
              AND l.state<>'deactivated' AND l.event_ms<=$8;
        IF NOT FOUND THEN RETURN false; END IF;
        IF $3<>$4 THEN
            UPDATE public.appsumo_license_refs SET retired_at=clock_timestamp()
                WHERE license_id=$1 AND fingerprint=$3 AND retired_at IS NULL;
            IF NOT FOUND THEN RAISE EXCEPTION 'reference_changed'; END IF;
            INSERT INTO public.appsumo_license_refs(fingerprint,license_id) VALUES($4,$1);
        END IF;
        RETURN true;
        """,
    )
    _routine(
        "appsumo_bind(uuid,uuid,uuid,bytea,text)", "boolean",
        """
        UPDATE public.appsumo_licenses l
           SET tenant_id=$2,bound_by=$3,buyer_digest=$4,bound_at=now(),updated_at=now()
         WHERE l.id=$1 AND l.tenant_id IS NULL AND l.state='active' AND l.version=$5
           AND EXISTS (SELECT 1 FROM public.tenants t WHERE t.id=$2 AND t.plan_id='appsumo-'||$5)
           AND EXISTS (SELECT 1 FROM public.tenant_users m JOIN public.roles r ON r.id=m.role_id
                       WHERE m.tenant_id=$2 AND m.user_id=$3 AND m.status='active' AND r.name='tenant_admin');
        RETURN FOUND;
        """,
    )


def _redemption_routines():
    _routine(
        "appsumo_begin_signin(bytea,bytea)", "void",
        """DELETE FROM public.appsumo_oauth_states WHERE expires_at<=clock_timestamp();
           INSERT INTO public.appsumo_oauth_states(state_digest,browser_digest,expires_at)
             VALUES($1,$2,now()+interval '10 minutes');""",
    )
    _routine(
        "appsumo_take_signin(bytea,bytea)", "boolean",
        """DELETE FROM public.appsumo_oauth_states WHERE state_digest=$1 AND browser_digest=$2
             AND expires_at>clock_timestamp();
           RETURN FOUND;""",
    )
    # AppSumo signs its own times. A sign-out can arrive before any account
    # or confirmation exists. Retain the latest time, even after replay IDs expire.
    _routine(
        "appsumo_record_signout(bytea,bytea,bigint)", "boolean",
        """IF $3 IS NULL OR $3<=0 THEN RETURN false; END IF;
           DELETE FROM public.appsumo_logout_receipts WHERE expires_at<=clock_timestamp();
           INSERT INTO public.appsumo_logout_receipts(receipt,expires_at)
             VALUES($2,clock_timestamp()+interval '15 minutes') ON CONFLICT DO NOTHING;
           IF NOT FOUND THEN RETURN false; END IF;
           INSERT INTO public.appsumo_signouts AS s(buyer_digest,signed_out_at) VALUES($1,$3)
             ON CONFLICT (buyer_digest) DO UPDATE SET signed_out_at=greatest(s.signed_out_at,excluded.signed_out_at);
           RETURN true;""",
    )
    _routine(
        "appsumo_issue_claim(bytea,bytea,bytea,bigint)", "boolean",
        """IF $4 IS NULL OR $4<=0 THEN RETURN false; END IF;
           INSERT INTO public.appsumo_signouts(buyer_digest,signed_out_at) VALUES($3,0) ON CONFLICT DO NOTHING;
           DELETE FROM public.appsumo_claims WHERE expires_at<=clock_timestamp();
           INSERT INTO public.appsumo_claims(ticket,fingerprint,buyer_digest,signed_in_at,expires_at)
             SELECT $1,$2,$3,$4,now()+interval '15 minutes' FROM public.appsumo_signouts s
             WHERE s.buyer_digest=$3 AND s.signed_out_at<$4;
           RETURN FOUND;""",
    )
    _routine(
        "appsumo_preview_claim(bytea,uuid)",
        "TABLE(version varchar,expires_at timestamptz,permitted boolean)",
        """RETURN QUERY SELECT l.version,c.expires_at,l.tenant_id IS NULL OR l.tenant_id=$2
             FROM public.appsumo_claims c
             JOIN public.appsumo_signouts s ON s.buyer_digest=c.buyer_digest AND c.signed_in_at>s.signed_out_at
             JOIN public.appsumo_license_refs r ON r.fingerprint=c.fingerprint
             JOIN public.appsumo_licenses l ON l.id=r.license_id
            WHERE c.ticket=$1 AND c.expires_at>clock_timestamp() AND r.retired_at IS NULL
              AND l.state='active' AND (l.buyer_digest IS NULL OR c.buyer_digest=l.buyer_digest);""",
    )
    _routine(
        "appsumo_lock_claim(bytea)", "TABLE(fingerprint bytea,buyer_digest bytea)",
        """RETURN QUERY SELECT c.fingerprint,c.buyer_digest FROM public.appsumo_claims c
            JOIN public.appsumo_signouts s ON s.buyer_digest=c.buyer_digest AND c.signed_in_at>s.signed_out_at
            WHERE c.ticket=$1 AND c.expires_at>clock_timestamp() FOR UPDATE OF c FOR SHARE OF s;""",
    )
    _routine(
        "appsumo_take_claim(bytea)", "boolean",
        """DELETE FROM public.appsumo_claims c USING public.appsumo_signouts s
            WHERE c.ticket=$1 AND c.expires_at>clock_timestamp()
              AND s.buyer_digest=c.buyer_digest AND c.signed_in_at>s.signed_out_at;
           RETURN FOUND;""",
    )


def _review_routines():
    _routine(
        "appsumo_history(uuid,integer,integer)",
        """TABLE(event_kind text,version varchar,refund boolean,result text,
                 recorded_at timestamptz,actor_id uuid,occurred_at timestamptz)""",
        """IF $2 IS NULL OR $2 NOT BETWEEN 1 AND 26 OR $3 IS NULL OR $3 NOT BETWEEN 0 AND 10000 THEN
               RAISE EXCEPTION 'invalid_page';
           END IF;
           RETURN QUERY SELECT e.event_kind,e.version,e.refund,e.result,e.recorded_at,e.actor_id,
                  CASE WHEN e.event_kind IN ('bind','resume') THEN e.recorded_at
                       ELSE to_timestamp(e.event_ms / 1000.0) END
             FROM public.appsumo_events e JOIN public.appsumo_licenses l ON l.id=e.license_id
            WHERE l.tenant_id=$1
            ORDER BY e.recorded_at DESC,e.receipt DESC LIMIT $2 OFFSET $3;""",
    )
    _routine(
        "appsumo_find_license(bytea)",
        """TABLE(state text,replaced boolean,refunded boolean,tier integer,partner_plan_name varchar,
                 purchased_at timestamptz,tenant_id uuid,workspace varchar)""",
        """RETURN QUERY SELECT l.state,r.retired_at IS NOT NULL,
                  EXISTS (SELECT 1 FROM public.appsumo_events e WHERE e.license_id=l.id
                          AND e.result='applied' AND e.refund),
                  d.tier,d.partner_plan_name,l.purchased_at,l.tenant_id,t.business_name
             FROM public.appsumo_license_refs r
             JOIN public.appsumo_licenses l ON l.id=r.license_id
             JOIN public.appsumo_tiers d ON d.version=l.version
             LEFT JOIN public.tenants t ON t.id=l.tenant_id
            WHERE r.fingerprint=$1;""",
    )
    _routine(
        "appsumo_compare(bytea[])",
        """TABLE(fingerprint bytea,tier integer,partner_plan_name varchar,state text,
                 bound boolean,refunded boolean,projected boolean)""",
        """IF cardinality($1)>500 THEN RAISE EXCEPTION 'invalid_batch'; END IF;
           RETURN QUERY SELECT r.fingerprint,d.tier,d.partner_plan_name,l.state,l.tenant_id IS NOT NULL,
                  EXISTS (SELECT 1 FROM public.appsumo_events e WHERE e.license_id=l.id
                          AND e.result='applied' AND e.refund),
                  (l.state<>'active' OR l.tenant_id IS NULL OR
                   (t.plan_id='appsumo-'||l.version AND t.minutes_allocated=d.minutes
                    AND t.stripe_subscription_id IS NULL))
             FROM public.appsumo_license_refs r
             JOIN public.appsumo_licenses l ON l.id=r.license_id
             JOIN public.appsumo_tiers d ON d.version=l.version
             LEFT JOIN public.tenants t ON t.id=l.tenant_id
            WHERE r.retired_at IS NULL AND r.fingerprint=ANY($1);""",
    )
    _routine(
        "appsumo_license_count()", "bigint",
        "RETURN (SELECT count(*) FROM public.appsumo_licenses);",
    )


def _projected_minutes():
    # Defer until a grant, downgrade or refund has published all related rows.
    op.execute("""
        CREATE FUNCTION public.appsumo_verify_allocation() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public,pg_temp AS $allocation$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM public.tenants t
                 WHERE t.id=NEW.id AND t.plan_id LIKE 'appsumo-%'
                   AND NOT EXISTS (
                       SELECT 1 FROM public.appsumo_licenses l
                       JOIN public.appsumo_tiers d ON d.version=l.version
                       JOIN public.plans p ON p.id='appsumo-'||d.version
                       WHERE l.tenant_id=t.id AND l.state='active' AND t.plan_id=p.id
                         AND t.minutes_allocated=d.minutes AND t.allowance_anchor_at IS NOT NULL
                         AND p.minutes=d.minutes AND p.billing_model='prepaid'
                         AND t.stripe_subscription_id IS NULL
                   )
            ) THEN
                RAISE EXCEPTION 'deal_unavailable' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END
        $allocation$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER appsumo_projected_minutes
            AFTER INSERT OR UPDATE OF plan_id,minutes_allocated,allowance_anchor_at,stripe_subscription_id
            ON public.tenants DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW WHEN (NEW.plan_id LIKE 'appsumo-%')
            EXECUTE FUNCTION public.appsumo_verify_allocation()
    """)


def downgrade():
    raise RuntimeError("Keep license and usage history. Roll back code or apply a reviewed forward migration.")
