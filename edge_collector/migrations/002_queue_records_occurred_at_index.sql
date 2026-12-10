CREATE INDEX IF NOT EXISTS ix_queue_records_occurred_at
    ON queue_records(occurred_at, record_id);
