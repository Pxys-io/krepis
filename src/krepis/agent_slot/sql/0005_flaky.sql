-- Cases that passed only on their one rerun (slot.rerun_failed): a rising count means a case or the brief is noisy.
ALTER TABLE {slot_runs_table} ADD COLUMN IF NOT EXISTS flaky integer NOT NULL DEFAULT 0;
