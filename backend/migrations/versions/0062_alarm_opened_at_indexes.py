"""Time-leading indexes for the alarm list and history endpoints.

`GET /alarms` orders by `opened_at DESC` and `GET /alarms/history` orders by `opened_at DESC, id DESC`; both are
usually called without `integration_id`, optionally with `status`, and history may add an `opened_at` range and an
`(opened_at, id)` keyset cursor. The existing alarm indexes all lead with another column (`integration_id`,
`managed_asset_id`, `telemetry_reading_id`, `rule_id`), so those calls scanned and sorted the whole table.

  * `(opened_at, id)` serves the unfiltered list, the history time range and the keyset cursor.
  * `(status, opened_at, id)` serves the same queries filtered by status.

PostgreSQL scans a B-tree backwards for the DESC, DESC order, so ascending keys serve it without a sort. Build
concurrently to avoid write-blocking locks on a populated table (as in migration 0025).

Revision ID: 0062_alarm_opened_at_indexes
Revises: 0061_lifecycle_settings
"""

from alembic import op

revision = "0062_alarm_opened_at_indexes"
down_revision = "0061_lifecycle_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_alarm_opened_at_id", "alarm",
            ["opened_at", "id"], postgresql_concurrently=True,
        )
        op.create_index(
            "ix_alarm_status_opened_at_id", "alarm",
            ["status", "opened_at", "id"], postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_alarm_status_opened_at_id", table_name="alarm",
            postgresql_concurrently=True, if_exists=True,
        )
        op.drop_index(
            "ix_alarm_opened_at_id", table_name="alarm",
            postgresql_concurrently=True, if_exists=True,
        )
