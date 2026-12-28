CREATE TABLE IF NOT EXISTS apps (
  name text PRIMARY KEY,
  mode text NOT NULL,
  paused boolean NOT NULL DEFAULT false,
  healthy boolean,
  checks jsonb NOT NULL DEFAULT '[]',
  last_healthy jsonb,
  last_healthy_at timestamptz,
  checked_at timestamptz
);
CREATE TABLE IF NOT EXISTS incidents (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  app text NOT NULL REFERENCES apps(name),
  state text NOT NULL DEFAULT 'detected',
  title text NOT NULL,
  failure jsonb NOT NULL,
  cause text,
  outcome text,
  decision jsonb,
  expires_at timestamptz,
  opened_at timestamptz NOT NULL DEFAULT now(),
  closed_at timestamptz
);
-- One open incident per app, enforced by the database.
CREATE UNIQUE INDEX IF NOT EXISTS one_open_incident ON incidents (app) WHERE closed_at IS NULL;
CREATE TABLE IF NOT EXISTS evidence (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  incident_id bigint NOT NULL REFERENCES incidents(id),
  kind text NOT NULL,
  title text NOT NULL,
  content text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS attempts (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  incident_id bigint NOT NULL REFERENCES incidents(id),
  number int NOT NULL,
  plan jsonb NOT NULL,
  description text NOT NULL,
  plan_hash text NOT NULL,
  risk text NOT NULL,
  verdict text,
  reason text,
  before jsonb,
  after jsonb,
  seconds real,
  UNIQUE (incident_id, number)
);
CREATE TABLE IF NOT EXISTS audit_log (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  app text,
  incident_id bigint,
  actor text NOT NULL,
  message text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE OR REPLACE FUNCTION refuse_audit_change() RETURNS trigger LANGUAGE plpgsql AS
  $$ BEGIN RAISE EXCEPTION 'the audit log is append only'; END $$;
CREATE OR REPLACE TRIGGER audit_append_only BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION refuse_audit_change();
CREATE EXTENSION IF NOT EXISTS vector;
-- Causes suggested by the model. Each one cites rows of the evidence table.
CREATE TABLE IF NOT EXISTS hypotheses (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  incident_id bigint NOT NULL REFERENCES incidents(id),
  service text NOT NULL,
  cause text NOT NULL,
  confidence text NOT NULL,
  evidence_ids bigint[] NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_runs (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  incident_id bigint NOT NULL REFERENCES incidents(id),
  agent text NOT NULL,
  model text NOT NULL,
  tokens int NOT NULL DEFAULT 0,
  seconds real NOT NULL,
  error text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS knowledge (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  app text NOT NULL,
  source text NOT NULL,
  version text NOT NULL,
  title text NOT NULL,
  content text NOT NULL,
  embedding vector(384) NOT NULL,
  words tsvector GENERATED ALWAYS AS (to_tsvector('english', title || ' ' || content)) STORED
);
CREATE INDEX IF NOT EXISTS knowledge_app ON knowledge (app, source);
