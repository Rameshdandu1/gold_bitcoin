"""SQLite WAL audit store with an append-only M1 public-event journal."""

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from marketintel.analysis import CanonicalAnalysis, candidate_revision_id
from marketintel.btc_reports import BTCFiveMinuteReport
from marketintel.btc_telegram import TelegramDeliveryPayload, TelegramPayloadType
from marketintel.btc_ten_minute_reports import BTCTenMinuteMode, BTCTenMinuteReport
from marketintel.delta import OrderBookAssembler
from marketintel.models import (
    AnalystAssessment,
    Candidate,
    CandidateLifecycleEvent,
    Candle,
    ConsensusResult,
    EngineDescriptor,
    FeatureSnapshot,
    RawMarketEvent,
)
from marketintel.review import ConsensusDecisionV2, ProviderResult


class Store:
    def __init__(self, database_path: Path | str):
        self.path = Path(database_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _init(self) -> None:
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS candidates (
                    candidate_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    horizon_minutes INTEGER NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS candidates_asset_horizon_time
                    ON candidates (asset, horizon_minutes, created_at, candidate_id);
                CREATE TABLE IF NOT EXISTS candidate_revisions (
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    observed_at_utc TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (candidate_id, snapshot_id)
                );
                CREATE TRIGGER IF NOT EXISTS candidate_revisions_no_update
                    BEFORE UPDATE ON candidate_revisions
                    BEGIN SELECT RAISE(ABORT, 'candidate_revisions is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS candidate_revisions_no_delete
                    BEFORE DELETE ON candidate_revisions
                    BEGIN SELECT RAISE(ABORT, 'candidate_revisions is append-only'); END;
                CREATE TABLE IF NOT EXISTS feature_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    observed_at_utc TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS feature_snapshots_engine_symbol_time
                    ON feature_snapshots (engine, symbol, observed_at_utc, snapshot_id);
                CREATE TRIGGER IF NOT EXISTS feature_snapshots_no_update
                    BEFORE UPDATE ON feature_snapshots
                    BEGIN SELECT RAISE(ABORT, 'feature_snapshots is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS feature_snapshots_no_delete
                    BEFORE DELETE ON feature_snapshots
                    BEGIN SELECT RAISE(ABORT, 'feature_snapshots is append-only'); END;
                CREATE TABLE IF NOT EXISTS candidate_lifecycle_events (
                    event_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    occurred_at_utc TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS candidate_lifecycle_by_candidate_time
                    ON candidate_lifecycle_events (candidate_id, occurred_at_utc, event_id);
                CREATE TRIGGER IF NOT EXISTS candidate_lifecycle_no_update
                    BEFORE UPDATE ON candidate_lifecycle_events
                    BEGIN SELECT RAISE(ABORT, 'candidate_lifecycle_events is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS candidate_lifecycle_no_delete
                    BEFORE DELETE ON candidate_lifecycle_events
                    BEGIN SELECT RAISE(ABORT, 'candidate_lifecycle_events is append-only'); END;
                CREATE TABLE IF NOT EXISTS decisions (
                    candidate_id TEXT PRIMARY KEY,
                    evaluated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS analyst_assessments (
                    candidate_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model_id TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (candidate_id, provider)
                );
                CREATE TABLE IF NOT EXISTS ai_usage (
                    day_utc TEXT PRIMARY KEY,
                    reserved_calls INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS service_status (
                    service TEXT PRIMARY KEY,
                    updated_at TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS source_health (
                    source TEXT PRIMARY KEY,
                    transition_at_utc TEXT NOT NULL,
                    heartbeat_at_utc TEXT NOT NULL,
                    last_success_at_utc TEXT,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS candidate_price_watermarks (
                    candidate_id TEXT PRIMARY KEY,
                    received_at_utc TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rest_candle_observations (
                    observation_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    resolution TEXT NOT NULL,
                    request_start_utc TEXT NOT NULL,
                    request_end_utc TEXT NOT NULL,
                    response_available_at_utc TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS rest_candle_observations_no_update
                    BEFORE UPDATE ON rest_candle_observations
                    BEGIN SELECT RAISE(ABORT, 'rest_candle_observations is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS rest_candle_observations_no_delete
                    BEFORE DELETE ON rest_candle_observations
                    BEGIN SELECT RAISE(ABORT, 'rest_candle_observations is append-only'); END;
                CREATE TABLE IF NOT EXISTS book_checkpoints (
                    symbol TEXT PRIMARY KEY,
                    updated_at_utc TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS raw_market_events (
                    event_id TEXT PRIMARY KEY,
                    partition_day_utc TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    venue TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    event_time_utc TEXT NOT NULL,
                    received_at_utc TEXT NOT NULL,
                    publish_time_utc TEXT,
                    sequence INTEGER,
                    checksum INTEGER,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS raw_events_partition_symbol_channel_time
                    ON raw_market_events (
                        partition_day_utc, symbol, channel, event_time_utc, event_id
                    );
                CREATE INDEX IF NOT EXISTS raw_events_symbol_channel_time
                    ON raw_market_events (symbol, channel, event_time_utc, event_id);
                CREATE TRIGGER IF NOT EXISTS raw_market_events_no_update
                    BEFORE UPDATE ON raw_market_events
                    BEGIN SELECT RAISE(ABORT, 'raw_market_events is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS raw_market_events_no_delete
                    BEFORE DELETE ON raw_market_events
                    BEGIN SELECT RAISE(ABORT, 'raw_market_events is append-only'); END;
                CREATE TABLE IF NOT EXISTS source_status_events (
                    event_id TEXT PRIMARY KEY,
                    occurred_at_utc TEXT NOT NULL,
                    source TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS source_status_time
                    ON source_status_events (source, occurred_at_utc);
                CREATE TRIGGER IF NOT EXISTS source_status_events_no_update
                    BEFORE UPDATE ON source_status_events
                    BEGIN SELECT RAISE(ABORT, 'source_status_events is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS source_status_events_no_delete
                    BEFORE DELETE ON source_status_events
                    BEGIN SELECT RAISE(ABORT, 'source_status_events is append-only'); END;
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    migration_id TEXT PRIMARY KEY,
                    applied_at_utc TEXT NOT NULL
                );
            """)
            self._apply_phase3_migration(conn)
            self._apply_phase4_integration_migration(conn)
            self._apply_phase5_operational_migration(conn)
            self._apply_phase6_evidence_migration(conn)
            self._apply_operator_observability_migration(conn)
            self._apply_btc_five_minute_report_migration(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS btc_alert_control ("
                "id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, "
                "changed_at TEXT, revision INTEGER NOT NULL)"
            )
            conn.execute("INSERT OR IGNORE INTO btc_alert_control VALUES (1,1,NULL,0)")
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations VALUES (?,?)",
                ("0009_btc_alert_control", datetime.now(UTC).isoformat()),
            )
            self._apply_btc_readable_telegram_migration(conn)
            self._apply_btc_ten_minute_report_migration(conn)
            self._retire_multipart_ten_minute_deliveries(conn)
            self._backfill_candidate_revision_identities(conn)

    def _apply_phase3_migration(self, conn: sqlite3.Connection) -> None:
        migration_id = "0003_phase3_review_pipeline"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        conn.executescript("""
            CREATE TABLE analysis_envelopes (
                digest TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                revision_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                schema_version TEXT NOT NULL,
                canonical_bytes BLOB NOT NULL,
                created_at_utc TEXT NOT NULL
            );
            CREATE UNIQUE INDEX analysis_envelope_identity
                ON analysis_envelopes (candidate_id, revision_id, digest);
            CREATE TRIGGER analysis_envelopes_no_update
                BEFORE UPDATE ON analysis_envelopes
                BEGIN SELECT RAISE(ABORT, 'analysis_envelopes is append-only'); END;
            CREATE TRIGGER analysis_envelopes_no_delete
                BEFORE DELETE ON analysis_envelopes
                BEGIN SELECT RAISE(ABORT, 'analysis_envelopes is append-only'); END;
            CREATE TABLE candidate_revision_identities (
                revision_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                payload TEXT NOT NULL,
                UNIQUE(candidate_id, snapshot_id)
            );
            CREATE TABLE active_candidate_revisions (
                candidate_id TEXT PRIMARY KEY,
                revision_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                generation INTEGER NOT NULL
            );
            CREATE TABLE review_runs (
                run_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                revision_id TEXT NOT NULL,
                envelope_digest TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                schema_version TEXT NOT NULL,
                risk_policy_version TEXT NOT NULL,
                provider_config_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at_utc TEXT NOT NULL,
                deadline_at_utc TEXT NOT NULL,
                UNIQUE(revision_id, envelope_digest, prompt_version, provider_config_json)
            );
            CREATE TABLE review_jobs (
                job_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                available_at_utc TEXT NOT NULL,
                lease_owner TEXT,
                lease_expires_at_utc TEXT,
                lease_generation INTEGER NOT NULL DEFAULT 0,
                dispatch_id TEXT,
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            );
            CREATE INDEX review_jobs_claimable
                ON review_jobs(status, available_at_utc, lease_expires_at_utc);
            CREATE TABLE provider_attempts_v2 (
                attempt_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                attempt_number INTEGER NOT NULL,
                lease_generation INTEGER NOT NULL,
                dispatch_id TEXT NOT NULL UNIQUE,
                requested_model TEXT NOT NULL,
                returned_model TEXT,
                status TEXT NOT NULL,
                started_at_utc TEXT NOT NULL,
                completed_at_utc TEXT,
                request_id TEXT,
                response_id TEXT,
                finish_reason TEXT,
                input_tokens INTEGER,
                output_tokens INTEGER,
                estimated_cost_microusd INTEGER,
                actual_cost_microusd INTEGER,
                failure_code TEXT,
                assessment_json TEXT,
                metadata_json TEXT NOT NULL,
                UNIQUE(run_id, provider, attempt_number)
            );
            CREATE TRIGGER provider_attempts_v2_no_update
                BEFORE UPDATE ON provider_attempts_v2
                BEGIN SELECT RAISE(ABORT, 'provider_attempts_v2 is append-only'); END;
            CREATE TRIGGER provider_attempts_v2_no_delete
                BEFORE DELETE ON provider_attempts_v2
                BEGIN SELECT RAISE(ABORT, 'provider_attempts_v2 is append-only'); END;
            CREATE TABLE consensus_decisions_v2 (
                decision_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL UNIQUE,
                candidate_id TEXT NOT NULL,
                revision_id TEXT NOT NULL,
                envelope_digest TEXT NOT NULL,
                status TEXT NOT NULL,
                decided_at_utc TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE TRIGGER consensus_decisions_v2_no_update
                BEFORE UPDATE ON consensus_decisions_v2
                BEGIN SELECT RAISE(ABORT, 'consensus_decisions_v2 is append-only'); END;
            CREATE TRIGGER consensus_decisions_v2_no_delete
                BEFORE DELETE ON consensus_decisions_v2
                BEGIN SELECT RAISE(ABORT, 'consensus_decisions_v2 is append-only'); END;
            CREATE TABLE budget_ledger (
                reservation_id TEXT PRIMARY KEY,
                day_utc TEXT NOT NULL,
                run_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                attempt_number INTEGER NOT NULL,
                reserved_calls INTEGER NOT NULL,
                reserved_input_tokens INTEGER NOT NULL,
                reserved_output_tokens INTEGER NOT NULL,
                reserved_cost_microusd INTEGER NOT NULL,
                actual_input_tokens INTEGER,
                actual_output_tokens INTEGER,
                actual_cost_microusd INTEGER,
                status TEXT NOT NULL,
                created_at_utc TEXT NOT NULL,
                reconciled_at_utc TEXT,
                UNIQUE(run_id, provider, attempt_number)
            );
            CREATE TRIGGER budget_ledger_no_delete
                BEFORE DELETE ON budget_ledger
                BEGIN SELECT RAISE(ABORT, 'budget_ledger is audit history'); END;
            CREATE TABLE notification_outbox (
                outbox_id TEXT PRIMARY KEY,
                decision_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                revision_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                destination_id TEXT NOT NULL,
                delivery_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                available_at_utc TEXT NOT NULL,
                lease_owner TEXT,
                lease_expires_at_utc TEXT,
                lease_generation INTEGER NOT NULL DEFAULT 0,
                receipt_id TEXT,
                last_error TEXT,
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _backfill_candidate_revision_identities(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT candidate_id, snapshot_id, observed_at_utc, payload "
            "FROM candidate_revisions ORDER BY observed_at_utc"
        ).fetchall()
        for candidate_id_value, snapshot_id, observed_at, payload in rows:
            candidate = Candidate.model_validate_json(payload)
            revision_id = candidate_revision_id(candidate)
            conn.execute(
                "INSERT OR IGNORE INTO candidate_revision_identities VALUES (?, ?, ?, ?, ?)",
                (revision_id, candidate_id_value, snapshot_id, observed_at, payload),
            )
            active = conn.execute(
                "SELECT observed_at_utc FROM active_candidate_revisions WHERE candidate_id=?",
                (candidate_id_value,),
            ).fetchone()
            if active is None:
                conn.execute(
                    "INSERT INTO active_candidate_revisions VALUES (?, ?, ?, ?, 1)",
                    (candidate_id_value, revision_id, snapshot_id, observed_at),
                )
            elif observed_at > active[0]:
                conn.execute(
                    "UPDATE active_candidate_revisions SET revision_id=?, snapshot_id=?, "
                    "observed_at_utc=?, generation=generation+1 WHERE candidate_id=?",
                    (revision_id, snapshot_id, observed_at, candidate_id_value),
                )

    def _apply_phase4_integration_migration(self, conn: sqlite3.Connection) -> None:
        migration_id = "0004_phase4_integration_corrections"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        conn.executescript("""
            CREATE TABLE candidate_material_proposals (
                candidate_id TEXT PRIMARY KEY,
                policy_version TEXT NOT NULL,
                material_digest TEXT NOT NULL,
                revision_id TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _apply_phase5_operational_migration(self, conn: sqlite3.Connection) -> None:
        migration_id = "0005_phase5_operational_fencing"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        conn.executescript("""
            CREATE TABLE notification_dispatch_authorizations (
                outbox_id TEXT NOT NULL,
                lease_generation INTEGER NOT NULL,
                evidence_token TEXT NOT NULL,
                revision_id TEXT NOT NULL,
                lifecycle_event_id TEXT NOT NULL,
                authorized_at_utc TEXT NOT NULL,
                PRIMARY KEY (outbox_id, lease_generation)
            );
            CREATE TRIGGER notification_dispatch_authorizations_no_update
                BEFORE UPDATE ON notification_dispatch_authorizations
                BEGIN SELECT RAISE(ABORT, 'dispatch authorizations are append-only'); END;
            CREATE TRIGGER notification_dispatch_authorizations_no_delete
                BEFORE DELETE ON notification_dispatch_authorizations
                BEGIN SELECT RAISE(ABORT, 'dispatch authorizations are append-only'); END;
            CREATE TABLE review_dispositions (
                disposition_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                code TEXT NOT NULL,
                occurred_at_utc TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE TRIGGER review_dispositions_no_update
                BEFORE UPDATE ON review_dispositions
                BEGIN SELECT RAISE(ABORT, 'review dispositions are append-only'); END;
            CREATE TRIGGER review_dispositions_no_delete
                BEFORE DELETE ON review_dispositions
                BEGIN SELECT RAISE(ABORT, 'review dispositions are append-only'); END;
        """)
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _apply_phase6_evidence_migration(self, conn: sqlite3.Connection) -> None:
        migration_id = "0006_phase6_evidence_integrity"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(notification_dispatch_authorizations)")
        }
        if "evidence_valid_until_utc" not in columns:
            conn.execute(
                "ALTER TABLE notification_dispatch_authorizations "
                "ADD COLUMN evidence_valid_until_utc TEXT"
            )
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _apply_operator_observability_migration(self, conn: sqlite3.Connection) -> None:
        """Add the lookup used by authenticated live candle queries."""
        migration_id = "0007_operator_observability"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        conn.execute(
            "CREATE INDEX IF NOT EXISTS rest_candle_observations_symbol_resolution_available "
            "ON rest_candle_observations "
            "(symbol, resolution, response_available_at_utc DESC, observation_id DESC)"
        )
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _apply_btc_five_minute_report_migration(self, conn: sqlite3.Connection) -> None:
        """Immutable reports plus a separately mutable, durable multipart outbox."""
        migration_id = "0008_btc_five_minute_reports"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        conn.executescript("""
            CREATE TABLE btc_five_minute_reports (
                report_id TEXT PRIMARY KEY,
                asset TEXT NOT NULL CHECK (asset='BTC'),
                symbol TEXT NOT NULL,
                cadence_minutes INTEGER NOT NULL CHECK (cadence_minutes=5),
                scheduled_close_utc TEXT NOT NULL,
                mode TEXT NOT NULL,
                revision TEXT,
                status TEXT NOT NULL,
                generated_at_utc TEXT NOT NULL,
                evidence_digest TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE UNIQUE INDEX btc_report_mode_slot_revision
                ON btc_five_minute_reports (
                    asset, cadence_minutes, scheduled_close_utc, mode, COALESCE(revision, '')
                );
            CREATE UNIQUE INDEX btc_report_one_original_live_slot
                ON btc_five_minute_reports (asset, cadence_minutes, scheduled_close_utc)
                WHERE mode='ORIGINAL_LIVE';
            CREATE INDEX btc_report_history
                ON btc_five_minute_reports (scheduled_close_utc DESC, report_id DESC);
            CREATE TRIGGER btc_reports_no_update
                BEFORE UPDATE ON btc_five_minute_reports
                BEGIN SELECT RAISE(ABORT, 'btc_five_minute_reports is append-only'); END;

            CREATE TABLE btc_report_schedule_slots (
                scheduled_close_utc TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                detail TEXT NOT NULL,
                report_id TEXT
            );
            CREATE TABLE btc_context_observations (
                observation_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                venue TEXT NOT NULL,
                instrument TEXT NOT NULL,
                metric TEXT NOT NULL,
                effective_at_utc TEXT NOT NULL,
                observed_at_utc TEXT,
                received_at_utc TEXT NOT NULL,
                freshness TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX btc_context_point_in_time
                ON btc_context_observations (
                    source, metric, received_at_utc DESC, effective_at_utc DESC
                );
            CREATE TRIGGER btc_context_no_update
                BEFORE UPDATE ON btc_context_observations
                BEGIN SELECT RAISE(ABORT, 'btc_context_observations is append-only'); END;
            CREATE TRIGGER btc_context_no_delete
                BEFORE DELETE ON btc_context_observations
                BEGIN SELECT RAISE(ABORT, 'btc_context_observations is append-only'); END;
            CREATE TRIGGER btc_reports_no_delete
                BEFORE DELETE ON btc_five_minute_reports
                BEGIN SELECT RAISE(ABORT, 'btc_five_minute_reports is append-only'); END;

            CREATE TABLE btc_report_deliveries (
                delivery_id TEXT PRIMARY KEY,
                report_id TEXT NOT NULL UNIQUE REFERENCES btc_five_minute_reports(report_id),
                destination_id TEXT NOT NULL,
                status TEXT NOT NULL,
                total_parts INTEGER NOT NULL,
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL,
                last_error TEXT
            );
            CREATE TABLE btc_report_delivery_parts (
                delivery_id TEXT NOT NULL REFERENCES btc_report_deliveries(delivery_id),
                part_index INTEGER NOT NULL,
                text_digest TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at_utc TEXT,
                lease_owner TEXT,
                lease_expires_at_utc TEXT,
                receipt_id TEXT,
                last_error TEXT,
                updated_at_utc TEXT NOT NULL,
                PRIMARY KEY (delivery_id, part_index)
            );
            CREATE INDEX btc_report_delivery_claim
                ON btc_report_delivery_parts (status, retry_at_utc, lease_expires_at_utc);
        """)
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _apply_btc_readable_telegram_migration(self, conn: sqlite3.Connection) -> None:
        """Version immutable Telegram payloads while retaining legacy queued text."""
        migration_id = "0010_btc_readable_telegram_delivery"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        conn.executescript("""
            ALTER TABLE btc_report_delivery_parts
                ADD COLUMN format_version TEXT NOT NULL DEFAULT 'btc-telegram-plain-v1';
            ALTER TABLE btc_report_delivery_parts
                ADD COLUMN payload_type TEXT NOT NULL DEFAULT 'PLAIN_TEXT_V1';
        """)
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _apply_btc_ten_minute_report_migration(self, conn: sqlite3.Connection) -> None:
        """Separate immutable ten-minute reports, status, delivery and opt-in control."""
        migration_id = "0011_btc_ten_minute_bias_reports"
        if conn.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone():
            return
        conn.executescript("""
            CREATE TABLE btc_ten_minute_reports (
                report_id TEXT PRIMARY KEY,
                asset TEXT NOT NULL CHECK (asset='BTC'),
                symbol TEXT NOT NULL,
                cadence_minutes INTEGER NOT NULL CHECK (cadence_minutes=10),
                scheduled_close_utc TEXT NOT NULL,
                mode TEXT NOT NULL,
                revision TEXT,
                status TEXT NOT NULL,
                generated_at_utc TEXT NOT NULL,
                evidence_digest TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE UNIQUE INDEX btc_ten_report_mode_slot_revision
                ON btc_ten_minute_reports (
                    asset, cadence_minutes, scheduled_close_utc, mode, COALESCE(revision, '')
                );
            CREATE UNIQUE INDEX btc_ten_report_one_original_live_slot
                ON btc_ten_minute_reports (asset, cadence_minutes, scheduled_close_utc)
                WHERE mode='ORIGINAL_LIVE';
            CREATE INDEX btc_ten_report_history
                ON btc_ten_minute_reports (scheduled_close_utc DESC, report_id DESC);
            CREATE TRIGGER btc_ten_reports_no_update
                BEFORE UPDATE ON btc_ten_minute_reports
                BEGIN SELECT RAISE(ABORT, 'btc_ten_minute_reports is append-only'); END;
            CREATE TRIGGER btc_ten_reports_no_delete
                BEFORE DELETE ON btc_ten_minute_reports
                BEGIN SELECT RAISE(ABORT, 'btc_ten_minute_reports is append-only'); END;

            CREATE TABLE btc_ten_minute_schedule_slots (
                scheduled_close_utc TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                observed_at_utc TEXT NOT NULL,
                detail TEXT NOT NULL,
                report_id TEXT
            );
            CREATE TABLE btc_ten_minute_deliveries (
                delivery_id TEXT PRIMARY KEY,
                report_id TEXT NOT NULL UNIQUE REFERENCES btc_ten_minute_reports(report_id),
                destination_id TEXT NOT NULL,
                status TEXT NOT NULL,
                total_parts INTEGER NOT NULL,
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL,
                last_error TEXT
            );
            CREATE TABLE btc_ten_minute_delivery_parts (
                delivery_id TEXT NOT NULL REFERENCES btc_ten_minute_deliveries(delivery_id),
                part_index INTEGER NOT NULL,
                text_digest TEXT NOT NULL,
                text TEXT NOT NULL,
                format_version TEXT NOT NULL,
                payload_type TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at_utc TEXT,
                lease_owner TEXT,
                lease_expires_at_utc TEXT,
                receipt_id TEXT,
                last_error TEXT,
                updated_at_utc TEXT NOT NULL,
                PRIMARY KEY (delivery_id, part_index)
            );
            CREATE INDEX btc_ten_minute_delivery_claim
                ON btc_ten_minute_delivery_parts (status, retry_at_utc, lease_expires_at_utc);
            CREATE TABLE btc_ten_minute_alert_control (
                id INTEGER PRIMARY KEY CHECK(id=1),
                enabled INTEGER NOT NULL,
                changed_at TEXT,
                revision INTEGER NOT NULL
            );
            INSERT INTO btc_ten_minute_alert_control VALUES (1,0,NULL,0);
            CREATE TABLE btc_ten_minute_narration_claims (
                report_id TEXT PRIMARY KEY,
                scheduled_close_utc TEXT NOT NULL UNIQUE,
                evidence_digest TEXT NOT NULL,
                request_digest TEXT NOT NULL,
                state TEXT NOT NULL,
                owner TEXT NOT NULL,
                claimed_at_utc TEXT NOT NULL,
                deadline_utc TEXT NOT NULL,
                completed_at_utc TEXT,
                provider TEXT NOT NULL,
                requested_model TEXT NOT NULL,
                returned_model TEXT,
                response_id TEXT,
                input_tokens INTEGER,
                output_tokens INTEGER,
                actual_cost_microusd INTEGER,
                failure_code TEXT
            );
        """)
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            (migration_id, datetime.now(UTC).isoformat()),
        )

    def _retire_multipart_ten_minute_deliveries(self, conn: sqlite3.Connection) -> None:
        """Retire unsent legacy fragments while preserving acknowledgments and live leases."""
        migration = "0012_btc_ten_minute_single_telegram"
        stamp = datetime.now(UTC).isoformat()
        if not conn.execute(
            "INSERT OR IGNORE INTO schema_migrations VALUES (?, ?)", (migration, stamp)
        ).rowcount:
            return
        reason = "Retired unsent multipart fragment on single-message upgrade"
        conn.execute(
            "UPDATE btc_ten_minute_delivery_parts SET status='SUPPRESSED', "
            "updated_at_utc=?, last_error=? WHERE status IN ('PENDING','RETRY') "
            "AND format_version='btc-10m-plain-v1' AND delivery_id IN "
            "(SELECT delivery_id FROM btc_ten_minute_deliveries WHERE total_parts>1)",
            (stamp, reason),
        )
        conn.execute(
            "UPDATE btc_ten_minute_deliveries SET status='SUPPRESSED', "
            "updated_at_utc=?, last_error=? WHERE status IN ('PENDING','RETRY') "
            "AND delivery_id IN (SELECT delivery_id FROM btc_ten_minute_delivery_parts "
            "WHERE status='SUPPRESSED' AND last_error=?)",
            (stamp, reason, reason),
        )

    def append_raw_event(self, event: RawMarketEvent) -> bool:
        """Persist once by deterministic event ID; duplicate delivery is harmless."""
        with self._conn() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO raw_market_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.event_time_utc.astimezone(UTC).date().isoformat(),
                    event.schema_version,
                    event.venue,
                    event.symbol,
                    event.channel,
                    event.event_time_utc.astimezone(UTC).isoformat(),
                    event.received_at_utc.astimezone(UTC).isoformat(),
                    event.publish_time_utc.astimezone(UTC).isoformat()
                    if event.publish_time_utc
                    else None,
                    event.sequence,
                    event.checksum,
                    json.dumps(event.payload, sort_keys=True, separators=(",", ":")),
                ),
            )
            return cursor.rowcount == 1

    def append_raw_events(self, events: list[RawMarketEvent]) -> int:
        """Batch append journal fixtures/imports in one transaction; duplicates remain harmless."""
        inserted = 0
        with self._conn() as conn:
            for event in events:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO raw_market_events "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        event.event_id,
                        event.event_time_utc.astimezone(UTC).date().isoformat(),
                        event.schema_version,
                        event.venue,
                        event.symbol,
                        event.channel,
                        event.event_time_utc.astimezone(UTC).isoformat(),
                        event.received_at_utc.astimezone(UTC).isoformat(),
                        event.publish_time_utc.astimezone(UTC).isoformat()
                        if event.publish_time_utc
                        else None,
                        event.sequence,
                        event.checksum,
                        json.dumps(event.payload, sort_keys=True, separators=(",", ":")),
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def raw_events(
        self,
        *,
        symbol: str | None = None,
        channels: tuple[str, ...] | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        received_start: datetime | None = None,
        received_end: datetime | None = None,
        limit: int | None = None,
    ) -> list[RawMarketEvent]:
        clauses: list[str] = []
        parameters: list[object] = []
        if symbol is not None:
            clauses.append("symbol=?")
            parameters.append(symbol)
        if channels:
            placeholders = ",".join("?" for _ in channels)
            clauses.append(f"channel IN ({placeholders})")
            parameters.extend(channels)
        if start is not None:
            if start.tzinfo is None or start.utcoffset() is None:
                raise ValueError("start must be timezone aware")
            clauses.append("event_time_utc>=?")
            parameters.append(start.astimezone(UTC).isoformat())
        if end is not None:
            if end.tzinfo is None or end.utcoffset() is None:
                raise ValueError("end must be timezone aware")
            clauses.append("event_time_utc<?")
            parameters.append(end.astimezone(UTC).isoformat())
        if received_start is not None:
            if received_start.tzinfo is None or received_start.utcoffset() is None:
                raise ValueError("received_start must be timezone aware")
            clauses.append("received_at_utc>=?")
            parameters.append(received_start.astimezone(UTC).isoformat())
        if received_end is not None:
            if received_end.tzinfo is None or received_end.utcoffset() is None:
                raise ValueError("received_end must be timezone aware")
            clauses.append("received_at_utc<=?")
            parameters.append(received_end.astimezone(UTC).isoformat())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive")
        order = (
            "ORDER BY event_time_utc DESC, received_at_utc DESC, event_id DESC LIMIT ?"
            if limit is not None
            else "ORDER BY event_time_utc, COALESCE(sequence, -1), event_id"
        )
        if limit is not None:
            parameters.append(min(limit, 100_000))
        query = (
            "SELECT event_id, schema_version, venue, symbol, channel, event_time_utc, "
            "received_at_utc, publish_time_utc, sequence, checksum, payload "
            f"FROM raw_market_events{where} {order}"
        )
        with self._conn() as conn:
            rows = conn.execute(query, parameters).fetchall()
        return [
            RawMarketEvent(
                event_id=row[0],
                schema_version=row[1],
                venue=row[2],
                symbol=row[3],
                channel=row[4],
                event_time_utc=datetime.fromisoformat(row[5]),
                received_at_utc=datetime.fromisoformat(row[6]),
                publish_time_utc=datetime.fromisoformat(row[7]) if row[7] else None,
                sequence=row[8],
                checksum=row[9],
                payload=json.loads(row[10]),
            )
            for row in rows
        ]

    def book_replay_events(
        self,
        *,
        symbol: str,
        through: datetime,
        event_through: datetime | None = None,
    ) -> list[RawMarketEvent]:
        """Load a replay bounded independently by exchange-event and receipt clocks."""
        if through.tzinfo is None or through.utcoffset() is None:
            raise ValueError("through must be timezone aware")
        event_cutoff = event_through or through
        if event_cutoff.tzinfo is None or event_cutoff.utcoffset() is None:
            raise ValueError("event_through must be timezone aware")
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT received_at_utc FROM raw_market_events
                WHERE symbol=? AND channel='ob_updates' AND received_at_utc<=?
                  AND event_time_utc<=?
                  AND json_extract(payload, '$.action')='snapshot'
                ORDER BY received_at_utc DESC, event_id DESC LIMIT 1
                """,
                (
                    symbol,
                    through.astimezone(UTC).isoformat(),
                    event_cutoff.astimezone(UTC).isoformat(),
                ),
            ).fetchone()
        if row is None:
            return []
        return self.raw_events(
            symbol=symbol,
            channels=("ob_updates",),
            end=event_cutoff + timedelta(microseconds=1),
            received_start=datetime.fromisoformat(row[0]),
            received_end=through,
        )

    def save_book_checkpoint(self, book: OrderBookAssembler) -> None:
        """Materialize current state; immutable raw events remain authoritative."""
        payload = {
            "symbol": book.symbol,
            "max_age_seconds": book.max_age_seconds,
            "asks": list(book.asks.values()),
            "bids": list(book.bids.values()),
            "last_sequence": book.last_sequence,
            "last_event_time_utc": (
                book.last_event_time_utc.astimezone(UTC).isoformat()
                if book.last_event_time_utc is not None
                else None
            ),
            "last_received_at_utc": (
                book.last_received_at_utc.astimezone(UTC).isoformat()
                if book.last_received_at_utc is not None
                else None
            ),
            "valid": book.valid,
            "reason": book.reason,
        }
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO book_checkpoints VALUES (?, ?, ?)",
                (
                    book.symbol,
                    datetime.now(UTC).isoformat(),
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                ),
            )

    def book_checkpoint(self, symbol: str) -> OrderBookAssembler | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM book_checkpoints WHERE symbol=?", (symbol,)
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row[0])
        book = OrderBookAssembler(symbol, max_age_seconds=float(payload["max_age_seconds"]))
        book.asks = {Decimal(price): (str(price), str(size)) for price, size in payload["asks"]}
        book.bids = {Decimal(price): (str(price), str(size)) for price, size in payload["bids"]}
        book.last_sequence = payload["last_sequence"]
        book.last_event_time_utc = (
            datetime.fromisoformat(payload["last_event_time_utc"])
            if payload["last_event_time_utc"]
            else None
        )
        book.last_received_at_utc = (
            datetime.fromisoformat(payload["last_received_at_utc"])
            if payload.get("last_received_at_utc")
            else None
        )
        book.valid = bool(payload["valid"])
        book.reason = str(payload["reason"])
        return book

    def record_source_status(
        self,
        source: str,
        state: str,
        detail: str = "",
        *,
        occurred_at: datetime | None = None,
    ) -> bool:
        occurred_at = occurred_at or datetime.now(UTC)
        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone aware")
        safe_detail = detail[:500]
        canonical = "|".join([source, state, safe_detail, occurred_at.astimezone(UTC).isoformat()])
        event_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT state, detail FROM service_status WHERE service=?", (source,)
            ).fetchone()
            health = conn.execute(
                "SELECT transition_at_utc, last_success_at_utc FROM source_health WHERE source=?",
                (source,),
            ).fetchone()
            transition_at = (
                health[0] if current == (state, safe_detail) and health else occurred_at.isoformat()
            )
            success = state in {"AVAILABLE", "VALID", "CONNECTED"}
            last_success = (
                occurred_at.astimezone(UTC).isoformat()
                if success
                else (health[1] if health else None)
            )
            conn.execute(
                "INSERT OR REPLACE INTO source_health VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    source,
                    transition_at,
                    occurred_at.astimezone(UTC).isoformat(),
                    last_success,
                    state,
                    safe_detail,
                    None if success else safe_detail,
                ),
            )
            if current == (state, safe_detail):
                return False
            cursor = conn.execute(
                "INSERT OR IGNORE INTO source_status_events VALUES (?, ?, ?, ?, ?)",
                (
                    event_id,
                    occurred_at.astimezone(UTC).isoformat(),
                    source,
                    state,
                    safe_detail,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO service_status VALUES (?, ?, ?, ?)",
                (
                    source,
                    occurred_at.astimezone(UTC).isoformat(),
                    state,
                    safe_detail,
                ),
            )
            return cursor.rowcount == 1

    def source_health(self, source: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT source, transition_at_utc, heartbeat_at_utc, last_success_at_utc, "
                "state, detail, last_error FROM source_health WHERE source=?",
                (source,),
            ).fetchone()
        if row is None:
            return None
        fields = (
            "source",
            "transition_at_utc",
            "heartbeat_at_utc",
            "last_success_at_utc",
            "state",
            "detail",
            "last_error",
        )
        return dict(zip(fields, row, strict=True))

    def all_source_health(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT source, transition_at_utc, heartbeat_at_utc, last_success_at_utc, "
                "state, detail, last_error FROM source_health ORDER BY source"
            ).fetchall()
        fields = (
            "source",
            "transition_at_utc",
            "heartbeat_at_utc",
            "last_success_at_utc",
            "state",
            "detail",
            "last_error",
        )
        return [dict(zip(fields, row, strict=True)) for row in rows]

    def source_is_eligible(
        self, source: str, *, now: datetime, maximum_success_age_seconds: int
    ) -> bool:
        health = self.source_health(source)
        if health is None or health["last_success_at_utc"] is None:
            return False
        verified = datetime.fromisoformat(health["last_success_at_utc"])
        age = (now - verified).total_seconds()
        return 0 <= age <= maximum_success_age_seconds

    def journal_rest_candles(
        self,
        *,
        source: str,
        symbol: str,
        resolution: str,
        request_start: datetime,
        request_end: datetime,
        response_available_at: datetime,
        candles: list,
    ) -> str:
        payload = json.dumps(
            [candle.model_dump(mode="json") for candle in candles],
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        identity = "|".join(
            [
                source,
                symbol,
                resolution,
                request_start.astimezone(UTC).isoformat(),
                request_end.astimezone(UTC).isoformat(),
                response_available_at.astimezone(UTC).isoformat(),
                digest,
            ]
        )
        observation_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO rest_candle_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    observation_id,
                    source,
                    symbol,
                    resolution,
                    request_start.astimezone(UTC).isoformat(),
                    request_end.astimezone(UTC).isoformat(),
                    response_available_at.astimezone(UTC).isoformat(),
                    digest,
                    payload,
                ),
            )
        return observation_id

    def latest_rest_candles(
        self,
        *,
        symbol: str,
        resolution: str,
        through: datetime,
        limit: int = 2000,
    ) -> list[Candle]:
        """Return a bounded factual series from immutable REST observations.

        Newer observations win for the same open time.  A candle is exposed only
        when both its provider response and close were available at ``through``.
        """
        if through.tzinfo is None or through.utcoffset() is None:
            raise ValueError("through must be timezone aware")
        bounded_limit = min(max(limit, 1), 5000)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM rest_candle_observations "
                "WHERE symbol=? AND resolution=? AND response_available_at_utc<=? "
                "ORDER BY response_available_at_utc DESC, observation_id DESC LIMIT 512",
                (symbol, resolution, through.astimezone(UTC).isoformat()),
            ).fetchall()
        minutes = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60}.get(resolution)
        if minutes is None:
            raise ValueError("Unsupported candle resolution")
        by_open: dict[datetime, Candle] = {}
        for (payload,) in rows:
            for raw in json.loads(payload):
                candle = Candle.model_validate(raw)
                if candle.open_time in by_open:
                    continue
                if (
                    candle.available_at_utc is not None
                    and candle.available_at_utc <= through
                    and candle.open_time + timedelta(minutes=minutes) <= through
                ):
                    by_open[candle.open_time] = candle
            if len(by_open) >= bounded_limit:
                break
        return sorted(by_open.values(), key=lambda candle: candle.open_time)[-bounded_limit:]

    def source_health_as_of(self, source: str, *, through: datetime) -> dict | None:
        """Reconstruct safe source status at a point-in-time publication boundary."""
        if through.tzinfo is None or through.utcoffset() is None:
            raise ValueError("through must be timezone aware")
        boundary = through.astimezone(UTC).isoformat()
        with self._conn() as conn:
            latest = conn.execute(
                "SELECT occurred_at_utc, state, detail FROM source_status_events "
                "WHERE source=? AND occurred_at_utc<=? "
                "ORDER BY occurred_at_utc DESC, rowid DESC LIMIT 1",
                (source, boundary),
            ).fetchone()
            success = conn.execute(
                "SELECT occurred_at_utc FROM source_status_events "
                "WHERE source=? AND occurred_at_utc<=? "
                "AND state IN ('AVAILABLE', 'VALID', 'CONNECTED') "
                "ORDER BY occurred_at_utc DESC, rowid DESC LIMIT 1",
                (source, boundary),
            ).fetchone()
            attempt = conn.execute(
                "SELECT occurred_at_utc FROM source_status_events "
                "WHERE source=? AND occurred_at_utc<=? AND state='FETCHING' "
                "ORDER BY occurred_at_utc DESC, rowid DESC LIMIT 1",
                (source, boundary),
            ).fetchone()
        if latest is None:
            return None
        return {
            "source": source,
            "heartbeat_at_utc": latest[0],
            "last_attempt_at_utc": attempt[0] if attempt else None,
            "last_success_at_utc": success[0] if success else None,
            "state": latest[1],
            "detail": latest[2],
        }

    def rest_candle_arrived_after(
        self,
        *,
        symbol: str,
        resolution: str,
        publication_cutoff: datetime,
        observed_through: datetime,
        eligible_through: datetime,
    ) -> bool:
        """Return factual evidence that an eligible bar arrived after a report cutoff."""
        for value, name in (
            (publication_cutoff, "publication_cutoff"),
            (observed_through, "observed_through"),
            (eligible_through, "eligible_through"),
        ):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone aware")
        minutes = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60}.get(resolution)
        if minutes is None:
            raise ValueError("Unsupported candle resolution")
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM rest_candle_observations "
                "WHERE symbol=? AND resolution=? AND response_available_at_utc>? "
                "AND response_available_at_utc<=? "
                "ORDER BY response_available_at_utc, observation_id LIMIT 512",
                (
                    symbol,
                    resolution,
                    publication_cutoff.astimezone(UTC).isoformat(),
                    observed_through.astimezone(UTC).isoformat(),
                ),
            ).fetchall()
        for (payload,) in rows:
            for raw in json.loads(payload):
                candle = Candle.model_validate(raw)
                if candle.open_time + timedelta(minutes=minutes) <= eligible_through:
                    return True
        return False

    def candidate_trade_events(
        self, candidate: Candidate, *, through: datetime
    ) -> list[RawMarketEvent]:
        with self._conn() as conn:
            watermark = conn.execute(
                "SELECT received_at_utc, event_id FROM candidate_price_watermarks "
                "WHERE candidate_id=?",
                (candidate.candidate_id,),
            ).fetchone()
            received_at = (
                watermark[0] if watermark else candidate.observed_at_utc.astimezone(UTC).isoformat()
            )
            event_id = watermark[1] if watermark else ""
            rows = conn.execute(
                "SELECT event_id, schema_version, venue, symbol, channel, event_time_utc, "
                "received_at_utc, publish_time_utc, sequence, checksum, payload "
                "FROM raw_market_events WHERE symbol=? AND channel='trades' "
                "AND event_time_utc>=? AND received_at_utc<=? "
                "AND (received_at_utc>? OR (received_at_utc=? AND event_id>?)) "
                "ORDER BY received_at_utc, event_time_utc, event_id",
                (
                    candidate.symbol,
                    candidate.observed_at_utc.astimezone(UTC).isoformat(),
                    through.astimezone(UTC).isoformat(),
                    received_at,
                    received_at,
                    event_id,
                ),
            ).fetchall()
        return [
            RawMarketEvent(
                event_id=row[0],
                schema_version=row[1],
                venue=row[2],
                symbol=row[3],
                channel=row[4],
                event_time_utc=datetime.fromisoformat(row[5]),
                received_at_utc=datetime.fromisoformat(row[6]),
                publish_time_utc=datetime.fromisoformat(row[7]) if row[7] else None,
                sequence=row[8],
                checksum=row[9],
                payload=json.loads(row[10]),
            )
            for row in rows
        ]

    def advance_candidate_price_watermark(self, candidate_id: str, event: RawMarketEvent) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO candidate_price_watermarks VALUES (?, ?, ?, ?)",
                (
                    candidate_id,
                    event.received_at_utc.astimezone(UTC).isoformat(),
                    event.event_id,
                    datetime.now(UTC).isoformat(),
                ),
            )

    def source_status_history(self, source: str | None = None) -> list[dict]:
        query = "SELECT event_id, occurred_at_utc, source, state, detail FROM source_status_events"
        parameters: tuple[object, ...] = ()
        if source is not None:
            query += " WHERE source=?"
            parameters = (source,)
        query += " ORDER BY occurred_at_utc, event_id"
        with self._conn() as conn:
            rows = conn.execute(query, parameters).fetchall()
        fields = ("event_id", "occurred_at_utc", "source", "state", "detail")
        return [dict(zip(fields, row, strict=True)) for row in rows]

    def source_interval_covered(
        self,
        source: str,
        *,
        start: datetime,
        end: datetime,
        healthy_states: tuple[str, ...] = ("CONNECTED",),
    ) -> bool:
        """Require a healthy state at interval start and no unhealthy transition through end."""
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            raise ValueError("Coverage interval must be aware and increasing")
        start_text = start.astimezone(UTC).isoformat()
        end_text = end.astimezone(UTC).isoformat()
        placeholders = ",".join("?" for _ in healthy_states)
        with self._conn() as conn:
            before = conn.execute(
                "SELECT state FROM source_status_events WHERE source=? AND occurred_at_utc<=? "
                "ORDER BY occurred_at_utc DESC, event_id DESC LIMIT 1",
                (source, start_text),
            ).fetchone()
            if before is None or before[0] not in healthy_states:
                return False
            unhealthy = conn.execute(
                f"SELECT 1 FROM source_status_events WHERE source=? AND occurred_at_utc>? "
                f"AND occurred_at_utc<? AND state NOT IN ({placeholders}) LIMIT 1",
                (source, start_text, end_text, *healthy_states),
            ).fetchone()
        return unhealthy is None

    def continuous_source_coverage_start(
        self,
        source: str,
        *,
        start: datetime,
        end: datetime,
        healthy_states: tuple[str, ...] = ("CONNECTED",),
    ) -> datetime | None:
        """Return the start of the healthy suffix ending at ``end``.

        This does not turn a reconnect into historical coverage: callers must
        round the returned instant forward to the next complete interval.
        """
        if start.tzinfo is None or end.tzinfo is None or end <= start:
            raise ValueError("Coverage interval must be aware and increasing")
        start_text = start.astimezone(UTC).isoformat()
        end_text = end.astimezone(UTC).isoformat()
        placeholders = ",".join("?" for _ in healthy_states)
        with self._conn() as conn:
            latest = conn.execute(
                "SELECT state FROM source_status_events WHERE source=? AND occurred_at_utc<=? "
                "ORDER BY occurred_at_utc DESC, event_id DESC LIMIT 1",
                (source, end_text),
            ).fetchone()
            if latest is None or latest[0] not in healthy_states:
                return None
            unhealthy = conn.execute(
                f"SELECT occurred_at_utc FROM source_status_events WHERE source=? "
                f"AND occurred_at_utc<? AND state NOT IN ({placeholders}) "
                "ORDER BY occurred_at_utc DESC, event_id DESC LIMIT 1",
                (source, end_text, *healthy_states),
            ).fetchone()
            if unhealthy is None or unhealthy[0] < start_text:
                state_at_start = conn.execute(
                    "SELECT state FROM source_status_events WHERE source=? AND occurred_at_utc<=? "
                    "ORDER BY occurred_at_utc DESC, event_id DESC LIMIT 1",
                    (source, start_text),
                ).fetchone()
                if state_at_start is not None and state_at_start[0] in healthy_states:
                    return start.astimezone(UTC)
                lower_bound = start_text
            else:
                lower_bound = unhealthy[0]
            recovered = conn.execute(
                f"SELECT occurred_at_utc FROM source_status_events WHERE source=? "
                f"AND occurred_at_utc>? AND occurred_at_utc<=? "
                f"AND state IN ({placeholders}) "
                "ORDER BY occurred_at_utc, event_id LIMIT 1",
                (source, lower_bound, end_text, *healthy_states),
            ).fetchone()
        return datetime.fromisoformat(recovered[0]) if recovered is not None else None

    def reserve_ai_calls(self, n: int, limit: int) -> bool:
        """Atomic across worker restarts; reservations count even failed attempts."""
        if n <= 0 or limit <= 0:
            return False
        day = datetime.now(UTC).date().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT reserved_calls FROM ai_usage WHERE day_utc=?", (day,)
            ).fetchone()
            current = int(row[0]) if row else 0
            if current + n > limit:
                return False
            conn.execute(
                "INSERT INTO ai_usage(day_utc, reserved_calls) VALUES (?, ?) "
                "ON CONFLICT(day_utc) DO UPDATE SET reserved_calls=excluded.reserved_calls",
                (day, current + n),
            )
        return True

    @staticmethod
    def _record_revision_identity(conn: sqlite3.Connection, candidate: Candidate) -> str:
        revision_id = candidate_revision_id(candidate)
        observed_at = candidate.observed_at_utc.astimezone(UTC).isoformat()
        conn.execute(
            "INSERT OR IGNORE INTO candidate_revision_identities VALUES (?, ?, ?, ?, ?)",
            (
                revision_id,
                candidate.candidate_id,
                candidate.snapshot_id,
                observed_at,
                candidate.model_dump_json(),
            ),
        )
        active = conn.execute(
            "SELECT observed_at_utc FROM active_candidate_revisions WHERE candidate_id=?",
            (candidate.candidate_id,),
        ).fetchone()
        if active is None:
            conn.execute(
                "INSERT INTO active_candidate_revisions VALUES (?, ?, ?, ?, 1)",
                (candidate.candidate_id, revision_id, candidate.snapshot_id, observed_at),
            )
        elif observed_at > active[0]:
            conn.execute(
                "UPDATE active_candidate_revisions SET revision_id=?, snapshot_id=?, "
                "observed_at_utc=?, generation=generation+1 WHERE candidate_id=?",
                (revision_id, candidate.snapshot_id, observed_at, candidate.candidate_id),
            )
        return revision_id

    def activate_candidate_revision(self, candidate_id: str, revision_id: str) -> int:
        """Explicitly select a tied/new revision and return its eligibility generation."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT snapshot_id, observed_at_utc FROM candidate_revision_identities "
                "WHERE candidate_id=? AND revision_id=?",
                (candidate_id, revision_id),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown candidate revision")
            conn.execute(
                "INSERT INTO active_candidate_revisions VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT(candidate_id) DO UPDATE SET revision_id=excluded.revision_id, "
                "snapshot_id=excluded.snapshot_id, observed_at_utc=excluded.observed_at_utc, "
                "generation=active_candidate_revisions.generation+1",
                (candidate_id, revision_id, row[0], row[1]),
            )
            generation = conn.execute(
                "SELECT generation FROM active_candidate_revisions WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
        return int(generation[0])

    def active_candidate_revision(self, candidate_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT revision_id, snapshot_id, observed_at_utc, generation "
                "FROM active_candidate_revisions WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "revision_id": row[0],
            "snapshot_id": row[1],
            "observed_at_utc": row[2],
            "generation": int(row[3]),
        }

    def save_analysis_envelope(self, analysis: CanonicalAnalysis) -> bool:
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT canonical_bytes FROM analysis_envelopes WHERE digest=?",
                (analysis.digest,),
            ).fetchone()
            if existing is not None:
                if bytes(existing[0]) != analysis.canonical_bytes:
                    raise ValueError("Conflicting canonical bytes for analysis digest")
                return False
            conn.execute(
                "INSERT INTO analysis_envelopes VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    analysis.digest,
                    analysis.envelope.candidate_id,
                    analysis.envelope.candidate_revision_id,
                    analysis.envelope.snapshot_id,
                    analysis.envelope.schema_version,
                    analysis.canonical_bytes,
                    datetime.now(UTC).isoformat(),
                ),
            )
        return True

    def analysis_envelope_bytes(self, digest: str) -> bytes | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT canonical_bytes FROM analysis_envelopes WHERE digest=?", (digest,)
            ).fetchone()
        return bytes(row[0]) if row else None

    def create_review_run(
        self,
        analysis: CanonicalAnalysis,
        *,
        provider_config: dict,
        deadline_at: datetime,
        now: datetime | None = None,
    ) -> str:
        now = now or datetime.now(UTC)
        if deadline_at <= now:
            raise ValueError("Review deadline must be in the future")
        self.save_analysis_envelope(analysis)
        config_json = json.dumps(provider_config, sort_keys=True, separators=(",", ":"))
        identity = "|".join(
            [
                analysis.envelope.candidate_revision_id,
                analysis.digest,
                analysis.envelope.prompt_version,
                config_json,
            ]
        )
        run_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        job_id = hashlib.sha256(f"review-job|{run_id}".encode()).hexdigest()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO review_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    analysis.envelope.candidate_id,
                    analysis.envelope.candidate_revision_id,
                    analysis.digest,
                    analysis.envelope.prompt_version,
                    analysis.envelope.schema_version,
                    analysis.envelope.risk_policy_version,
                    config_json,
                    "QUEUED",
                    now.astimezone(UTC).isoformat(),
                    deadline_at.astimezone(UTC).isoformat(),
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO review_jobs VALUES (?, ?, 'QUEUED', ?, NULL, NULL, 0, "
                "NULL, ?, ?)",
                (
                    job_id,
                    run_id,
                    now.astimezone(UTC).isoformat(),
                    now.astimezone(UTC).isoformat(),
                    now.astimezone(UTC).isoformat(),
                ),
            )
        return run_id

    def admit_candidate_review(
        self,
        candidate: Candidate,
        initial_event: CandidateLifecycleEvent,
        analysis: CanonicalAnalysis,
        *,
        material_digest: str,
        provider_config: dict,
        deadline_at: datetime,
        now: datetime,
    ) -> tuple[str, str | None]:
        """Atomically deduplicate observations or supersede and queue one exact revision."""
        if (
            analysis.envelope.candidate_id != candidate.candidate_id
            or analysis.envelope.snapshot_id != candidate.snapshot_id
            or initial_event.candidate_id != candidate.candidate_id
            or initial_event.snapshot_id != candidate.snapshot_id
        ):
            raise ValueError("Candidate review identities do not match")
        if deadline_at <= now:
            raise ValueError("Review deadline must be in the future")
        config_json = json.dumps(provider_config, sort_keys=True, separators=(",", ":"))
        identity = "|".join(
            [
                analysis.envelope.candidate_revision_id,
                analysis.digest,
                analysis.envelope.prompt_version,
                config_json,
            ]
        )
        run_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        job_id = hashlib.sha256(f"review-job|{run_id}".encode()).hexdigest()
        now_text = now.astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active_material = conn.execute(
                "SELECT material_digest, revision_id FROM candidate_material_proposals "
                "WHERE candidate_id=?",
                (candidate.candidate_id,),
            ).fetchone()
            if active_material is not None and active_material[0] == material_digest:
                return "UNCHANGED", None
            conn.execute(
                "INSERT OR IGNORE INTO candidates VALUES (?, ?, ?, ?, ?, ?)",
                (
                    candidate.candidate_id,
                    now_text,
                    candidate.symbol,
                    candidate.asset,
                    candidate.horizon_minutes,
                    candidate.model_dump_json(),
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO candidate_revisions VALUES (?, ?, ?, ?)",
                (
                    candidate.candidate_id,
                    candidate.snapshot_id,
                    candidate.observed_at_utc.astimezone(UTC).isoformat(),
                    candidate.model_dump_json(),
                ),
            )
            revision_id = self._record_revision_identity(conn, candidate)
            lifecycle_exists = conn.execute(
                "SELECT 1 FROM candidate_lifecycle_events WHERE candidate_id=? LIMIT 1",
                (candidate.candidate_id,),
            ).fetchone()
            if lifecycle_exists is None:
                conn.execute(
                    "INSERT INTO candidate_lifecycle_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        initial_event.event_id,
                        initial_event.candidate_id,
                        initial_event.snapshot_id,
                        None,
                        initial_event.to_state.value,
                        initial_event.occurred_at_utc.astimezone(UTC).isoformat(),
                        initial_event.reason[:500],
                        initial_event.model_dump_json(),
                    ),
                )
            conn.execute(
                "UPDATE review_jobs SET status='SUPERSEDED', lease_owner=NULL, "
                "lease_expires_at_utc=NULL, updated_at_utc=? WHERE run_id IN "
                "(SELECT run_id FROM review_runs WHERE candidate_id=? AND revision_id<>?) "
                "AND status IN ('QUEUED', 'CLAIMED', 'RESULTS_READY')",
                (now_text, candidate.candidate_id, revision_id),
            )
            conn.execute(
                "UPDATE review_runs SET status='SUPERSEDED' WHERE candidate_id=? "
                "AND revision_id<>? AND status IN ('QUEUED', 'CLAIMED', 'RESULTS_READY')",
                (candidate.candidate_id, revision_id),
            )
            conn.execute(
                "INSERT INTO candidate_material_proposals "
                "VALUES (?, 'material-proposal-v1', ?, ?, ?) "
                "ON CONFLICT(candidate_id) DO UPDATE SET policy_version=excluded.policy_version, "
                "material_digest=excluded.material_digest, revision_id=excluded.revision_id, "
                "updated_at_utc=excluded.updated_at_utc",
                (candidate.candidate_id, material_digest, revision_id, now_text),
            )
            existing_envelope = conn.execute(
                "SELECT canonical_bytes FROM analysis_envelopes WHERE digest=?", (analysis.digest,)
            ).fetchone()
            if (
                existing_envelope is not None
                and bytes(existing_envelope[0]) != analysis.canonical_bytes
            ):
                raise ValueError("Conflicting canonical bytes for analysis digest")
            conn.execute(
                "INSERT OR IGNORE INTO analysis_envelopes VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    analysis.digest,
                    candidate.candidate_id,
                    revision_id,
                    candidate.snapshot_id,
                    analysis.envelope.schema_version,
                    analysis.canonical_bytes,
                    now_text,
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO review_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    candidate.candidate_id,
                    revision_id,
                    analysis.digest,
                    analysis.envelope.prompt_version,
                    analysis.envelope.schema_version,
                    analysis.envelope.risk_policy_version,
                    config_json,
                    "QUEUED",
                    now_text,
                    deadline_at.astimezone(UTC).isoformat(),
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO review_jobs VALUES (?, ?, 'QUEUED', ?, NULL, NULL, 0, "
                "NULL, ?, ?)",
                (job_id, run_id, now_text, now_text, now_text),
            )
        return ("CREATED" if active_material is None else "SUPERSEDED"), run_id

    def claim_review_job(
        self, owner: str, *, now: datetime, lease_seconds: int = 60
    ) -> dict | None:
        if not owner or lease_seconds < 1:
            raise ValueError("Lease owner and positive duration are required")
        now_text = now.astimezone(UTC).isoformat()
        expires = (now + timedelta(seconds=lease_seconds)).astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            expired = conn.execute(
                "SELECT j.job_id, j.run_id, j.status FROM review_jobs j "
                "JOIN review_runs r ON r.run_id=j.run_id "
                "WHERE j.status IN ('QUEUED', 'CLAIMED', 'RESULTS_READY') "
                "AND r.deadline_at_utc<=?",
                (now_text,),
            ).fetchall()
            for job_id, run_id, prior_status in expired:
                conn.execute(
                    "UPDATE review_jobs SET status='WAIT', lease_owner=NULL, "
                    "lease_expires_at_utc=NULL, updated_at_utc=? WHERE job_id=?",
                    (now_text, job_id),
                )
                conn.execute(
                    "UPDATE review_runs SET status='WAIT' WHERE run_id=?",
                    (run_id,),
                )
                payload = json.dumps(
                    {
                        "code": "REVIEW_DEADLINE_EXPIRED",
                        "prior_status": prior_status,
                        "redispatched": False,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                disposition_id = hashlib.sha256(
                    f"{run_id}|REVIEW_DEADLINE_EXPIRED".encode()
                ).hexdigest()
                conn.execute(
                    "INSERT OR IGNORE INTO review_dispositions VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        disposition_id,
                        run_id,
                        job_id,
                        "REVIEW_DEADLINE_EXPIRED",
                        now_text,
                        payload,
                    ),
                )
            row = conn.execute(
                "SELECT j.job_id, j.run_id, j.status, j.lease_generation FROM review_jobs j "
                "JOIN review_runs r ON r.run_id=j.run_id "
                "WHERE j.available_at_utc<=? AND (j.status='QUEUED' OR "
                "(j.status IN ('CLAIMED', 'RESULTS_READY') AND j.lease_expires_at_utc<?)) "
                "AND r.deadline_at_utc>? ORDER BY j.created_at_utc, j.job_id LIMIT 1",
                (now_text, now_text, now_text),
            ).fetchone()
            if row is None:
                return None
            generation = int(row[3]) + 1
            changed = conn.execute(
                "UPDATE review_jobs SET status=CASE WHEN status='RESULTS_READY' "
                "THEN 'RESULTS_READY' ELSE 'CLAIMED' END, lease_owner=?, "
                "lease_expires_at_utc=?, lease_generation=?, updated_at_utc=? "
                "WHERE job_id=? AND lease_generation=?",
                (owner, expires, generation, now_text, row[0], row[3]),
            )
            if changed.rowcount != 1:
                return None
        return {
            "job_id": row[0],
            "run_id": row[1],
            "claimed_from_status": row[2],
            "owner": owner,
            "generation": generation,
            "lease_expires_at_utc": expires,
        }

    def review_job(self, job_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT job_id, run_id, status, lease_owner, lease_expires_at_utc, "
                "lease_generation, dispatch_id FROM review_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return dict(
            zip(
                (
                    "job_id",
                    "run_id",
                    "status",
                    "lease_owner",
                    "lease_expires_at_utc",
                    "lease_generation",
                    "dispatch_id",
                ),
                row,
                strict=True,
            )
        )

    def mark_review_dispatched(
        self,
        job_id: str,
        *,
        owner: str,
        generation: int,
        dispatch_id: str,
        now: datetime,
    ) -> bool:
        with self._conn() as conn:
            cursor = conn.execute(
                "UPDATE review_jobs SET status='DISPATCHED', dispatch_id=?, updated_at_utc=? "
                "WHERE job_id=? AND status='CLAIMED' AND lease_owner=? "
                "AND lease_generation=? AND lease_expires_at_utc>=?",
                (
                    dispatch_id,
                    now.astimezone(UTC).isoformat(),
                    job_id,
                    owner,
                    generation,
                    now.astimezone(UTC).isoformat(),
                ),
            )
        return cursor.rowcount == 1

    def review_run(self, run_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT candidate_id, revision_id, envelope_digest, prompt_version, "
                "schema_version, risk_policy_version, provider_config_json, status, "
                "created_at_utc, deadline_at_utc FROM review_runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        fields = (
            "candidate_id",
            "revision_id",
            "envelope_digest",
            "prompt_version",
            "schema_version",
            "risk_policy_version",
            "provider_config",
            "status",
            "created_at_utc",
            "deadline_at_utc",
        )
        result = dict(zip(fields, row, strict=True))
        result["provider_config"] = json.loads(result["provider_config"])
        result["request_config_digest"] = hashlib.sha256(
            json.dumps(result["provider_config"], sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        return result

    def save_provider_result(
        self,
        *,
        run_id: str,
        job_id: str,
        owner: str,
        generation: int,
        dispatch_id: str,
        result: ProviderResult,
    ) -> str | None:
        attempt_id = hashlib.sha256(
            f"{run_id}|{result.provider}|{result.attempt_number}|{dispatch_id}".encode()
        ).hexdigest()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            lease = conn.execute(
                "SELECT lease_owner, lease_generation FROM review_jobs "
                "WHERE job_id=? AND run_id=? AND status IN ('CLAIMED', 'DISPATCHED')",
                (job_id, run_id),
            ).fetchone()
            if lease != (owner, generation):
                return None
            try:
                conn.execute(
                    "INSERT INTO provider_attempts_v2 (attempt_id, run_id, provider, "
                    "attempt_number, lease_generation, dispatch_id, requested_model, "
                    "returned_model, status, started_at_utc, completed_at_utc, request_id, "
                    "response_id, finish_reason, input_tokens, output_tokens, "
                    "estimated_cost_microusd, actual_cost_microusd, failure_code, "
                    "assessment_json, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        attempt_id,
                        run_id,
                        result.provider,
                        result.attempt_number,
                        generation,
                        dispatch_id,
                        result.requested_model,
                        result.returned_model,
                        result.status,
                        result.started_at_utc.astimezone(UTC).isoformat(),
                        result.completed_at_utc.astimezone(UTC).isoformat(),
                        result.request_id,
                        result.response_id,
                        result.finish_reason,
                        result.usage.input_tokens,
                        result.usage.output_tokens,
                        None,
                        None,
                        result.failure_code,
                        result.assessment.model_dump_json() if result.assessment else None,
                        json.dumps(dict(result.safe_metadata), sort_keys=True),
                    ),
                )
            except sqlite3.IntegrityError:
                return None
        return attempt_id

    def mark_review_results_ready(
        self,
        job_id: str,
        *,
        owner: str,
        generation: int,
        now: datetime,
    ) -> bool:
        """Make saved provider outputs recoverable without declaring decision completion."""
        now_text = now.astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            providers = conn.execute(
                "SELECT COUNT(DISTINCT provider) FROM provider_attempts_v2 "
                "WHERE run_id=(SELECT run_id FROM review_jobs WHERE job_id=?)",
                (job_id,),
            ).fetchone()[0]
            if int(providers) != 2:
                return False
            cursor = conn.execute(
                "UPDATE review_jobs SET status='RESULTS_READY', updated_at_utc=? "
                "WHERE job_id=? AND status IN ('CLAIMED', 'DISPATCHED') "
                "AND lease_owner=? AND lease_generation=? AND lease_expires_at_utc>=? "
                "AND EXISTS (SELECT 1 FROM review_runs r WHERE r.run_id=review_jobs.run_id "
                "AND r.deadline_at_utc>?)",
                (now_text, job_id, owner, generation, now_text, now_text),
            )
            if cursor.rowcount == 1:
                conn.execute(
                    "UPDATE review_runs SET status='RESULTS_READY' "
                    "WHERE run_id=(SELECT run_id FROM review_jobs WHERE job_id=?)",
                    (job_id,),
                )
        return cursor.rowcount == 1

    def record_review_disposition(
        self,
        *,
        run_id: str,
        job_id: str,
        code: str,
        now: datetime,
        detail: dict | None = None,
    ) -> str:
        payload = json.dumps(
            {"code": code, **(detail or {})}, sort_keys=True, separators=(",", ":")
        )
        disposition_id = hashlib.sha256(f"{run_id}|{code}|{payload}".encode()).hexdigest()
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO review_dispositions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    disposition_id,
                    run_id,
                    job_id,
                    code,
                    now.astimezone(UTC).isoformat(),
                    payload,
                ),
            )
        return disposition_id

    def review_dispositions(self, run_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT disposition_id, job_id, code, occurred_at_utc, payload "
                "FROM review_dispositions WHERE run_id=? ORDER BY occurred_at_utc, disposition_id",
                (run_id,),
            ).fetchall()
        return [
            {
                "disposition_id": row[0],
                "job_id": row[1],
                "code": row[2],
                "occurred_at_utc": row[3],
                "detail": json.loads(row[4]),
            }
            for row in rows
        ]

    def provider_results(self, run_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT attempt_id, provider, attempt_number, requested_model, returned_model, "
                "status, started_at_utc, completed_at_utc, request_id, response_id, "
                "finish_reason, input_tokens, output_tokens, failure_code, assessment_json, "
                "metadata_json FROM provider_attempts_v2 WHERE run_id=? "
                "ORDER BY provider, attempt_number",
                (run_id,),
            ).fetchall()
        fields = (
            "attempt_id",
            "provider",
            "attempt_number",
            "requested_model",
            "returned_model",
            "status",
            "started_at_utc",
            "completed_at_utc",
            "request_id",
            "response_id",
            "finish_reason",
            "input_tokens",
            "output_tokens",
            "failure_code",
            "assessment",
            "metadata",
        )
        results = [dict(zip(fields, row, strict=True)) for row in rows]
        for result in results:
            result["assessment"] = (
                json.loads(result["assessment"]) if result["assessment"] else None
            )
            result["metadata"] = json.loads(result["metadata"])
            started = datetime.fromisoformat(result["started_at_utc"])
            completed = datetime.fromisoformat(result["completed_at_utc"])
            result["latency_ms"] = max(0, round((completed - started).total_seconds() * 1000))
        return results

    @staticmethod
    def _eligibility_token_in_transaction(
        conn: sqlite3.Connection,
        candidate_id_value: str,
        through: datetime | None = None,
    ) -> tuple[str, dict] | None:
        active = conn.execute(
            "SELECT a.revision_id, a.snapshot_id, a.generation, r.payload "
            "FROM active_candidate_revisions a "
            "JOIN candidate_revision_identities r ON r.revision_id=a.revision_id "
            "WHERE a.candidate_id=?",
            (candidate_id_value,),
        ).fetchone()
        if active is None:
            return None
        candidate = json.loads(active[3])
        lifecycle = conn.execute(
            "SELECT event_id, to_state, occurred_at_utc FROM candidate_lifecycle_events "
            "WHERE candidate_id=? ORDER BY occurred_at_utc DESC, event_id DESC LIMIT 1",
            (candidate_id_value,),
        ).fetchone()
        watermark = conn.execute(
            "SELECT received_at_utc, event_id FROM candidate_price_watermarks WHERE candidate_id=?",
            (candidate_id_value,),
        ).fetchone()
        sources = [
            f"product_discovery:{candidate['asset']}",
            f"candle_reconciliation:{candidate['symbol']}",
            f"delta_book:{candidate['symbol']}",
            "delta_websocket",
        ]
        health = []
        for source in sources:
            row = conn.execute(
                "SELECT state, heartbeat_at_utc, last_success_at_utc FROM source_health "
                "WHERE source=?",
                (source,),
            ).fetchone()
            health.append((source, *(row or (None, None, None))))
        book = conn.execute(
            "SELECT updated_at_utc, payload FROM book_checkpoints WHERE symbol=?",
            (candidate["symbol"],),
        ).fetchone()
        trade_cutoff = through.astimezone(UTC).isoformat() if through is not None else None
        latest_trade = conn.execute(
            "SELECT received_at_utc, event_id FROM raw_market_events "
            "WHERE symbol=? AND channel='trades' AND (? IS NULL OR received_at_utc<=?) "
            "ORDER BY received_at_utc DESC, event_id DESC LIMIT 1",
            (candidate["symbol"], trade_cutoff, trade_cutoff),
        ).fetchone()
        trade_generation = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM raw_market_events "
            "WHERE symbol=? AND channel='trades' AND (? IS NULL OR received_at_utc<=?)",
            (candidate["symbol"], trade_cutoff, trade_cutoff),
        ).fetchone()
        evidence = {
            "candidate_id": candidate_id_value,
            "revision_id": active[0],
            "snapshot_id": active[1],
            "generation": int(active[2]),
            "lifecycle": lifecycle,
            "price_watermark": watermark,
            "source_health": health,
            "book_checkpoint_at": book[0] if book else None,
            "book_checkpoint_digest": (
                hashlib.sha256(book[1].encode("utf-8")).hexdigest() if book else None
            ),
            "latest_trade": latest_trade,
            "trade_persistence_generation": tuple(trade_generation or (0, 0)),
        }
        token = hashlib.sha256(
            json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return token, evidence

    def eligibility_token(self, candidate_id_value: str) -> tuple[str, dict] | None:
        with self._conn() as conn:
            return self._eligibility_token_in_transaction(conn, candidate_id_value)

    def eligibility_snapshot_data(
        self,
        candidate_id_value: str,
        *,
        symbol: str,
        observed_at: datetime,
        through: datetime,
    ) -> tuple[str, dict, list[RawMarketEvent], OrderBookAssembler | None] | None:
        """Read risk facts and their commit token from one SQLite read snapshot."""
        with self._conn() as conn:
            conn.execute("BEGIN")
            current = self._eligibility_token_in_transaction(
                conn, candidate_id_value, through=through
            )
            if current is None:
                return None
            rows = conn.execute(
                "SELECT event_id, schema_version, venue, symbol, channel, event_time_utc, "
                "received_at_utc, publish_time_utc, sequence, checksum, payload "
                "FROM raw_market_events WHERE symbol=? AND channel='trades' "
                "AND event_time_utc>=? AND event_time_utc<? AND received_at_utc<=? "
                "ORDER BY event_time_utc, COALESCE(sequence, -1), event_id",
                (
                    symbol,
                    observed_at.astimezone(UTC).isoformat(),
                    (through + timedelta(microseconds=1)).astimezone(UTC).isoformat(),
                    through.astimezone(UTC).isoformat(),
                ),
            ).fetchall()
            book_row = conn.execute(
                "SELECT payload FROM book_checkpoints WHERE symbol=?", (symbol,)
            ).fetchone()
        events = [
            RawMarketEvent(
                event_id=row[0],
                schema_version=row[1],
                venue=row[2],
                symbol=row[3],
                channel=row[4],
                event_time_utc=datetime.fromisoformat(row[5]),
                received_at_utc=datetime.fromisoformat(row[6]),
                publish_time_utc=datetime.fromisoformat(row[7]) if row[7] else None,
                sequence=row[8],
                checksum=row[9],
                payload=json.loads(row[10]),
            )
            for row in rows
        ]
        book: OrderBookAssembler | None = None
        if book_row is not None:
            payload = json.loads(book_row[0])
            book = OrderBookAssembler(symbol, max_age_seconds=float(payload["max_age_seconds"]))
            book.asks = {Decimal(price): (str(price), str(size)) for price, size in payload["asks"]}
            book.bids = {Decimal(price): (str(price), str(size)) for price, size in payload["bids"]}
            book.last_sequence = payload["last_sequence"]
            book.last_event_time_utc = (
                datetime.fromisoformat(payload["last_event_time_utc"])
                if payload["last_event_time_utc"]
                else None
            )
            book.last_received_at_utc = (
                datetime.fromisoformat(payload["last_received_at_utc"])
                if payload.get("last_received_at_utc")
                else None
            )
            book.valid = bool(payload["valid"])
            book.reason = str(payload["reason"])
        return current[0], current[1], events, book

    def commit_consensus_decision_and_outbox(
        self,
        decision: ConsensusDecisionV2,
        *,
        destination_id: str | None = None,
        job_id: str | None = None,
        lease_owner: str | None = None,
        lease_generation: int | None = None,
        deadline_at: datetime | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Commit a revision decision and, when configured, its alert intent atomically."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._eligibility_token_in_transaction(conn, decision.candidate_id)
            if current is None:
                return False
            token, evidence = current
            lifecycle = evidence["lifecycle"]
            commit_time = now or decision.decided_at_utc
            candidate_row = conn.execute(
                "SELECT payload FROM candidate_revision_identities WHERE revision_id=?",
                (decision.candidate_revision_id,),
            ).fetchone()
            if candidate_row is None:
                return False
            candidate_expiry = datetime.fromisoformat(
                json.loads(candidate_row[0])["expires_at_utc"]
            )
            if commit_time >= candidate_expiry or (
                deadline_at is not None and commit_time >= deadline_at
            ):
                return False
            if job_id is not None:
                if lease_owner is None or lease_generation is None:
                    raise ValueError("Review finalization requires a complete lease identity")
                lease = conn.execute(
                    "SELECT run_id, status, lease_owner, lease_generation, lease_expires_at_utc "
                    "FROM review_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if (
                    lease is None
                    or lease[0] != decision.run_id
                    or lease[1] != "RESULTS_READY"
                    or lease[2] != lease_owner
                    or int(lease[3]) != lease_generation
                    or datetime.fromisoformat(lease[4]) < commit_time
                ):
                    return False
            if (
                token != decision.eligibility.eligibility_token
                or evidence["revision_id"] != decision.candidate_revision_id
                or evidence["generation"] != decision.eligibility.active_revision_generation
                or lifecycle is None
                or lifecycle[1] != decision.eligibility.lifecycle_state
            ):
                return False
            try:
                conn.execute(
                    "INSERT INTO consensus_decisions_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        decision.decision_id,
                        decision.run_id,
                        decision.candidate_id,
                        decision.candidate_revision_id,
                        decision.envelope_digest,
                        decision.status,
                        decision.decided_at_utc.astimezone(UTC).isoformat(),
                        decision.model_dump_json(),
                    ),
                )
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    "SELECT payload FROM consensus_decisions_v2 WHERE run_id=?",
                    (decision.run_id,),
                ).fetchone()
                return existing is not None and existing[0] == decision.model_dump_json()
            if decision.status == "CONFIRMED" and destination_id:
                delivery_key = hashlib.sha256(
                    (
                        f"{decision.decision_id}|{decision.candidate_revision_id}|"
                        f"CONFIRMED|{destination_id}"
                    ).encode()
                ).hexdigest()
                outbox_id = hashlib.sha256(f"outbox|{delivery_key}".encode()).hexdigest()
                now_text = decision.decided_at_utc.astimezone(UTC).isoformat()
                envelope_row = conn.execute(
                    "SELECT canonical_bytes FROM analysis_envelopes WHERE digest=?",
                    (decision.envelope_digest,),
                ).fetchone()
                if envelope_row is None:
                    raise ValueError("Confirmed decision is missing its canonical envelope")
                envelope = json.loads(bytes(envelope_row[0]))
                alert_payload = {
                    "schema_version": "1",
                    "decision_id": decision.decision_id,
                    "candidate_id": decision.candidate_id,
                    "candidate_revision_id": decision.candidate_revision_id,
                    "event_type": "CONFIRMED",
                    "symbol": envelope["symbol"],
                    "venue": envelope["venue"],
                    "asset": envelope["asset"],
                    "direction": envelope["direction"],
                    "horizon_minutes": envelope["horizon_minutes"],
                    "entry": envelope["entry"],
                    "invalidation": envelope["invalidation"],
                    "targets": [
                        {"index": index, "price": envelope["targets"][index - 1]}
                        for index in decision.supported_target_indices
                    ],
                    "market_observed_at_utc": envelope["observed_at_utc"],
                    "reviewed_at_utc": decision.decided_at_utc.astimezone(UTC).isoformat(),
                    "expires_at_utc": envelope["expires_at_utc"],
                    "meaning": (
                        "Research review checks passed; not an order, probability, guarantee, "
                        "or trading advice."
                    ),
                }
                conn.execute(
                    "INSERT OR IGNORE INTO notification_outbox VALUES (?, ?, ?, ?, ?, ?, ?, "
                    "'PENDING', ?, 0, ?, NULL, NULL, 0, NULL, NULL, ?, ?)",
                    (
                        outbox_id,
                        decision.decision_id,
                        decision.candidate_id,
                        decision.candidate_revision_id,
                        "CONFIRMED",
                        destination_id,
                        delivery_key,
                        json.dumps(alert_payload, sort_keys=True, separators=(",", ":")),
                        now_text,
                        now_text,
                        now_text,
                    ),
                )
            if job_id is not None:
                conn.execute(
                    "UPDATE review_jobs SET status='COMPLETED', lease_owner=NULL, "
                    "lease_expires_at_utc=NULL, updated_at_utc=? WHERE job_id=?",
                    (commit_time.astimezone(UTC).isoformat(), job_id),
                )
                conn.execute(
                    "UPDATE review_runs SET status='COMPLETED' WHERE run_id=?",
                    (decision.run_id,),
                )
        return True

    def consensus_decision_v2(self, run_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM consensus_decisions_v2 WHERE run_id=?", (run_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def consensus_decision_by_id(self, decision_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM consensus_decisions_v2 WHERE decision_id=?", (decision_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def outbox_items(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT outbox_id, decision_id, candidate_id, revision_id, event_type, "
                "destination_id, delivery_key, status, payload, attempts, available_at_utc, "
                "receipt_id, last_error FROM notification_outbox ORDER BY created_at_utc"
            ).fetchall()
        fields = (
            "outbox_id",
            "decision_id",
            "candidate_id",
            "revision_id",
            "event_type",
            "destination_id",
            "delivery_key",
            "status",
            "payload",
            "attempts",
            "available_at_utc",
            "receipt_id",
            "last_error",
        )
        result = [dict(zip(fields, row, strict=True)) for row in rows]
        for item in result:
            item["payload"] = json.loads(item["payload"])
        return result

    def claim_outbox_item(self, owner: str, *, now: datetime, lease_seconds: int) -> dict | None:
        now_text = now.astimezone(UTC).isoformat()
        lease_until = (now + timedelta(seconds=lease_seconds)).astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT outbox_id, decision_id, candidate_id, revision_id, event_type, "
                "destination_id, delivery_key, payload, attempts, lease_generation "
                "FROM notification_outbox WHERE available_at_utc<=? AND "
                "(status IN ('PENDING', 'RETRY') OR "
                "(status='CLAIMED' AND lease_expires_at_utc<?)) "
                "ORDER BY available_at_utc, created_at_utc LIMIT 1",
                (now_text, now_text),
            ).fetchone()
            if row is None:
                return None
            generation = int(row[9]) + 1
            cursor = conn.execute(
                "UPDATE notification_outbox SET status='CLAIMED', lease_owner=?, "
                "lease_expires_at_utc=?, lease_generation=?, updated_at_utc=? "
                "WHERE outbox_id=? AND lease_generation=?",
                (owner, lease_until, generation, now_text, row[0], row[9]),
            )
            if cursor.rowcount != 1:
                return None
        return {
            "outbox_id": row[0],
            "decision_id": row[1],
            "candidate_id": row[2],
            "revision_id": row[3],
            "event_type": row[4],
            "destination_id": row[5],
            "delivery_key": row[6],
            "payload": json.loads(row[7]),
            "attempts": int(row[8]),
            "owner": owner,
            "generation": generation,
        }

    def outbox_delivery_eligible(self, item: dict, *, now: datetime) -> tuple[bool, str]:
        with self._conn() as conn:
            active = conn.execute(
                "SELECT revision_id FROM active_candidate_revisions WHERE candidate_id=?",
                (item["candidate_id"],),
            ).fetchone()
            lifecycle = conn.execute(
                "SELECT event_id, to_state FROM candidate_lifecycle_events WHERE candidate_id=? "
                "ORDER BY occurred_at_utc DESC, event_id DESC LIMIT 1",
                (item["candidate_id"],),
            ).fetchone()
        if active is None or active[0] != item["revision_id"]:
            return False, "candidate revision is no longer active"
        if item["event_type"] == "CONFIRMED":
            if lifecycle is None or lifecycle[1] != "CANDIDATE":
                return False, "candidate lifecycle is terminal or unavailable"
            if now >= datetime.fromisoformat(item["payload"]["expires_at_utc"]):
                return False, "candidate expired before delivery"
        elif (
            lifecycle is None
            or lifecycle[0] != item["payload"].get("lifecycle_event_id")
            or lifecycle[1] != item["event_type"]
        ):
            return False, "terminal lifecycle intent is no longer current"
        return True, "eligible"

    def mark_outbox_dispatch_started(
        self,
        item: dict,
        *,
        now: datetime,
        evidence_token: str | None = None,
        evidence_valid_until: datetime | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> bool:
        """Fence dispatch against the exact locally persisted evidence that was checked."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            authorization_now = clock() if clock is not None else now
            now_text = authorization_now.astimezone(UTC).isoformat()
            row = conn.execute(
                "SELECT status, lease_owner, lease_expires_at_utc, lease_generation, "
                "revision_id, event_type, payload FROM notification_outbox WHERE outbox_id=?",
                (item["outbox_id"],),
            ).fetchone()
            if (
                row is None
                or row[0] != "CLAIMED"
                or row[1] != item["owner"]
                or row[2] is None
                or datetime.fromisoformat(row[2]) < authorization_now
                or int(row[3]) != item["generation"]
                or row[4] != item["revision_id"]
            ):
                return False
            current = self._eligibility_token_in_transaction(
                conn, item["candidate_id"], through=authorization_now
            )
            if current is None:
                return False
            token, facts = current
            lifecycle = facts["lifecycle"]
            payload = json.loads(row[6])
            if row[5] == "CONFIRMED":
                if (
                    not evidence_token
                    or token != evidence_token
                    or facts["revision_id"] != item["revision_id"]
                    or lifecycle is None
                    or lifecycle[1] != "CANDIDATE"
                    or authorization_now >= datetime.fromisoformat(payload["expires_at_utc"])
                    or (
                        evidence_valid_until is not None
                        and authorization_now > evidence_valid_until
                    )
                ):
                    return False
            elif (
                lifecycle is None
                or lifecycle[0] != payload.get("lifecycle_event_id")
                or lifecycle[1] != row[5]
            ):
                return False
            lifecycle_event_id = str(lifecycle[0])
            authorization_token = evidence_token or token
            try:
                conn.execute(
                    "INSERT INTO notification_dispatch_authorizations "
                    "(outbox_id, lease_generation, evidence_token, revision_id, "
                    "lifecycle_event_id, authorized_at_utc, evidence_valid_until_utc) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        item["outbox_id"],
                        item["generation"],
                        authorization_token,
                        item["revision_id"],
                        lifecycle_event_id,
                        now_text,
                        (
                            evidence_valid_until.astimezone(UTC).isoformat()
                            if evidence_valid_until is not None
                            else None
                        ),
                    ),
                )
            except sqlite3.IntegrityError:
                return False
            cursor = conn.execute(
                "UPDATE notification_outbox SET status='DISPATCH_STARTED', updated_at_utc=? "
                "WHERE outbox_id=? AND status='CLAIMED' AND lease_owner=? "
                "AND lease_generation=? AND lease_expires_at_utc>=?",
                (
                    now_text,
                    item["outbox_id"],
                    item["owner"],
                    item["generation"],
                    now_text,
                ),
            )
        return cursor.rowcount == 1

    def dispatch_authorization(self, outbox_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT lease_generation, evidence_token, revision_id, lifecycle_event_id, "
                "authorized_at_utc, evidence_valid_until_utc "
                "FROM notification_dispatch_authorizations "
                "WHERE outbox_id=? ORDER BY lease_generation DESC LIMIT 1",
                (outbox_id,),
            ).fetchone()
        if row is None:
            return None
        return dict(
            zip(
                (
                    "lease_generation",
                    "evidence_token",
                    "revision_id",
                    "lifecycle_event_id",
                    "authorized_at_utc",
                    "evidence_valid_until_utc",
                ),
                row,
                strict=True,
            )
        )

    def finish_outbox_attempt(
        self,
        item: dict,
        *,
        status: str,
        now: datetime,
        receipt_id: str | None = None,
        error: str | None = None,
        retry_at: datetime | None = None,
    ) -> bool:
        if status not in {"SENT", "RETRY", "FAILED", "SUPPRESSED", "RECEIPT_UNKNOWN"}:
            raise ValueError("Invalid outbox completion status")
        with self._conn() as conn:
            cursor = conn.execute(
                "UPDATE notification_outbox SET status=?, attempts=attempts+1, "
                "available_at_utc=?, lease_owner=NULL, lease_expires_at_utc=NULL, "
                "receipt_id=?, last_error=?, updated_at_utc=? WHERE outbox_id=? "
                "AND status IN ('CLAIMED', 'DISPATCH_STARTED') "
                "AND lease_owner=? AND lease_generation=?",
                (
                    status,
                    (retry_at or now).astimezone(UTC).isoformat(),
                    receipt_id,
                    error[:500] if error else None,
                    now.astimezone(UTC).isoformat(),
                    item["outbox_id"],
                    item["owner"],
                    item["generation"],
                ),
            )
        return cursor.rowcount == 1

    def complete_review_job(
        self,
        job_id: str,
        *,
        owner: str,
        generation: int,
        status: str,
        now: datetime,
    ) -> bool:
        if status not in {"COMPLETED", "WAIT", "FAILED", "DISPATCH_UNKNOWN"}:
            raise ValueError("Invalid terminal review job status")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE review_jobs SET status=?, lease_owner=NULL, lease_expires_at_utc=NULL, "
                "updated_at_utc=? WHERE job_id=? AND lease_owner=? AND lease_generation=?",
                (
                    status,
                    now.astimezone(UTC).isoformat(),
                    job_id,
                    owner,
                    generation,
                ),
            )
            if cursor.rowcount == 1:
                conn.execute(
                    "UPDATE review_runs SET status=? WHERE run_id=(SELECT run_id FROM review_jobs "
                    "WHERE job_id=?)",
                    (status, job_id),
                )
        return cursor.rowcount == 1

    def reserve_provider_budget(
        self,
        *,
        run_id: str,
        provider: str,
        attempt_number: int,
        now: datetime,
        input_tokens: int,
        output_tokens: int,
        cost_microusd: int,
        provider_call_limit: int,
        total_call_limit: int,
        total_cost_limit_microusd: int,
    ) -> str | None:
        if min(input_tokens, output_tokens, cost_microusd) < 0:
            raise ValueError("Budget reservations cannot be negative")
        day = now.astimezone(UTC).date().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            provider_calls = conn.execute(
                "SELECT COALESCE(SUM(reserved_calls), 0) FROM budget_ledger "
                "WHERE day_utc=? AND provider=?",
                (day, provider),
            ).fetchone()[0]
            totals = conn.execute(
                "SELECT COALESCE(SUM(reserved_calls), 0), "
                "COALESCE(SUM(CASE "
                "WHEN status='RECONCILED' AND actual_cost_microusd IS NOT NULL "
                "THEN actual_cost_microusd ELSE reserved_cost_microusd END), 0) "
                "FROM budget_ledger WHERE day_utc=?",
                (day,),
            ).fetchone()
            if (
                int(provider_calls) + 1 > provider_call_limit
                or int(totals[0]) + 1 > total_call_limit
                or int(totals[1]) + cost_microusd > total_cost_limit_microusd
            ):
                return None
            reservation_id = uuid.uuid4().hex
            try:
                conn.execute(
                    "INSERT INTO budget_ledger VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, NULL, "
                    "NULL, NULL, 'RESERVED', ?, NULL)",
                    (
                        reservation_id,
                        day,
                        run_id,
                        provider,
                        attempt_number,
                        input_tokens,
                        output_tokens,
                        cost_microusd,
                        now.astimezone(UTC).isoformat(),
                    ),
                )
            except sqlite3.IntegrityError:
                return None
        return reservation_id

    def reconcile_provider_budget(
        self,
        reservation_id: str,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
        actual_cost_microusd: int | None,
        status: str,
        now: datetime,
    ) -> bool:
        if status not in {"RECONCILED", "USAGE_UNKNOWN"}:
            raise ValueError("Invalid budget reconciliation status")
        with self._conn() as conn:
            cursor = conn.execute(
                "UPDATE budget_ledger SET actual_input_tokens=?, actual_output_tokens=?, "
                "actual_cost_microusd=?, status=?, reconciled_at_utc=? "
                "WHERE reservation_id=? AND status='RESERVED'",
                (
                    input_tokens,
                    output_tokens,
                    actual_cost_microusd,
                    status,
                    now.astimezone(UTC).isoformat(),
                    reservation_id,
                ),
            )
        return cursor.rowcount == 1

    def add_candidate(self, candidate: Candidate) -> bool:
        with self._conn() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO candidates VALUES (?, ?, ?, ?, ?, ?)",
                (
                    candidate.candidate_id,
                    datetime.now(UTC).isoformat(),
                    candidate.symbol,
                    candidate.asset,
                    candidate.horizon_minutes,
                    candidate.model_dump_json(),
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO candidate_revisions VALUES (?, ?, ?, ?)",
                (
                    candidate.candidate_id,
                    candidate.snapshot_id,
                    candidate.observed_at_utc.astimezone(UTC).isoformat(),
                    candidate.model_dump_json(),
                ),
            )
            self._record_revision_identity(conn, candidate)
            return cursor.rowcount == 1

    def add_candidate_with_lifecycle(
        self, candidate: Candidate, initial_event: CandidateLifecycleEvent
    ) -> bool:
        """Atomically create a candidate, revision and its initial lifecycle event."""
        if (
            initial_event.candidate_id != candidate.candidate_id
            or initial_event.snapshot_id != candidate.snapshot_id
            or initial_event.from_state is not None
            or initial_event.to_state.value != "CANDIDATE"
        ):
            raise ValueError("Initial lifecycle event does not match candidate")
        with self._conn() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO candidates VALUES (?, ?, ?, ?, ?, ?)",
                (
                    candidate.candidate_id,
                    datetime.now(UTC).isoformat(),
                    candidate.symbol,
                    candidate.asset,
                    candidate.horizon_minutes,
                    candidate.model_dump_json(),
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO candidate_revisions VALUES (?, ?, ?, ?)",
                (
                    candidate.candidate_id,
                    candidate.snapshot_id,
                    candidate.observed_at_utc.astimezone(UTC).isoformat(),
                    candidate.model_dump_json(),
                ),
            )
            self._record_revision_identity(conn, candidate)
            lifecycle_exists = conn.execute(
                "SELECT 1 FROM candidate_lifecycle_events WHERE candidate_id=? LIMIT 1",
                (candidate.candidate_id,),
            ).fetchone()
            if lifecycle_exists is None:
                conn.execute(
                    "INSERT INTO candidate_lifecycle_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        initial_event.event_id,
                        initial_event.candidate_id,
                        initial_event.snapshot_id,
                        None,
                        initial_event.to_state.value,
                        initial_event.occurred_at_utc.astimezone(UTC).isoformat(),
                        initial_event.reason[:500],
                        initial_event.model_dump_json(),
                    ),
                )
            return cursor.rowcount == 1

    def add_feature_snapshot(self, snapshot: FeatureSnapshot) -> bool:
        with self._conn() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO feature_snapshots VALUES (?, ?, ?, ?, ?)",
                (
                    snapshot.snapshot_id,
                    snapshot.observed_at_utc.astimezone(UTC).isoformat(),
                    snapshot.symbol,
                    snapshot.engine,
                    snapshot.model_dump_json(),
                ),
            )
            return cursor.rowcount == 1

    def feature_snapshot(self, snapshot_id: str) -> FeatureSnapshot | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM feature_snapshots WHERE snapshot_id=?", (snapshot_id,)
            ).fetchone()
        return FeatureSnapshot.model_validate_json(row[0]) if row else None

    def record_candidate_lifecycle(self, event: CandidateLifecycleEvent) -> bool:
        """Atomically append only when the persisted latest state matches ``from_state``."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT to_state, occurred_at_utc FROM candidate_lifecycle_events "
                "WHERE candidate_id=? "
                "ORDER BY occurred_at_utc DESC, event_id DESC LIMIT 1",
                (event.candidate_id,),
            ).fetchone()
            persisted = row[0] if row else None
            expected = event.from_state.value if event.from_state is not None else None
            if persisted != expected:
                return False
            if row is not None and event.occurred_at_utc <= datetime.fromisoformat(row[1]):
                return False
            cursor = conn.execute(
                "INSERT OR IGNORE INTO candidate_lifecycle_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event.event_id,
                    event.candidate_id,
                    event.snapshot_id,
                    event.from_state.value if event.from_state is not None else None,
                    event.to_state.value,
                    event.occurred_at_utc.astimezone(UTC).isoformat(),
                    event.reason[:500],
                    event.model_dump_json(),
                ),
            )
            if cursor.rowcount == 1 and event.to_state.value in {"INVALIDATED", "EXPIRED"}:
                confirmations = conn.execute(
                    "SELECT decision_id, revision_id, destination_id, payload "
                    "FROM notification_outbox WHERE candidate_id=? AND event_type='CONFIRMED'",
                    (event.candidate_id,),
                ).fetchall()
                for decision_id, revision_id, destination_id, payload_json in confirmations:
                    payload = json.loads(payload_json)
                    delivery_key = hashlib.sha256(
                        (
                            f"{decision_id}|{revision_id}|{event.to_state.value}|"
                            f"{event.event_id}|{destination_id}"
                        ).encode()
                    ).hexdigest()
                    outbox_id = hashlib.sha256(f"outbox|{delivery_key}".encode()).hexdigest()
                    now_text = event.occurred_at_utc.astimezone(UTC).isoformat()
                    payload.update(
                        {
                            "event_type": event.to_state.value,
                            "lifecycle_event_id": event.event_id,
                            "lifecycle_reason": event.reason,
                            "lifecycle_at_utc": now_text,
                            "source_event_id": event.source_event_id,
                            "meaning": (
                                "The prior research confirmation is no longer active; this is "
                                "not an order or trading advice."
                            ),
                        }
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO notification_outbox VALUES (?, ?, ?, ?, ?, ?, ?, "
                        "'PENDING', ?, 0, ?, NULL, NULL, 0, NULL, NULL, ?, ?)",
                        (
                            outbox_id,
                            decision_id,
                            event.candidate_id,
                            revision_id,
                            event.to_state.value,
                            destination_id,
                            delivery_key,
                            json.dumps(payload, sort_keys=True, separators=(",", ":")),
                            now_text,
                            now_text,
                            now_text,
                        ),
                    )
            return cursor.rowcount == 1

    def candidate_lifecycle(self, candidate_id: str) -> list[CandidateLifecycleEvent]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM candidate_lifecycle_events "
                "WHERE candidate_id=? ORDER BY occurred_at_utc, event_id",
                (candidate_id,),
            ).fetchall()
        return [CandidateLifecycleEvent.model_validate_json(row[0]) for row in rows]

    def candidate_revisions(self, candidate_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM candidate_revisions "
                "WHERE candidate_id=? ORDER BY observed_at_utc, snapshot_id",
                (candidate_id,),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def active_candidates(self, *, engine: str, symbol: str | None = None) -> list[Candidate]:
        """Return candidates whose latest append-only lifecycle state is CANDIDATE."""
        symbol_filter = "AND c.symbol=?" if symbol is not None else ""
        parameters: tuple[str, ...] = (
            ("CANDIDATE", symbol) if symbol is not None else ("CANDIDATE",)
        )
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT r.payload
                FROM candidates c
                JOIN active_candidate_revisions a ON a.candidate_id=c.candidate_id
                JOIN candidate_revision_identities r ON r.revision_id=a.revision_id
                JOIN candidate_lifecycle_events e
                  ON e.event_id = (
                    SELECT latest.event_id
                    FROM candidate_lifecycle_events latest
                    WHERE latest.candidate_id = c.candidate_id
                    ORDER BY latest.occurred_at_utc DESC, latest.event_id DESC
                    LIMIT 1
                  )
                WHERE e.to_state=? {symbol_filter}
                ORDER BY c.created_at, c.candidate_id
                """,
                parameters,
            ).fetchall()
        candidates = [Candidate.model_validate_json(row[0]) for row in rows]
        return [candidate for candidate in candidates if candidate.engine == engine]

    def save_assessment(
        self, candidate_id: str, provider: str, model_id: str, assessment: AnalystAssessment
    ) -> None:
        if provider not in ("GPT", "Claude"):
            raise ValueError("Unknown analyst provider")
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO analyst_assessments VALUES (?, ?, ?, ?, ?)",
                (
                    candidate_id,
                    provider,
                    model_id,
                    datetime.now(UTC).isoformat(),
                    assessment.model_dump_json(),
                ),
            )

    def assessments(self, candidate_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT provider, model_id, received_at, payload FROM analyst_assessments "
                "WHERE candidate_id=? ORDER BY provider",
                (candidate_id,),
            ).fetchall()
        return [
            {
                "provider": provider,
                "model_id": model_id,
                "received_at": at,
                "assessment": json.loads(payload),
            }
            for provider, model_id, at, payload in rows
        ]

    def add_decision(self, decision: ConsensusResult) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO decisions VALUES (?, ?, ?, ?)",
                (
                    decision.candidate_id,
                    decision.evaluated_at_utc.isoformat(),
                    decision.status.value,
                    decision.model_dump_json(),
                ),
            )

    def set_status(self, service: str, state: str, detail: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO service_status VALUES (?, ?, ?, ?)",
                (service, datetime.now(UTC).isoformat(), state, detail[:500]),
            )

    def get_status(self) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT service, updated_at, state, detail FROM service_status"
            ).fetchall()
        return [
            dict(zip(("service", "updated_at", "state", "detail"), r, strict=True)) for r in rows
        ]

    def latest_feature_snapshot(
        self, engine: str, symbol: str, *, through: datetime
    ) -> FeatureSnapshot | None:
        """Latest persisted evidence, not a newly calculated signal."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM feature_snapshots "
                "WHERE engine=? AND symbol=? AND observed_at_utc<=? "
                "ORDER BY observed_at_utc DESC, snapshot_id DESC LIMIT 1",
                (engine, symbol, through.astimezone(UTC).isoformat()),
            ).fetchone()
        return FeatureSnapshot.model_validate_json(row[0]) if row else None

    def recent_candidates(
        self,
        limit: int = 50,
        offset: int = 0,
        *,
        asset: str | None = None,
        horizon_minutes: int | None = None,
    ) -> list[dict]:
        """Filter before pagination; values are bound SQL parameters."""
        clauses = []
        parameters: list[object] = []
        if asset is not None:
            clauses.append("c.asset=?")
            parameters.append(asset)
        if horizon_minutes is not None:
            clauses.append("c.horizon_minutes=?")
            parameters.append(horizon_minutes)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        parameters.extend((min(max(limit, 1), 200), max(offset, 0)))
        with self._conn() as conn:
            rows = conn.execute(
                f"""
                SELECT r.payload, a.revision_id,
                (
                    SELECT d2.payload FROM consensus_decisions_v2 d2
                    WHERE d2.candidate_id=c.candidate_id AND d2.revision_id=a.revision_id
                    ORDER BY d2.decided_at_utc DESC, d2.decision_id DESC LIMIT 1
                ),
                (
                    SELECT e.to_state FROM candidate_lifecycle_events e
                    WHERE e.candidate_id=c.candidate_id
                    ORDER BY e.occurred_at_utc DESC, e.event_id DESC LIMIT 1
                ),
                (
                    SELECT e.reason FROM candidate_lifecycle_events e
                    WHERE e.candidate_id=c.candidate_id
                    ORDER BY e.occurred_at_utc DESC, e.event_id DESC LIMIT 1
                ),
                (
                    SELECT e.occurred_at_utc FROM candidate_lifecycle_events e
                    WHERE e.candidate_id=c.candidate_id
                    ORDER BY e.occurred_at_utc DESC, e.event_id DESC LIMIT 1
                )
                FROM candidates c
                JOIN active_candidate_revisions a ON a.candidate_id=c.candidate_id
                JOIN candidate_revision_identities r ON r.revision_id=a.revision_id
                {where}
                ORDER BY c.created_at DESC, c.candidate_id DESC LIMIT ? OFFSET ?
            """,
                parameters,
            ).fetchall()
        output = [
            {
                "candidate": json.loads(candidate),
                "candidate_revision_id": revision_id,
                "consensus": json.loads(decision) if decision else None,
                "current_lifecycle_state": lifecycle_state,
                "current_lifecycle_reason": lifecycle_reason,
                "current_lifecycle_at_utc": lifecycle_at,
            }
            for (
                candidate,
                revision_id,
                decision,
                lifecycle_state,
                lifecycle_reason,
                lifecycle_at,
            ) in rows
        ]
        for item in output:
            item["review"] = self.review_summary(
                item["candidate"]["candidate_id"], item["candidate_revision_id"]
            )
        return output

    def review_summary(self, candidate_id: str, revision_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT run_id, status, created_at_utc, deadline_at_utc, envelope_digest "
                "FROM review_runs WHERE candidate_id=? AND revision_id=? "
                "ORDER BY created_at_utc DESC, run_id DESC LIMIT 1",
                (candidate_id, revision_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row[0],
            "status": row[1],
            "created_at_utc": row[2],
            "deadline_at_utc": row[3],
            "envelope_digest": row[4],
            "attempts": self.provider_results(row[0]),
        }

    def budget_status(self, *, now: datetime | None = None) -> dict:
        now = now or datetime.now(UTC)
        day = now.astimezone(UTC).date().isoformat()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(reserved_calls), 0), "
                "COALESCE(SUM(reserved_cost_microusd), 0), "
                "COALESCE(SUM(actual_cost_microusd), 0), "
                "SUM(CASE WHEN status='USAGE_UNKNOWN' THEN 1 ELSE 0 END), "
                "COALESCE(SUM(CASE "
                "WHEN status='RECONCILED' AND actual_cost_microusd IS NOT NULL "
                "THEN actual_cost_microusd ELSE reserved_cost_microusd END), 0) "
                "FROM budget_ledger WHERE day_utc=?",
                (day,),
            ).fetchone()
        return {
            "day_utc": day,
            "reserved_calls": int(row[0] or 0),
            "reserved_cost_microusd": int(row[1] or 0),
            "reported_actual_cost_microusd": int(row[2] or 0),
            "usage_unknown_count": int(row[3] or 0),
            "admission_cost_microusd": int(row[4] or 0),
        }

    def provider_calls_since(self, provider: str, *, since: datetime) -> int:
        """Count durable reservations for one purpose/provider over a rolling window."""
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be timezone aware")
        with self._conn() as conn:
            value = conn.execute(
                "SELECT COALESCE(SUM(reserved_calls), 0) FROM budget_ledger "
                "WHERE provider=? AND created_at_utc>=?",
                (provider, since.astimezone(UTC).isoformat()),
            ).fetchone()[0]
        return int(value or 0)

    def persist_btc_report(
        self,
        report: BTCFiveMinuteReport,
        *,
        destination_id: str,
        parts: tuple[str, ...] | None = None,
        payloads: tuple[TelegramDeliveryPayload, ...] | None = None,
        fallback_payloads: tuple[TelegramDeliveryPayload, ...] = (),
        delivery_enabled: bool,
        revision: str | None = None,
    ) -> BTCFiveMinuteReport:
        """Commit the immutable report and all delivery intents in one transaction."""
        if parts is not None and payloads is not None:
            raise ValueError("Use either legacy parts or typed Telegram payloads, not both")
        selected_payloads = payloads or tuple(
            TelegramDeliveryPayload(
                format_version="btc-telegram-plain-v1",
                payload_type=TelegramPayloadType.PLAIN_TEXT_V1,
                content=text,
            )
            for text in (parts or ())
        )
        if not selected_payloads:
            raise ValueError("A BTC report requires at least one delivery part")
        if fallback_payloads and any(
            payload.payload_type is not TelegramPayloadType.RICH_BLOCKS_V1
            for payload in selected_payloads
        ):
            raise ValueError("Fallback payloads require a rich primary payload")
        payload = json.dumps(report.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        payload_digest = hashlib.sha256(payload.encode()).hexdigest()
        delivery_id = hashlib.sha256(f"{report.report_id}|{destination_id}".encode()).hexdigest()
        now_text = report.generated_at_utc.astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT payload_digest, payload FROM btc_five_minute_reports WHERE report_id=?",
                (report.report_id,),
            ).fetchone()
            if existing is not None:
                if existing[0] != payload_digest or existing[1] != payload:
                    raise ValueError("immutable report conflict")
                return BTCFiveMinuteReport.model_validate_json(existing[1])
            try:
                conn.execute(
                    "INSERT INTO btc_five_minute_reports "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        report.report_id,
                        report.asset,
                        report.symbol,
                        report.cadence_minutes,
                        report.scheduled_close_utc.astimezone(UTC).isoformat(),
                        report.mode.value,
                        revision,
                        report.status.value,
                        now_text,
                        report.evidence_digest,
                        payload_digest,
                        payload,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("immutable report conflict for scheduled slot") from exc
            control = self._btc_alert_control(conn)
            eligible = (
                delivery_enabled
                and control["enabled"]
                and (
                    control["changed_at"] is None
                    or report.scheduled_close_utc > datetime.fromisoformat(control["changed_at"])
                )
            )
            initial = "PENDING" if eligible else "SUPPRESSED"
            conn.execute(
                "INSERT INTO btc_report_deliveries VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    delivery_id,
                    report.report_id,
                    destination_id,
                    initial,
                    len(selected_payloads),
                    now_text,
                    now_text,
                ),
            )
            persisted_payloads = (*selected_payloads, *fallback_payloads)
            for index, delivery_payload in enumerate(persisted_payloads):
                part_status = (
                    initial
                    if index < len(selected_payloads)
                    else "FALLBACK_READY"
                    if eligible
                    else "SUPPRESSED"
                )
                conn.execute(
                    "INSERT INTO btc_report_delivery_parts "
                    "(delivery_id, part_index, text_digest, text, status, updated_at_utc, "
                    "format_version, payload_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        delivery_id,
                        index,
                        hashlib.sha256(delivery_payload.content.encode()).hexdigest(),
                        delivery_payload.content,
                        part_status,
                        now_text,
                        delivery_payload.format_version,
                        delivery_payload.payload_type.value,
                    ),
                )
            conn.execute(
                "INSERT INTO btc_report_schedule_slots "
                "(scheduled_close_utc, status, observed_at_utc, detail, report_id) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(scheduled_close_utc) DO UPDATE SET status=excluded.status, "
                "observed_at_utc=excluded.observed_at_utc, detail=excluded.detail, "
                "report_id=excluded.report_id",
                (
                    report.scheduled_close_utc.astimezone(UTC).isoformat(),
                    report.status.value,
                    now_text,
                    "Immutable report and delivery intent committed",
                    report.report_id,
                ),
            )
        return report

    def append_btc_context_observations(self, observations: list) -> int:
        """Append validated optional context without allowing later revisions to rewrite it."""
        inserted = 0
        with self._conn() as conn:
            for observation in observations:
                payload = json.dumps(
                    observation.model_dump(mode="json"),
                    sort_keys=True,
                    separators=(",", ":"),
                )
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO btc_context_observations VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        observation.observation_id,
                        observation.source,
                        observation.venue,
                        observation.instrument,
                        observation.metric,
                        observation.effective_at_utc.astimezone(UTC).isoformat(),
                        (
                            observation.observed_at_utc.astimezone(UTC).isoformat()
                            if observation.observed_at_utc
                            else None
                        ),
                        observation.received_at_utc.astimezone(UTC).isoformat(),
                        observation.freshness,
                        payload,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def btc_context_as_of(self, cutoff: datetime) -> list[dict]:
        """Latest metric values that were both effective and received by the cutoff."""
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError("cutoff must be timezone aware")
        cutoff_text = cutoff.astimezone(UTC).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM btc_context_observations WHERE received_at_utc<=? "
                "AND effective_at_utc<=? ORDER BY received_at_utc DESC, observation_id DESC",
                (cutoff_text, cutoff_text),
            ).fetchall()
        latest: dict[tuple[str, str], dict] = {}
        for (payload,) in rows:
            value = json.loads(payload)
            latest.setdefault((value["source"], value["metric"]), value)
        return list(latest.values())

    def record_missed_btc_slots(
        self, slots: list[datetime], *, observed_at: datetime, detail: str
    ) -> int:
        """Expose outage gaps without constructing or delivering fake live reports."""
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone aware")
        inserted = 0
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for slot in slots:
                if slot.tzinfo is None or slot.utcoffset() is None:
                    raise ValueError("slots must be timezone aware")
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO btc_report_schedule_slots "
                    "VALUES (?, 'MISSED', ?, ?, NULL)",
                    (
                        slot.astimezone(UTC).isoformat(),
                        observed_at.astimezone(UTC).isoformat(),
                        detail,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def btc_report_schedule_status(self, *, limit: int = 500) -> dict:
        bounded = min(max(limit, 1), 5000)
        with self._conn() as conn:
            counts = conn.execute(
                "SELECT status, COUNT(*) FROM btc_report_schedule_slots GROUP BY status"
            ).fetchall()
            rows = conn.execute(
                "SELECT scheduled_close_utc, status, observed_at_utc, detail, report_id "
                "FROM btc_report_schedule_slots ORDER BY scheduled_close_utc DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            delivery_counts = conn.execute(
                "SELECT status, COUNT(*) FROM btc_report_deliveries GROUP BY status"
            ).fetchall()
            latest = conn.execute(
                "SELECT r.scheduled_close_utc, r.generated_at_utc, d.status, d.updated_at_utc "
                "FROM btc_five_minute_reports r LEFT JOIN btc_report_deliveries d "
                "ON d.report_id=r.report_id ORDER BY r.scheduled_close_utc DESC, "
                "r.generated_at_utc DESC LIMIT 1"
            ).fetchone()
        fields = ("scheduled_close_utc", "status", "observed_at_utc", "detail", "report_id")
        latest_metrics = None
        if latest is not None:
            scheduled = datetime.fromisoformat(latest[0])
            generated = datetime.fromisoformat(latest[1])
            latest_metrics = {
                "scheduled_close_utc": latest[0],
                "generated_at_utc": latest[1],
                "generation_lag_seconds": (generated - scheduled).total_seconds(),
                "delivery_status": latest[2],
                "delivery_updated_at_utc": latest[3],
                "acknowledgment_latency_seconds": (
                    (datetime.fromisoformat(latest[3]) - scheduled).total_seconds()
                    if latest[2] == "ACKNOWLEDGED" and latest[3]
                    else None
                ),
            }
        return {
            "slots": {status: int(count) for status, count in counts},
            "deliveries": {status: int(count) for status, count in delivery_counts},
            "recent": [dict(zip(fields, row, strict=True)) for row in rows],
            "queue_depth": sum(
                count
                for status, count in delivery_counts
                if status in {"PENDING", "RETRY", "CLAIMED"}
            ),
            "latest": latest_metrics,
        }

    def btc_report_for_slot(
        self, scheduled_close: datetime, mode: str, *, revision: str | None = None
    ) -> BTCFiveMinuteReport | None:
        if scheduled_close.tzinfo is None or scheduled_close.utcoffset() is None:
            raise ValueError("scheduled_close must be timezone aware")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM btc_five_minute_reports "
                "WHERE scheduled_close_utc=? AND mode=? AND COALESCE(revision, '')=?",
                (
                    scheduled_close.astimezone(UTC).isoformat(),
                    mode,
                    revision or "",
                ),
            ).fetchone()
        return BTCFiveMinuteReport.model_validate_json(row[0]) if row else None

    def latest_btc_report(self) -> BTCFiveMinuteReport | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM btc_five_minute_reports "
                "ORDER BY scheduled_close_utc DESC, generated_at_utc DESC, report_id DESC LIMIT 1"
            ).fetchone()
        return BTCFiveMinuteReport.model_validate_json(row[0]) if row else None

    def previous_btc_report(self, scheduled_close: datetime) -> BTCFiveMinuteReport | None:
        if scheduled_close.tzinfo is None or scheduled_close.utcoffset() is None:
            raise ValueError("scheduled_close must be timezone aware")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM btc_five_minute_reports WHERE scheduled_close_utc<? "
                "ORDER BY scheduled_close_utc DESC, generated_at_utc DESC, report_id DESC LIMIT 1",
                (scheduled_close.astimezone(UTC).isoformat(),),
            ).fetchone()
        return BTCFiveMinuteReport.model_validate_json(row[0]) if row else None

    def btc_report_at_close(self, scheduled_close: datetime) -> BTCFiveMinuteReport | None:
        if scheduled_close.tzinfo is None or scheduled_close.utcoffset() is None:
            raise ValueError("scheduled_close must be timezone aware")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM btc_five_minute_reports WHERE scheduled_close_utc=? "
                "ORDER BY CASE mode WHEN 'ORIGINAL_LIVE' THEN 0 ELSE 1 END, "
                "generated_at_utc, report_id LIMIT 1",
                (scheduled_close.astimezone(UTC).isoformat(),),
            ).fetchone()
        return BTCFiveMinuteReport.model_validate_json(row[0]) if row else None

    def latest_btc_bias_change(self, through: datetime, current_bias: str) -> datetime | None:
        previous = self.previous_btc_report(through)
        if previous is None:
            return None
        if previous.short_bias != current_bias:
            return through.astimezone(UTC)
        return previous.last_bias_change_utc

    def btc_report_history(self, *, limit: int = 100, offset: int = 0) -> list[BTCFiveMinuteReport]:
        bounded_limit = min(max(limit, 1), 500)
        bounded_offset = max(offset, 0)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM btc_five_minute_reports "
                "ORDER BY scheduled_close_utc DESC, generated_at_utc DESC, report_id DESC "
                "LIMIT ? OFFSET ?",
                (bounded_limit, bounded_offset),
            ).fetchall()
        return [BTCFiveMinuteReport.model_validate_json(row[0]) for row in rows]

    def btc_report_delivery(self, report_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT delivery_id, destination_id, status, total_parts, created_at_utc, "
                "updated_at_utc, last_error FROM btc_report_deliveries WHERE report_id=?",
                (report_id,),
            ).fetchone()
            if row is None:
                return None
            part_rows = conn.execute(
                "SELECT part_index, text_digest, status, attempts, retry_at_utc, receipt_id, "
                "last_error, updated_at_utc, format_version, payload_type "
                "FROM btc_report_delivery_parts "
                "WHERE delivery_id=? ORDER BY part_index",
                (row[0],),
            ).fetchall()
        part_fields = (
            "part_index",
            "text_digest",
            "status",
            "attempts",
            "retry_at_utc",
            "receipt_id",
            "last_error",
            "updated_at_utc",
            "format_version",
            "payload_type",
        )
        persisted_parts = [dict(zip(part_fields, part, strict=True)) for part in part_rows]
        fallback_active = any(part["status"] == "FORMAT_REJECTED" for part in persisted_parts)
        if fallback_active:
            active_parts = [part for part in persisted_parts if part["status"] != "FORMAT_REJECTED"]
            alternatives = [part for part in persisted_parts if part["status"] == "FORMAT_REJECTED"]
        else:
            active_parts = persisted_parts[: int(row[3])]
            alternatives = persisted_parts[int(row[3]) :]

        exposed_parts = []
        for ordinal, part in enumerate(active_parts):
            exposed = dict(part)
            exposed["storage_part_index"] = exposed["part_index"]
            exposed["part_index"] = ordinal
            exposed_parts.append(exposed)
        audit_alternatives = []
        for part in alternatives:
            alternative = dict(part)
            alternative["storage_part_index"] = alternative.pop("part_index")
            audit_alternatives.append(alternative)

        return {
            "delivery_id": row[0],
            "report_id": report_id,
            "destination_id": row[1],
            "status": row[2],
            "total_parts": len(exposed_parts),
            "created_at_utc": row[4],
            "updated_at_utc": row[5],
            "last_error": row[6],
            "parts": exposed_parts,
            "audit_alternatives": audit_alternatives,
        }

    @staticmethod
    def _btc_alert_control(conn: sqlite3.Connection) -> dict:
        enabled, changed_at, revision = conn.execute(
            "SELECT enabled, changed_at, revision FROM btc_alert_control WHERE id=1"
        ).fetchone()
        return {"enabled": bool(enabled), "changed_at": changed_at, "revision": revision}

    def btc_alert_control(self) -> dict:
        with self._conn() as conn:
            return self._btc_alert_control(conn)

    def set_btc_alerts_enabled(self, enabled: bool, *, now: datetime) -> dict:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            control = self._btc_alert_control(conn)
            if control["enabled"] == enabled:
                return control
            stamp = now.astimezone(UTC).isoformat()
            conn.execute(
                "UPDATE btc_alert_control SET enabled=?, changed_at=?, revision=revision+1",
                (enabled, stamp),
            )
            if not enabled:
                conn.execute(
                    "UPDATE btc_report_delivery_parts SET status='SUPPRESSED', "
                    "retry_at_utc=NULL, lease_expires_at_utc=NULL, updated_at_utc=? "
                    "WHERE status IN ('PENDING','RETRY','CLAIMED','FALLBACK_READY')",
                    (stamp,),
                )
                conn.execute(
                    "UPDATE btc_report_deliveries SET status='SUPPRESSED', updated_at_utc=? "
                    "WHERE status IN ('PENDING','RETRY')",
                    (stamp,),
                )
            return self._btc_alert_control(conn)

    def btc_part_can_send(self, part: dict) -> bool:
        # Stop may cancel an existing lease between claim and transport admission.
        with self._conn() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM btc_report_delivery_parts WHERE delivery_id=? AND part_index=? "
                    "AND status='CLAIMED' AND lease_owner=?",
                    (part["delivery_id"], part["part_index"], part["owner"]),
                ).fetchone()
                is not None
            )

    def claim_btc_report_part(
        self, owner: str, *, now: datetime, lease_seconds: int
    ) -> dict | None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone aware")
        now_text = now.astimezone(UTC).isoformat()
        lease_text = (now + timedelta(seconds=lease_seconds)).astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._btc_alert_control(conn)["enabled"]:
                return None
            row = conn.execute(
                "SELECT p.delivery_id, p.part_index, p.text, p.attempts, d.destination_id, "
                "p.format_version, p.payload_type "
                "FROM btc_report_delivery_parts p "
                "JOIN btc_report_deliveries d ON d.delivery_id=p.delivery_id "
                "WHERE ((p.status IN ('PENDING','RETRY') AND "
                "(p.retry_at_utc IS NULL OR p.retry_at_utc<=?)) OR "
                "(p.status='CLAIMED' AND p.lease_expires_at_utc<?)) "
                "AND NOT EXISTS (SELECT 1 FROM btc_report_delivery_parts prior "
                "WHERE prior.delivery_id=p.delivery_id AND prior.part_index<p.part_index "
                "AND prior.status NOT IN ('ACKNOWLEDGED','FORMAT_REJECTED')) "
                "ORDER BY d.created_at_utc, p.delivery_id, p.part_index LIMIT 1",
                (now_text, now_text),
            ).fetchone()
            if row is None:
                return None
            updated = conn.execute(
                "UPDATE btc_report_delivery_parts SET status='CLAIMED', lease_owner=?, "
                "lease_expires_at_utc=?, updated_at_utc=? WHERE delivery_id=? AND part_index=? "
                "AND ((status IN ('PENDING','RETRY') AND "
                "(retry_at_utc IS NULL OR retry_at_utc<=?)) OR "
                "(status='CLAIMED' AND lease_expires_at_utc<?))",
                (owner, lease_text, now_text, row[0], row[1], now_text, now_text),
            )
            if updated.rowcount != 1:
                return None
        return {
            "delivery_id": row[0],
            "part_index": row[1],
            "text": row[2],
            "attempts": row[3],
            "destination_id": row[4],
            "format_version": row[5],
            "payload_type": row[6],
            "owner": owner,
        }

    def activate_btc_report_fallback(self, part: dict, *, now: datetime, error: str) -> bool:
        """Activate pre-persisted HTML only after a definitive rich-format rejection."""
        now_text = now.astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT status, payload_type FROM btc_report_delivery_parts "
                "WHERE delivery_id=? AND part_index=? AND lease_owner=?",
                (part["delivery_id"], part["part_index"], part["owner"]),
            ).fetchone()
            if current is None:
                raise ValueError("BTC report delivery lease was lost")
            if current[0] == "SUPPRESSED" or not self._btc_alert_control(conn)["enabled"]:
                return False
            if current != ("CLAIMED", TelegramPayloadType.RICH_BLOCKS_V1.value):
                raise ValueError("Only a claimed rich payload can activate compatibility fallback")
            fallback_count = conn.execute(
                "SELECT COUNT(*) FROM btc_report_delivery_parts "
                "WHERE delivery_id=? AND status='FALLBACK_READY'",
                (part["delivery_id"],),
            ).fetchone()[0]
            terminal_status = "FORMAT_REJECTED" if fallback_count else "FAILED"
            conn.execute(
                "UPDATE btc_report_delivery_parts SET status=?, attempts=attempts+1, "
                "lease_owner=NULL, lease_expires_at_utc=NULL, last_error=?, updated_at_utc=? "
                "WHERE delivery_id=? AND part_index=? AND status='CLAIMED' AND lease_owner=?",
                (
                    terminal_status,
                    error,
                    now_text,
                    part["delivery_id"],
                    part["part_index"],
                    part["owner"],
                ),
            )
            if fallback_count:
                conn.execute(
                    "UPDATE btc_report_delivery_parts SET status='PENDING', updated_at_utc=? "
                    "WHERE delivery_id=? AND status='FALLBACK_READY'",
                    (now_text, part["delivery_id"]),
                )
            conn.execute(
                "UPDATE btc_report_deliveries SET status=?, total_parts=?, updated_at_utc=?, "
                "last_error=? WHERE delivery_id=?",
                (
                    "PENDING" if fallback_count else "FAILED",
                    fallback_count or 1,
                    now_text,
                    error,
                    part["delivery_id"],
                ),
            )
            return bool(fallback_count)

    def finish_btc_report_part(
        self,
        part: dict,
        *,
        status: str,
        now: datetime,
        retry_at: datetime | None = None,
        receipt_id: str | None = None,
        error: str | None = None,
    ) -> None:
        allowed = {"ACKNOWLEDGED", "RETRY", "FAILED", "RECEIPT_UNKNOWN"}
        if status not in allowed:
            raise ValueError("Unsupported BTC report delivery status")
        now_text = now.astimezone(UTC).isoformat()
        retry_text = retry_at.astimezone(UTC).isoformat() if retry_at else None
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # An admitted request can finish after Stop. Retain its receipt, but
            # never requeue a transient failure from a cancelled lease.
            if (
                status == "RETRY"
                and conn.execute(
                    "SELECT 1 FROM btc_report_delivery_parts WHERE delivery_id=? AND part_index=? "
                    "AND status='SUPPRESSED' AND lease_owner=?",
                    (part["delivery_id"], part["part_index"], part["owner"]),
                ).fetchone()
            ):
                status, retry_text = "SUPPRESSED", None
            updated = conn.execute(
                "UPDATE btc_report_delivery_parts SET status=?, attempts=attempts+1, "
                "retry_at_utc=?, lease_owner=NULL, lease_expires_at_utc=NULL, receipt_id=?, "
                "last_error=?, updated_at_utc=? WHERE delivery_id=? AND part_index=? "
                "AND status IN ('CLAIMED','SUPPRESSED') AND lease_owner=?",
                (
                    status,
                    retry_text,
                    receipt_id,
                    error,
                    now_text,
                    part["delivery_id"],
                    part["part_index"],
                    part["owner"],
                ),
            )
            if updated.rowcount != 1:
                raise ValueError("BTC report delivery lease was lost")
            states = [
                row[0]
                for row in conn.execute(
                    "SELECT status FROM btc_report_delivery_parts WHERE delivery_id=?",
                    (part["delivery_id"],),
                ).fetchall()
            ]
            active_states = [
                item for item in states if item not in {"FALLBACK_READY", "FORMAT_REJECTED"}
            ]
            if active_states and all(item == "ACKNOWLEDGED" for item in active_states):
                aggregate = "ACKNOWLEDGED"
            elif "RECEIPT_UNKNOWN" in active_states:
                aggregate = "RECEIPT_UNKNOWN"
            elif "FAILED" in active_states:
                aggregate = "FAILED"
            elif "SUPPRESSED" in active_states:
                aggregate = "SUPPRESSED"
            elif "RETRY" in active_states:
                aggregate = "RETRY"
            else:
                aggregate = "PENDING"
            conn.execute(
                "UPDATE btc_report_deliveries SET status=?, updated_at_utc=?, last_error=? "
                "WHERE delivery_id=?",
                (aggregate, now_text, error, part["delivery_id"]),
            )

    def persist_btc_ten_minute_report(
        self,
        report: BTCTenMinuteReport,
        *,
        destination_id: str,
        payloads: tuple[TelegramDeliveryPayload, ...],
        delivery_enabled: bool,
        revision: str | None = None,
    ) -> BTCTenMinuteReport:
        """Atomically persist one immutable 10m report and its exact delivery intent."""
        if not payloads:
            raise ValueError("A BTC ten-minute report requires at least one delivery part")
        payload = json.dumps(report.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        payload_digest = hashlib.sha256(payload.encode()).hexdigest()
        delivery_id = hashlib.sha256(
            f"btc-10m|{report.report_id}|{destination_id}".encode()
        ).hexdigest()
        now_text = report.generated_at_utc.astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT payload_digest, payload FROM btc_ten_minute_reports WHERE report_id=?",
                (report.report_id,),
            ).fetchone()
            if existing is not None:
                if existing[0] != payload_digest or existing[1] != payload:
                    existing_report = BTCTenMinuteReport.model_validate_json(existing[1])
                    # A concurrent worker can observe the same immutable facts a few
                    # milliseconds later. generated_at is operational metadata, not
                    # evidence; converge on the first durable copy while retaining
                    # conflict detection for every semantic field.
                    normalized = report.model_copy(
                        update={"generated_at_utc": existing_report.generated_at_utc}
                    )
                    if normalized != existing_report:
                        raise ValueError("immutable BTC ten-minute report conflict")
                return BTCTenMinuteReport.model_validate_json(existing[1])
            try:
                conn.execute(
                    "INSERT INTO btc_ten_minute_reports "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        report.report_id,
                        report.asset,
                        report.symbol,
                        report.cadence_minutes,
                        report.scheduled_close_utc.astimezone(UTC).isoformat(),
                        report.mode.value,
                        revision,
                        report.status.value,
                        now_text,
                        report.evidence_digest,
                        payload_digest,
                        payload,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("immutable BTC ten-minute report conflict for slot") from exc
            enabled, changed_at, _ = conn.execute(
                "SELECT enabled, changed_at, revision FROM btc_ten_minute_alert_control WHERE id=1"
            ).fetchone()
            eligible = (
                delivery_enabled
                and bool(enabled)
                and (
                    changed_at is None
                    or report.scheduled_close_utc > datetime.fromisoformat(changed_at)
                )
            )
            initial = "PENDING" if eligible else "SUPPRESSED"
            conn.execute(
                "INSERT INTO btc_ten_minute_deliveries VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    delivery_id,
                    report.report_id,
                    destination_id,
                    initial,
                    len(payloads),
                    now_text,
                    now_text,
                ),
            )
            for index, item in enumerate(payloads):
                conn.execute(
                    "INSERT INTO btc_ten_minute_delivery_parts "
                    "(delivery_id, part_index, text_digest, text, format_version, payload_type, "
                    "status, updated_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        delivery_id,
                        index,
                        hashlib.sha256(item.content.encode()).hexdigest(),
                        item.content,
                        item.format_version,
                        item.payload_type.value,
                        initial,
                        now_text,
                    ),
                )
            if report.mode is BTCTenMinuteMode.ORIGINAL_LIVE:
                conn.execute(
                    "INSERT INTO btc_ten_minute_schedule_slots "
                    "(scheduled_close_utc, status, observed_at_utc, detail, report_id) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(scheduled_close_utc) DO UPDATE SET status=excluded.status, "
                    "observed_at_utc=excluded.observed_at_utc, detail=excluded.detail, "
                    "report_id=excluded.report_id",
                    (
                        report.scheduled_close_utc.astimezone(UTC).isoformat(),
                        report.status.value,
                        now_text,
                        "Immutable ten-minute report and delivery intent committed",
                        report.report_id,
                    ),
                )
        return report

    def claim_btc_ten_minute_narration(
        self,
        *,
        report_id: str,
        scheduled_close: datetime,
        evidence_digest: str,
        request_digest: str,
        owner: str,
        now: datetime,
        deadline: datetime,
        requested_model: str,
    ) -> bool:
        """One immutable paid-dispatch claim per slot; ambiguous claims are never retried."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT evidence_digest, request_digest, state FROM "
                "btc_ten_minute_narration_claims WHERE report_id=?",
                (report_id,),
            ).fetchone()
            if row is not None:
                if row[0] != evidence_digest or row[1] != request_digest:
                    raise ValueError("conflicting BTC ten-minute narration claim")
                return False
            try:
                conn.execute(
                    "INSERT INTO btc_ten_minute_narration_claims "
                    "(report_id, scheduled_close_utc, evidence_digest, request_digest, state, "
                    "owner, claimed_at_utc, deadline_utc, provider, requested_model) "
                    "VALUES (?, ?, ?, ?, 'CLAIMED', ?, ?, ?, 'OPENAI_REPORT_NARRATION', ?)",
                    (
                        report_id,
                        scheduled_close.astimezone(UTC).isoformat(),
                        evidence_digest,
                        request_digest,
                        owner,
                        now.astimezone(UTC).isoformat(),
                        deadline.astimezone(UTC).isoformat(),
                        requested_model,
                    ),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def finish_btc_ten_minute_narration(
        self,
        *,
        report_id: str,
        owner: str,
        state: str,
        now: datetime,
        returned_model: str | None = None,
        response_id: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        actual_cost_microusd: int | None = None,
        failure_code: str | None = None,
    ) -> bool:
        allowed = {
            "SUCCEEDED",
            "BUDGET_DENIED",
            "TIMEOUT",
            "REFUSED",
            "INVALID_OUTPUT",
            "DISPATCH_UNKNOWN",
        }
        if state not in allowed:
            raise ValueError("unsupported BTC ten-minute narration state")
        with self._conn() as conn:
            cursor = conn.execute(
                "UPDATE btc_ten_minute_narration_claims SET state=?, completed_at_utc=?, "
                "returned_model=?, response_id=?, input_tokens=?, output_tokens=?, "
                "actual_cost_microusd=?, failure_code=? WHERE report_id=? AND owner=? "
                "AND state='CLAIMED'",
                (
                    state,
                    now.astimezone(UTC).isoformat(),
                    returned_model,
                    response_id,
                    input_tokens,
                    output_tokens,
                    actual_cost_microusd,
                    failure_code,
                    report_id,
                    owner,
                ),
            )
        return cursor.rowcount == 1

    def btc_ten_minute_narration_claim(self, report_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT report_id, scheduled_close_utc, evidence_digest, request_digest, state, "
                "claimed_at_utc, deadline_utc, completed_at_utc, provider, requested_model, "
                "returned_model, response_id, input_tokens, output_tokens, "
                "actual_cost_microusd, failure_code FROM btc_ten_minute_narration_claims "
                "WHERE report_id=?",
                (report_id,),
            ).fetchone()
        if row is None:
            return None
        fields = (
            "report_id",
            "scheduled_close_utc",
            "evidence_digest",
            "request_digest",
            "state",
            "claimed_at_utc",
            "deadline_utc",
            "completed_at_utc",
            "provider",
            "requested_model",
            "returned_model",
            "response_id",
            "input_tokens",
            "output_tokens",
            "actual_cost_microusd",
            "failure_code",
        )
        return dict(zip(fields, row, strict=True))

    def btc_ten_minute_report_for_slot(
        self, scheduled_close: datetime, mode: str, *, revision: str | None = None
    ) -> BTCTenMinuteReport | None:
        if scheduled_close.tzinfo is None or scheduled_close.utcoffset() is None:
            raise ValueError("scheduled_close must be timezone aware")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM btc_ten_minute_reports "
                "WHERE scheduled_close_utc=? AND mode=? AND COALESCE(revision, '')=?",
                (scheduled_close.astimezone(UTC).isoformat(), mode, revision or ""),
            ).fetchone()
        return BTCTenMinuteReport.model_validate_json(row[0]) if row else None

    def latest_btc_ten_minute_report(
        self, *, mode: str = BTCTenMinuteMode.ORIGINAL_LIVE.value
    ) -> BTCTenMinuteReport | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM btc_ten_minute_reports WHERE mode=? "
                "ORDER BY scheduled_close_utc DESC, generated_at_utc DESC, report_id DESC LIMIT 1",
                (mode,),
            ).fetchone()
        return BTCTenMinuteReport.model_validate_json(row[0]) if row else None

    def previous_btc_ten_minute_report(
        self,
        scheduled_close: datetime,
        *,
        mode: str = BTCTenMinuteMode.ORIGINAL_LIVE.value,
        revision: str | None = None,
    ) -> BTCTenMinuteReport | None:
        if scheduled_close.tzinfo is None or scheduled_close.utcoffset() is None:
            raise ValueError("scheduled_close must be timezone aware")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT payload FROM btc_ten_minute_reports WHERE scheduled_close_utc<? "
                "AND mode=? AND COALESCE(revision, '')=? ORDER BY scheduled_close_utc DESC, "
                "generated_at_utc DESC, report_id DESC LIMIT 1",
                (
                    scheduled_close.astimezone(UTC).isoformat(),
                    mode,
                    revision or "",
                ),
            ).fetchone()
        return BTCTenMinuteReport.model_validate_json(row[0]) if row else None

    def btc_ten_minute_report_history(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        mode: str = BTCTenMinuteMode.ORIGINAL_LIVE.value,
    ) -> list[BTCTenMinuteReport]:
        bounded_limit = min(max(limit, 1), 500)
        bounded_offset = max(offset, 0)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM btc_ten_minute_reports WHERE mode=? "
                "ORDER BY scheduled_close_utc DESC, generated_at_utc DESC, report_id DESC "
                "LIMIT ? OFFSET ?",
                (mode, bounded_limit, bounded_offset),
            ).fetchall()
        return [BTCTenMinuteReport.model_validate_json(row[0]) for row in rows]

    def btc_ten_minute_report_delivery(self, report_id: str) -> dict | None:
        """Return durable 10m delivery metadata without exposing message text."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT delivery_id, destination_id, status, total_parts, created_at_utc, "
                "updated_at_utc, last_error FROM btc_ten_minute_deliveries WHERE report_id=?",
                (report_id,),
            ).fetchone()
            if row is None:
                return None
            part_rows = conn.execute(
                "SELECT part_index, text_digest, status, attempts, retry_at_utc, receipt_id, "
                "last_error, updated_at_utc, format_version, payload_type "
                "FROM btc_ten_minute_delivery_parts WHERE delivery_id=? ORDER BY part_index",
                (row[0],),
            ).fetchall()
        part_fields = (
            "part_index",
            "text_digest",
            "status",
            "attempts",
            "retry_at_utc",
            "receipt_id",
            "last_error",
            "updated_at_utc",
            "format_version",
            "payload_type",
        )
        return {
            "delivery_id": row[0],
            "report_id": report_id,
            "destination_id": row[1],
            "status": row[2],
            "total_parts": row[3],
            "created_at_utc": row[4],
            "updated_at_utc": row[5],
            "last_error": row[6],
            "parts": [dict(zip(part_fields, part, strict=True)) for part in part_rows],
        }

    def record_missed_btc_ten_minute_slots(
        self, slots: list[datetime], *, observed_at: datetime, detail: str
    ) -> int:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone aware")
        inserted = 0
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for slot in slots:
                if slot.tzinfo is None or slot.utcoffset() is None:
                    raise ValueError("slots must be timezone aware")
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO btc_ten_minute_schedule_slots "
                    "VALUES (?, 'MISSED', ?, ?, NULL)",
                    (
                        slot.astimezone(UTC).isoformat(),
                        observed_at.astimezone(UTC).isoformat(),
                        detail,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def btc_ten_minute_slot_is_missed(self, scheduled_close: datetime) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT status FROM btc_ten_minute_schedule_slots WHERE scheduled_close_utc=?",
                (scheduled_close.astimezone(UTC).isoformat(),),
            ).fetchone()
        return bool(row and row[0] == "MISSED")

    def btc_ten_minute_report_status(self, *, limit: int = 500) -> dict:
        bounded = min(max(limit, 1), 5000)
        with self._conn() as conn:
            counts = conn.execute(
                "SELECT status, COUNT(*) FROM btc_ten_minute_schedule_slots GROUP BY status"
            ).fetchall()
            rows = conn.execute(
                "SELECT scheduled_close_utc, status, observed_at_utc, detail, report_id "
                "FROM btc_ten_minute_schedule_slots ORDER BY scheduled_close_utc DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            delivery_counts = conn.execute(
                "SELECT d.status, COUNT(*) FROM btc_ten_minute_deliveries d "
                "JOIN btc_ten_minute_reports r ON r.report_id=d.report_id "
                "WHERE r.mode=? GROUP BY d.status",
                (BTCTenMinuteMode.ORIGINAL_LIVE.value,),
            ).fetchall()
            latest = conn.execute(
                "SELECT r.scheduled_close_utc, r.generated_at_utc, d.status, d.updated_at_utc, "
                "r.payload FROM btc_ten_minute_reports r LEFT JOIN btc_ten_minute_deliveries d "
                "ON d.report_id=r.report_id WHERE r.mode=? "
                "ORDER BY r.scheduled_close_utc DESC, r.generated_at_utc DESC LIMIT 1",
                (BTCTenMinuteMode.ORIGINAL_LIVE.value,),
            ).fetchone()
        fields = ("scheduled_close_utc", "status", "observed_at_utc", "detail", "report_id")
        latest_metrics = None
        if latest is not None:
            scheduled = datetime.fromisoformat(latest[0])
            generated = datetime.fromisoformat(latest[1])
            report = json.loads(latest[4])
            latest_metrics = {
                "scheduled_close_utc": latest[0],
                "generated_at_utc": latest[1],
                "generation_lag_seconds": (generated - scheduled).total_seconds(),
                "delivery_status": latest[2],
                "delivery_updated_at_utc": latest[3],
                "current_original_id": report.get("current_original_id"),
                "market_cutoff_utc": report.get("market_cutoff_utc"),
                "evidence_availability_cutoff_utc": report.get("evidence_availability_cutoff_utc"),
                "missing_baseline": report.get("baseline_original_id") is None,
                "missing_intermediate": report.get("intermediate_original_id") is None,
                "narration": report.get("narration"),
            }
        return {
            "slots": {status: int(count) for status, count in counts},
            "deliveries": {status: int(count) for status, count in delivery_counts},
            "recent": [dict(zip(fields, row, strict=True)) for row in rows],
            "queue_depth": sum(
                count
                for status, count in delivery_counts
                if status in {"PENDING", "RETRY", "CLAIMED"}
            ),
            "latest": latest_metrics,
            "alerts": self.btc_ten_minute_alert_control(),
        }

    @staticmethod
    def _btc_ten_minute_alert_control(conn: sqlite3.Connection) -> dict:
        enabled, changed_at, revision = conn.execute(
            "SELECT enabled, changed_at, revision FROM btc_ten_minute_alert_control WHERE id=1"
        ).fetchone()
        return {"enabled": bool(enabled), "changed_at": changed_at, "revision": revision}

    def btc_ten_minute_alert_control(self) -> dict:
        with self._conn() as conn:
            return self._btc_ten_minute_alert_control(conn)

    def set_btc_ten_minute_alerts_enabled(self, enabled: bool, *, now: datetime) -> dict:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            control = self._btc_ten_minute_alert_control(conn)
            if control["enabled"] == enabled:
                return control
            stamp = now.astimezone(UTC).isoformat()
            conn.execute(
                "UPDATE btc_ten_minute_alert_control SET enabled=?, changed_at=?, "
                "revision=revision+1 WHERE id=1",
                (enabled, stamp),
            )
            if not enabled:
                conn.execute(
                    "UPDATE btc_ten_minute_delivery_parts SET status='SUPPRESSED', "
                    "retry_at_utc=NULL, lease_expires_at_utc=NULL, updated_at_utc=? "
                    "WHERE status IN ('PENDING','RETRY','CLAIMED')",
                    (stamp,),
                )
                conn.execute(
                    "UPDATE btc_ten_minute_deliveries SET status='SUPPRESSED', updated_at_utc=? "
                    "WHERE status IN ('PENDING','RETRY')",
                    (stamp,),
                )
            return self._btc_ten_minute_alert_control(conn)

    def btc_ten_minute_part_can_send(self, part: dict) -> bool:
        with self._conn() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM btc_ten_minute_delivery_parts WHERE delivery_id=? "
                    "AND part_index=? AND status='CLAIMED' AND lease_owner=?",
                    (part["delivery_id"], part["part_index"], part["owner"]),
                ).fetchone()
                is not None
            )

    def claim_btc_ten_minute_report_part(
        self, owner: str, *, now: datetime, lease_seconds: int
    ) -> dict | None:
        now_text = now.astimezone(UTC).isoformat()
        lease_text = (now + timedelta(seconds=lease_seconds)).astimezone(UTC).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._btc_ten_minute_alert_control(conn)["enabled"]:
                return None
            row = conn.execute(
                "SELECT p.delivery_id, p.part_index, p.text, p.attempts, d.destination_id, "
                "p.format_version, p.payload_type FROM btc_ten_minute_delivery_parts p "
                "JOIN btc_ten_minute_deliveries d ON d.delivery_id=p.delivery_id "
                "WHERE ((p.status IN ('PENDING','RETRY') AND "
                "(p.retry_at_utc IS NULL OR p.retry_at_utc<=?)) OR "
                "(p.status='CLAIMED' AND p.lease_expires_at_utc<?)) "
                "AND NOT EXISTS (SELECT 1 FROM btc_ten_minute_delivery_parts prior "
                "WHERE prior.delivery_id=p.delivery_id AND prior.part_index<p.part_index "
                "AND prior.status!='ACKNOWLEDGED') "
                "ORDER BY d.created_at_utc, p.delivery_id, p.part_index LIMIT 1",
                (now_text, now_text),
            ).fetchone()
            if row is None:
                return None
            updated = conn.execute(
                "UPDATE btc_ten_minute_delivery_parts SET status='CLAIMED', lease_owner=?, "
                "lease_expires_at_utc=?, updated_at_utc=? WHERE delivery_id=? AND part_index=? "
                "AND ((status IN ('PENDING','RETRY') AND "
                "(retry_at_utc IS NULL OR retry_at_utc<=?)) OR "
                "(status='CLAIMED' AND lease_expires_at_utc<?))",
                (owner, lease_text, now_text, row[0], row[1], now_text, now_text),
            )
            if updated.rowcount != 1:
                return None
        return {
            "delivery_id": row[0],
            "part_index": row[1],
            "text": row[2],
            "attempts": row[3],
            "destination_id": row[4],
            "format_version": row[5],
            "payload_type": row[6],
            "owner": owner,
        }

    def finish_btc_ten_minute_report_part(
        self,
        part: dict,
        *,
        status: str,
        now: datetime,
        retry_at: datetime | None = None,
        receipt_id: str | None = None,
        error: str | None = None,
    ) -> None:
        if status not in {"ACKNOWLEDGED", "RETRY", "FAILED", "RECEIPT_UNKNOWN"}:
            raise ValueError("Unsupported BTC ten-minute delivery status")
        now_text = now.astimezone(UTC).isoformat()
        retry_text = retry_at.astimezone(UTC).isoformat() if retry_at else None
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if (
                status == "RETRY"
                and conn.execute(
                    "SELECT 1 FROM btc_ten_minute_delivery_parts WHERE delivery_id=? "
                    "AND part_index=? AND status='SUPPRESSED' AND lease_owner=?",
                    (part["delivery_id"], part["part_index"], part["owner"]),
                ).fetchone()
            ):
                status, retry_text = "SUPPRESSED", None
            updated = conn.execute(
                "UPDATE btc_ten_minute_delivery_parts SET status=?, attempts=attempts+1, "
                "retry_at_utc=?, lease_owner=NULL, lease_expires_at_utc=NULL, receipt_id=?, "
                "last_error=?, updated_at_utc=? WHERE delivery_id=? AND part_index=? "
                "AND status IN ('CLAIMED','SUPPRESSED') AND lease_owner=?",
                (
                    status,
                    retry_text,
                    receipt_id,
                    error,
                    now_text,
                    part["delivery_id"],
                    part["part_index"],
                    part["owner"],
                ),
            )
            if updated.rowcount != 1:
                raise ValueError("BTC ten-minute delivery lease was lost")
            states = [
                row[0]
                for row in conn.execute(
                    "SELECT status FROM btc_ten_minute_delivery_parts WHERE delivery_id=?",
                    (part["delivery_id"],),
                ).fetchall()
            ]
            if states and all(item == "ACKNOWLEDGED" for item in states):
                aggregate = "ACKNOWLEDGED"
            elif "RECEIPT_UNKNOWN" in states:
                aggregate = "RECEIPT_UNKNOWN"
            elif "FAILED" in states:
                aggregate = "FAILED"
            elif "SUPPRESSED" in states:
                aggregate = "SUPPRESSED"
            elif "RETRY" in states:
                aggregate = "RETRY"
            else:
                aggregate = "PENDING"
            conn.execute(
                "UPDATE btc_ten_minute_deliveries SET status=?, updated_at_utc=?, last_error=? "
                "WHERE delivery_id=?",
                (aggregate, now_text, error, part["delivery_id"]),
            )

    def queue_status(self, *, now: datetime | None = None) -> dict:
        now = now or datetime.now(UTC)
        now_text = now.astimezone(UTC).isoformat()
        with self._conn() as conn:
            review_rows = conn.execute(
                "SELECT status, COUNT(*) FROM review_jobs GROUP BY status"
            ).fetchall()
            stale_review_leases = conn.execute(
                "SELECT COUNT(*) FROM review_jobs WHERE status='CLAIMED' "
                "AND lease_expires_at_utc<?",
                (now_text,),
            ).fetchone()[0]
            alert_rows = conn.execute(
                "SELECT status, COUNT(*) FROM notification_outbox GROUP BY status"
            ).fetchall()
            stale_alert_leases = conn.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE status='CLAIMED' "
                "AND lease_expires_at_utc<?",
                (now_text,),
            ).fetchone()[0]
            btc_report_rows = conn.execute(
                "SELECT status, COUNT(*) FROM btc_report_deliveries GROUP BY status"
            ).fetchall()
            stale_btc_report_leases = conn.execute(
                "SELECT COUNT(*) FROM btc_report_delivery_parts WHERE status='CLAIMED' "
                "AND lease_expires_at_utc<?",
                (now_text,),
            ).fetchone()[0]
        return {
            "review_jobs": {status: int(count) for status, count in review_rows},
            "stale_review_leases": int(stale_review_leases),
            "alert_items": {status: int(count) for status, count in alert_rows},
            "stale_alert_leases": int(stale_alert_leases),
            "btc_report_deliveries": {status: int(count) for status, count in btc_report_rows},
            "stale_btc_report_leases": int(stale_btc_report_leases),
        }

    def migration_ids(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT migration_id FROM schema_migrations ORDER BY migration_id"
            ).fetchall()
        return [row[0] for row in rows]

    def backup_to(self, destination: Path) -> None:
        """Create a transactionally consistent SQLite backup and verify its integrity."""
        destination = Path(destination).resolve()
        source = self.path.resolve()
        if destination == source:
            raise ValueError("Backup destination must differ from the live database")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as source_conn, sqlite3.connect(destination) as backup_conn:
            source_conn.backup(backup_conn)
            result = backup_conn.execute("PRAGMA integrity_check").fetchone()
            if result is None or result[0] != "ok":
                raise RuntimeError("SQLite backup integrity check failed")

    def last_engine_states(self, engines: list[EngineDescriptor]) -> list[dict]:
        output: list[dict] = []
        with self._conn() as conn:
            for engine in engines:
                row = conn.execute(
                    "SELECT state, updated_at, detail FROM service_status WHERE service=?",
                    (engine.id,),
                ).fetchone()
                symbol_row = conn.execute(
                    "SELECT symbol FROM feature_snapshots WHERE engine=? "
                    "ORDER BY observed_at_utc DESC, snapshot_id DESC LIMIT 1",
                    (engine.id,),
                ).fetchone()
                if symbol_row:
                    engine.symbol = symbol_row[0]
                item = engine.model_dump()
                if row:
                    engine.state = row[0]
                    item = engine.model_dump()
                    item["updated_at_utc"] = row[1]
                    item["detail"] = row[2]
                output.append(item)
        return output
