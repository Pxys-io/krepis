CREATE TABLE IF NOT EXISTS {slot_runs_table} (
    run_id text PRIMARY KEY,
    agent text NOT NULL,
    ops_sha text NOT NULL,
    inputs_sha256 text NOT NULL,
    image_digest text NOT NULL,
    verdict text NOT NULL,
    reason text NOT NULL,
    reused boolean NOT NULL,
    cases integer NOT NULL,
    passed integer NOT NULL,
    build_s double precision,
    run_s double precision,
    ran_at timestamptz NOT NULL,
    written_at timestamptz NOT NULL DEFAULT now(),
    runner_version text NOT NULL DEFAULT '',
    swap jsonb,
    style_misses integer NOT NULL DEFAULT 0,  -- wording misses a bench recorded without refusing (reply_check.STYLE)
    flaky integer NOT NULL DEFAULT 0          -- cases that passed only on their one rerun (slot.rerun_failed)
);

CREATE INDEX IF NOT EXISTS agent_slot_runs_agent_ran_at
    ON {slot_runs_table} (agent, ran_at);
