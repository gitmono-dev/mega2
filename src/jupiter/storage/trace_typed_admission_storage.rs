//! Admission singleton column names. TRB-54 writes the threshold row.
//! This module does not insert that row and does not call `put_raw`.

/// One-row admission table. `singleton` is the row key, not an admission field.
pub const ADMISSION_TABLE: &str = "trace_typed_admission";

/// Volume samples written by the probe process, outside the database.
pub const VOLUME_READING_TABLE: &str = "mega2_volume_reading";

/// One row per admitted publish. `up` leaves this table empty.
pub const ADMISSION_PUBLISH_TABLE: &str = "mega2_admission_publish";

/// `LANGUAGE sql` sample function. Argument is the probe id.
pub const VOLUME_SAMPLE_FUNCTION: &str = "mega2_volume_sample";

/// Non-superuser role that may execute the sample function and read the sample table.
pub const PUBLISHER_ROLE: &str = "mega2_publisher";

/// Archive gate value written later for an explicit open.
pub const ARCHIVE_GATE_OPEN: &str = "open";

/// Archive gate value written later for an explicit close.
pub const ARCHIVE_GATE_CLOSED: &str = "closed";

/// Publish row that has not finished.
pub const PUBLISH_STATUS_PENDING: &str = "pending";

/// Publish row that has finished.
pub const PUBLISH_STATUS_FINISHED: &str = "finished";

/// Admission fields, in table order, after the `singleton` key.
pub const ADMISSION_COLUMNS: [&str; 27] = [
    "archive_delay_seconds",
    "archive_gate",
    "reserved_bytes",
    "reserved_byte_limit",
    "data_free_bytes",
    "wal_free_bytes",
    "data_probe_id",
    "wal_probe_id",
    "probe_fresh_seconds",
    "instance_limit",
    "wal_coefficient",
    "external_wal_bytes",
    "data_coefficient",
    "external_data_bytes",
    "data_sampled_at",
    "wal_sampled_at",
    "sample_admitted_count",
    "sample_closed",
    "last_finished_at",
    "data_unconfirmed_bytes",
    "wal_unconfirmed_bytes",
    "data_seen_relation_bytes",
    "wal_seen_directory_bytes",
    "data_fixed_bytes",
    "data_per_object_bytes",
    "wal_fixed_bytes",
    "wal_per_object_bytes",
];

pub const VOLUME_READING_COLUMNS: [&str; 5] = [
    "probe_id",
    "free_bytes",
    "used_bytes",
    "sampled_at",
    "volume_id",
];

pub const ADMISSION_PUBLISH_COLUMNS: [&str; 11] = [
    "reservation_id",
    "status",
    "finished_at",
    "counted_at",
    "transaction_id",
    "stream_id",
    "idempotency_key",
    "commit_tree_raw_bytes",
    "journal_id",
    "object_count",
    "started",
];
