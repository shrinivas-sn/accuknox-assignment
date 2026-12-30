"""Baseline: the whole v1 data model (design.md, Data model), roles, row-level security
and the four SECURITY DEFINER functions.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-11-19
"""
from alembic import op
from sqlalchemy import text

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

GROUP_ROLES = ("rag_owner", "rag_app", "rag_admin", "rag_fn_auth", "rag_fn_claim", "rag_fn_reserve")

# Tables with tenant rows, and the column the tenant policy compares.
TENANT_TABLES = {
    "tenants": "id", "api_keys": "tenant_id", "idempotency_records": "tenant_id",
    "rate_counters": "tenant_id", "collections": "tenant_id", "documents": "tenant_id",
    "sources": "tenant_id", "source_pages": "tenant_id", "passages": "tenant_id", "jobs": "tenant_id",
    "usage_events": "tenant_id", "cost_reservations": "tenant_id", "deletion_ledger": "tenant_id",
    "removal_records": "tenant_id", "audit_log": "tenant_id",
}

TABLES = r"""
CREATE TABLE tenants (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name text NOT NULL UNIQUE,
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removing', 'removed')),
  cost_cap_answers_inr numeric, cost_cap_ingest_search_inr numeric,
  created_at timestamptz NOT NULL DEFAULT now(), removed_at timestamptz
);
CREATE TABLE api_keys (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  class text NOT NULL CHECK (class IN ('admin', 'tenant')),
  tenant_id uuid REFERENCES tenants(id),
  prefix text NOT NULL UNIQUE,
  hash bytea NOT NULL,
  label text, rights text[] NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(), last_used_at timestamptz,
  expires_at timestamptz, revoked_at timestamptz,
  CHECK ((class = 'admin') = (tenant_id IS NULL))
);
CREATE TABLE idempotency_records (
  key_id uuid NOT NULL, idem_key text NOT NULL, tenant_id uuid,
  request_hash bytea NOT NULL, status_code int NOT NULL, response jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
  PRIMARY KEY (key_id, idem_key)
);
CREATE TABLE rate_counters (
  key_id uuid NOT NULL, minute timestamptz NOT NULL, tenant_id uuid, count int NOT NULL DEFAULT 0,
  PRIMARY KEY (key_id, minute)
);
CREATE TABLE provider_buckets (
  bucket text PRIMARY KEY, tokens double precision NOT NULL, refilled_at timestamptz NOT NULL
);
CREATE TABLE cost_reservations (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), day date NOT NULL, share text NOT NULL,
  tenant_id uuid, amount_inr numeric NOT NULL, expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE deletion_ledger (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind text NOT NULL CHECK (kind IN ('document', 'collection', 'tenant', 'key_revoked')),
  tenant_id uuid, subject_id uuid NOT NULL, live_prefix text, backup_prefix text,
  at timestamptz NOT NULL DEFAULT now(), mirrored_at timestamptz, backup_purged_at timestamptz
);
CREATE TABLE heartbeats (name text PRIMARY KEY, last_ok_at timestamptz NOT NULL, detail jsonb NOT NULL DEFAULT '{}');
CREATE TABLE embedding_spaces (
  id serial PRIMARY KEY, provider text NOT NULL, model text NOT NULL, location text,
  dimensions int NOT NULL, task_settings jsonb NOT NULL DEFAULT '{}', vector_type text NOT NULL,
  index_name text, created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (provider, model, dimensions, task_settings)
);
CREATE TABLE collections (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  name text NOT NULL, metadata jsonb NOT NULL DEFAULT '{}',
  metadata_filter_keys text[] NOT NULL DEFAULT '{}',
  embedding_space_id int NOT NULL REFERENCES embedding_spaces(id),
  document_count int NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, name)
);
CREATE TABLE documents (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  collection_id uuid NOT NULL REFERENCES collections(id),
  kind text NOT NULL CHECK (kind IN ('file', 'web')),
  external_id text, content_sha256 bytea, mime text, size_bytes bigint,
  generation int NOT NULL DEFAULT 1, building_generation int,
  status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'ready', 'failed', 'deleting')),
  stage text, failure_code text, failure_reason text, waiting_reason text, waiting_until timestamptz,
  pages int, passage_count int NOT NULL DEFAULT 0, status_history jsonb NOT NULL DEFAULT '[]',
  storage_key text, backup_copied_at timestamptz, url text, title text,
  metadata jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX documents_same_content ON documents (collection_id, content_sha256)
  WHERE status <> 'deleting' AND content_sha256 IS NOT NULL;
CREATE UNIQUE INDEX documents_external_id ON documents (collection_id, external_id)
  WHERE status <> 'deleting' AND external_id IS NOT NULL;
CREATE INDEX documents_tenant ON documents (tenant_id, collection_id);
CREATE TABLE sources (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  collection_id uuid NOT NULL REFERENCES collections(id),
  url text NOT NULL, mode text NOT NULL CHECK (mode IN ('page', 'crawl', 'sitemap')),
  max_pages int NOT NULL, status text NOT NULL DEFAULT 'pending', counts jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE source_pages (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  source_id uuid NOT NULL REFERENCES sources(id),
  url text NOT NULL, url_hash bytea NOT NULL, depth int NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'pending', reason text, waiting_reason text, waiting_until timestamptz,
  document_id uuid REFERENCES documents(id),
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (source_id, url_hash)
);
CREATE TABLE passages (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  collection_id uuid NOT NULL REFERENCES collections(id),
  space_id int NOT NULL REFERENCES embedding_spaces(id),
  generation int NOT NULL, ordinal int NOT NULL,
  page_start int, page_end int, page_approximate boolean NOT NULL DEFAULT false,
  locator text, url text, text text NOT NULL,
  tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
  embedding {vector_type},
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX passages_tsv ON passages USING gin (tsv);
CREATE INDEX passages_document ON passages (document_id, generation);
CREATE INDEX passages_scope ON passages (tenant_id, collection_id);
CREATE TABLE jobs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants(id),
  kind text NOT NULL, subject_id uuid NOT NULL, generation int NOT NULL DEFAULT 1, part int NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
  attempts int NOT NULL DEFAULT 0, max_attempts int NOT NULL DEFAULT 10,
  lease_until timestamptz, lease_token bigint NOT NULL DEFAULT 0,
  not_before timestamptz NOT NULL DEFAULT now(), waiting_reason text,
  throttle_wait_seconds int NOT NULL DEFAULT 0, notify_seq int NOT NULL DEFAULT 0,
  last_error text, payload jsonb NOT NULL DEFAULT '{}',
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, subject_id, generation, part)
);
CREATE INDEX jobs_ready ON jobs (status, not_before);
CREATE TABLE usage_events (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES tenants(id), day date NOT NULL,
  kind text NOT NULL CHECK (kind IN ('embed', 'generate', 'rerank')), model text NOT NULL,
  input_units bigint NOT NULL DEFAULT 0, output_units bigint NOT NULL DEFAULT 0,
  estimated_inr numeric NOT NULL DEFAULT 0, estimated boolean NOT NULL DEFAULT false,
  request_id text, job_id uuid, call_id text NOT NULL UNIQUE, at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE cost_daily (
  day date NOT NULL, share text NOT NULL, tenant_id uuid, spent_inr numeric NOT NULL DEFAULT 0,
  UNIQUE NULLS NOT DISTINCT (day, share, tenant_id)
);
CREATE TABLE alerts_sent (kind text NOT NULL, day date NOT NULL, sent_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (kind, day));
CREATE TABLE removal_records (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id uuid NOT NULL,
  started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz, counts jsonb NOT NULL DEFAULT '{}'
);
CREATE TABLE audit_log (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, tenant_id uuid, actor_prefix text,
  action text NOT NULL, subject_id uuid, at timestamptz NOT NULL DEFAULT now()
);
"""

FUNCTIONS = r"""
CREATE FUNCTION auth_lookup(p_prefix text, p_hash bytea, p_minute timestamptz)
RETURNS TABLE (key_id uuid, key_class text, tenant_id uuid, key_hash bytea, rights text[],
               expires_at timestamptz, revoked_at timestamptz, tenant_status text, minute_count int)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = rag, pg_temp AS $$
#variable_conflict use_column
DECLARE k record; c int := 0;
BEGIN
  SELECT ak.id, ak.class, ak.tenant_id, ak.hash, ak.rights, ak.expires_at, ak.revoked_at, t.status AS tstatus
    INTO k FROM api_keys ak LEFT JOIN tenants t ON t.id = ak.tenant_id WHERE ak.prefix = p_prefix;
  IF NOT FOUND THEN RETURN; END IF;
  -- Only a matching key counts toward its own rate, so a known prefix cannot exhaust it.
  IF k.hash = p_hash THEN
    INSERT INTO rate_counters AS rc (key_id, minute, tenant_id, count) VALUES (k.id, p_minute, k.tenant_id, 1)
      ON CONFLICT (key_id, minute) DO UPDATE SET count = rc.count + 1 RETURNING rc.count INTO c;
    UPDATE api_keys SET last_used_at = now()
      WHERE id = k.id AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute');
  END IF;
  RETURN QUERY SELECT k.id, k.class, k.tenant_id, k.hash, k.rights, k.expires_at, k.revoked_at, k.tstatus, c;
END $$;

CREATE FUNCTION claim_next_jobs(p_n int, p_lease_seconds int, p_tenant_limit int)
RETURNS TABLE (job_id uuid, tenant_id uuid, kind text, subject_id uuid, generation int, part int,
               lease_token bigint, attempts int, max_attempts int, payload jsonb)
LANGUAGE sql SECURITY DEFINER SET search_path = rag, pg_temp AS $$
  WITH cand AS (
    SELECT j.id FROM jobs j
     WHERE (j.status = 'queued' OR (j.status = 'running' AND j.lease_until < now()))
       AND j.not_before <= now()
       AND (SELECT count(*) FROM jobs r WHERE r.tenant_id = j.tenant_id AND r.status = 'running'
              AND r.lease_until >= now()) < p_tenant_limit
     ORDER BY j.not_before, j.created_at
     LIMIT p_n FOR UPDATE SKIP LOCKED)
  UPDATE jobs SET status = 'running', lease_until = now() + make_interval(secs => p_lease_seconds),
         lease_token = jobs.lease_token + 1, attempts = jobs.attempts + 1, updated_at = now()
    FROM cand WHERE jobs.id = cand.id
  RETURNING jobs.id, jobs.tenant_id, jobs.kind, jobs.subject_id, jobs.generation, jobs.part,
            jobs.lease_token, jobs.attempts, jobs.max_attempts, jobs.payload
$$;

CREATE FUNCTION claim_job(p_job_id uuid, p_lease_seconds int, p_tenant_limit int)
RETURNS TABLE (job_id uuid, tenant_id uuid, kind text, subject_id uuid, generation int, part int,
               lease_token bigint, attempts int, max_attempts int, payload jsonb)
LANGUAGE sql SECURITY DEFINER SET search_path = rag, pg_temp AS $$
  UPDATE jobs SET status = 'running', lease_until = now() + make_interval(secs => p_lease_seconds),
         lease_token = jobs.lease_token + 1, attempts = jobs.attempts + 1, updated_at = now()
   WHERE jobs.id = p_job_id
     AND (jobs.status = 'queued' OR (jobs.status = 'running' AND jobs.lease_until < now()))
     AND jobs.not_before <= now()
     AND (SELECT count(*) FROM jobs r WHERE r.tenant_id = jobs.tenant_id AND r.status = 'running'
            AND r.lease_until >= now() AND r.id <> p_job_id) < p_tenant_limit
  RETURNING jobs.id, jobs.tenant_id, jobs.kind, jobs.subject_id, jobs.generation, jobs.part,
            jobs.lease_token, jobs.attempts, jobs.max_attempts, jobs.payload
$$;

CREATE FUNCTION reserve_cost(p_share text, p_tenant_id uuid, p_day date, p_amount numeric,
                             p_expires_at timestamptz, p_share_cap numeric, p_tenant_cap numeric)
RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = rag, pg_temp AS $$
#variable_conflict use_column
DECLARE shared numeric; mine numeric; rid uuid;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('reserve_cost:' || p_share || ':' || p_day::text));
  SELECT coalesce((SELECT spent_inr FROM cost_daily WHERE day = p_day AND share = p_share AND tenant_id IS NULL), 0)
       + coalesce((SELECT sum(amount_inr) FROM cost_reservations WHERE day = p_day AND share = p_share AND expires_at > now()), 0)
    INTO shared;
  SELECT coalesce((SELECT spent_inr FROM cost_daily WHERE day = p_day AND share = p_share AND tenant_id = p_tenant_id), 0)
       + coalesce((SELECT sum(amount_inr) FROM cost_reservations WHERE day = p_day AND share = p_share
                     AND tenant_id = p_tenant_id AND expires_at > now()), 0)
    INTO mine;
  IF shared + p_amount > p_share_cap OR mine + p_amount > p_tenant_cap THEN RETURN NULL; END IF;
  INSERT INTO cost_reservations (day, share, tenant_id, amount_inr, expires_at)
    VALUES (p_day, p_share, p_tenant_id, p_amount, p_expires_at) RETURNING id INTO rid;
  RETURN rid;
END $$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    for role in GROUP_ROLES:
        op.execute(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
                   f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$")
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    # pgvector 0.7+ has halfvec (Cloud SQL ships 0.8.5); the local pgserver wheel has 0.6.2,
    # which has not. progress.md Problems #2: use vector there, halfvec where it exists.
    has_halfvec = bind.execute(text("SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'halfvec')")).scalar()
    vector_type = "halfvec" if has_halfvec else "vector"

    op.execute("CREATE SCHEMA rag AUTHORIZATION rag_owner")
    op.execute("SET LOCAL ROLE rag_owner")
    op.execute("SET LOCAL search_path = rag, public")
    op.execute(TABLES.replace("{vector_type}", vector_type))
    op.execute(FUNCTIONS)

    op.execute("GRANT USAGE ON SCHEMA rag TO rag_app, rag_admin, rag_fn_auth, rag_fn_claim, rag_fn_reserve")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA rag TO rag_app, rag_admin")
    op.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA rag TO rag_app, rag_admin")
    op.execute("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA rag FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION auth_lookup(text, bytea, timestamptz) TO rag_fn_auth")
    op.execute("GRANT EXECUTE ON FUNCTION claim_next_jobs(int, int, int), claim_job(uuid, int, int) TO rag_fn_claim")
    op.execute("GRANT EXECUTE ON FUNCTION reserve_cost(text, uuid, date, numeric, timestamptz, numeric, numeric) "
               "TO rag_fn_reserve")

    for table, column in TENANT_TABLES.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_rows ON {table} TO rag_app "
                   f"USING ({column} = NULLIF(current_setting('app.tenant_id', true), '')::uuid) "
                   f"WITH CHECK ({column} = NULLIF(current_setting('app.tenant_id', true), '')::uuid)")
        op.execute(f"CREATE POLICY admin_rows ON {table} TO rag_admin USING (true) WITH CHECK (true)")
    op.execute("RESET ROLE")


def downgrade() -> None:
    op.execute("DROP SCHEMA rag CASCADE")
