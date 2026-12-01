"""Tables of the AI layer and the Telegram agent. None of them is read by the technical rules or the grader."""

SCHEMA = '''
CREATE TABLE IF NOT EXISTS ai_usage (
    id bigserial PRIMARY KEY,
    job_id text NOT NULL,
    provider text NOT NULL CHECK (provider IN ('ollama', 'openai')),
    model text NOT NULL,
    job text NOT NULL,
    input_tokens integer NOT NULL DEFAULT 0,
    output_tokens integer NOT NULL DEFAULT 0,
    reserved_usd numeric(12, 6) NOT NULL DEFAULT 0,
    estimated_cost numeric(12, 6),
    actual_cost numeric(12, 6),
    status text NOT NULL CHECK (status IN ('reserved', 'ok', 'failed')),
    error_code text,
    latency_ms integer,
    created_at timestamptz NOT NULL DEFAULT now(),
    settled_at timestamptz
);
CREATE INDEX IF NOT EXISTS ai_usage_provider_created_idx ON ai_usage (provider, created_at);
CREATE TABLE IF NOT EXISTS ai_jobs (
    id bigserial PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('signal_note', 'trade_note', 'plan_note')),
    ref text NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed', 'skipped')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (kind, ref)
);
CREATE INDEX IF NOT EXISTS ai_jobs_queue_idx ON ai_jobs (next_attempt_at) WHERE status = 'queued';
-- Databases created before plan notes keep the old two-kind CHECK; replace it (idempotent).
ALTER TABLE ai_jobs DROP CONSTRAINT IF EXISTS ai_jobs_kind_check;
ALTER TABLE ai_jobs ADD CONSTRAINT ai_jobs_kind_check CHECK (kind IN ('signal_note', 'trade_note', 'plan_note'));
-- Plain-language AI explanations shown on the website: 'plan' when a plan publishes (written without prices, so it
-- can be public while the plan's levels are still hidden), 'result' after it closes. Commentary only.
CREATE TABLE IF NOT EXISTS ai_notes (
    event_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('plan', 'result')),
    note text NOT NULL,
    model text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, kind)
);
CREATE TABLE IF NOT EXISTS ai_reports (
    ref text PRIMARY KEY,
    period_start bigint NOT NULL,
    period_end bigint NOT NULL,
    stats jsonb NOT NULL,
    analysis text,
    status text NOT NULL CHECK (status IN ('generating', 'queued')),
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_state (
    bot text PRIMARY KEY,
    last_update_id bigint NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS agent_updates (
    update_id bigint PRIMARY KEY,
    chat_id text,
    user_id text,
    chat_type text,
    text text,
    status text NOT NULL DEFAULT 'received'
      CHECK (status IN ('received', 'processing', 'replying', 'answered', 'ignored', 'failed', 'unknown')),
    attempts integer NOT NULL DEFAULT 0,
    route text,
    reply text,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_updates_pending_idx ON agent_updates (update_id) WHERE status = 'received';
CREATE TABLE IF NOT EXISTS agent_messages (
    id bigserial PRIMARY KEY,
    chat_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('user', 'assistant')),
    message text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_messages_chat_idx ON agent_messages (chat_id, id);
-- Gemini's reading of the chart (app.ai.chart_signal): one row per closed bar and source. 'flip' rows come from the
-- ATR Trend watcher and may have posted a 'gemini' setup (event_id); 'on_demand' rows answer the website and /analyze.
CREATE TABLE IF NOT EXISTS chart_analyses (
    id bigserial PRIMARY KEY,
    symbol text NOT NULL,
    tf text NOT NULL,
    bar_t bigint NOT NULL,
    source text NOT NULL CHECK (source IN ('flip', 'on_demand')),
    status text NOT NULL CHECK (status IN ('running', 'done', 'failed')),
    model text,
    decision text,
    result jsonb,
    event_id text,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (symbol, tf, bar_t, source)
);
CREATE INDEX IF NOT EXISTS chart_analyses_created_idx ON chart_analyses (source, created_at);
'''


def migrate(conn) -> None:
    conn.execute(SCHEMA)
