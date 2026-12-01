"""SQL for the 20261130_0021 hourly-rollup work queue schema."""

ROLLUP_INTERVAL_INPUT_COLUMNS = (
    "id",
    "device_id",
    "raw_reading_id",
    "start_utc",
    "end_utc",
    "energy_mwh",
    "completeness",
    "energy_selection",
    "algorithm_version",
    "source_authenticated",
    "source_kind",
    "received_sample_count",
    "expected_sample_count",
    "gap_status",
    "last_received_at",
    "finalized",
)


def _enqueue_sql(row: str, hour: str, where: str = "") -> str:
    return f"""
        INSERT INTO hourly_rollup_dirty_buckets (device_id, start_utc, revision, enqueued_at)
        SELECT {row}.device_id, {hour}, 1, CURRENT_TIMESTAMP {where}
        ON CONFLICT (device_id, start_utc) DO UPDATE
        SET revision = hourly_rollup_dirty_buckets.revision + 1;
    """  # noqa: S608 - SQL is assembled only from fixed schema expressions


def sqlite_rollup_triggers() -> tuple[str, str]:
    new_hour = "substr(NEW.start_utc, 1, 13) || ':00:00.000000'"
    old_hour = "substr(OLD.start_utc, 1, 13) || ':00:00.000000'"
    new_eligible = "NEW.finalized AND NEW.energy_mwh IS NOT NULL"
    old_eligible = "OLD.finalized AND OLD.energy_mwh IS NOT NULL"
    any_change = " OR ".join(
        f"OLD.{column} IS NOT NEW.{column}" for column in ROLLUP_INTERVAL_INPUT_COLUMNS
    )
    old_bucket_changed = (
        f"WHERE {old_eligible} AND (NOT ({new_eligible}) "
        f"OR OLD.device_id IS NOT NEW.device_id OR ({old_hour}) IS NOT ({new_hour}))"
    )
    return (
        f"""
        CREATE TRIGGER IF NOT EXISTS normalized_intervals_rollup_insert
        AFTER INSERT ON normalized_intervals
        WHEN {new_eligible}
        BEGIN
            {_enqueue_sql("NEW", new_hour, "WHERE true")}
        END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS normalized_intervals_rollup_update
        AFTER UPDATE ON normalized_intervals
        WHEN {any_change}
        BEGIN
            {_enqueue_sql("OLD", old_hour, old_bucket_changed)}
            {_enqueue_sql("NEW", new_hour, f"WHERE {new_eligible}")}
        END
        """,
    )


def postgres_rollup_triggers() -> tuple[str, str]:
    new_hour = "date_trunc('hour', NEW.start_utc, 'UTC')"
    old_hour = "date_trunc('hour', OLD.start_utc, 'UTC')"
    old_columns = ", ".join(f"OLD.{column}" for column in ROLLUP_INTERVAL_INPUT_COLUMNS)
    new_columns = ", ".join(f"NEW.{column}" for column in ROLLUP_INTERVAL_INPUT_COLUMNS)
    columns = ", ".join(ROLLUP_INTERVAL_INPUT_COLUMNS)
    return (
        f"""
        CREATE FUNCTION public.pm_mark_hourly_rollup_dirty()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF ROW({old_columns}) IS NOT DISTINCT FROM ROW({new_columns}) THEN
                    RETURN NEW;
                END IF;
                IF OLD.finalized AND OLD.energy_mwh IS NOT NULL
                    AND (NOT NEW.finalized OR NEW.energy_mwh IS NULL
                        OR OLD.device_id <> NEW.device_id OR {old_hour} <> {new_hour}) THEN
                    {_enqueue_sql("OLD", old_hour)}
                END IF;
            END IF;
            IF NEW.finalized AND NEW.energy_mwh IS NOT NULL THEN
                {_enqueue_sql("NEW", new_hour)}
            END IF;
            RETURN NEW;
        END;
        $$
        """,
        f"""
        CREATE TRIGGER normalized_intervals_rollup_dirty
        AFTER INSERT OR UPDATE OF {columns} ON public.normalized_intervals
        FOR EACH ROW EXECUTE FUNCTION public.pm_mark_hourly_rollup_dirty()
        """,
    )
