//! Reservation-row names. TRB-52 inserts rows. This module does not.

pub const RESERVATION_TABLE: &str = "trace_typed_reservation";

/// Primary key, in order. `reservation_id` and `counted_bytes` stay outside it.
pub const RESERVATION_PRIMARY_KEY: [&str; 3] = ["stream_id", "idempotency_key", "oid"];

pub const RESERVATION_ID_COLUMN: &str = "reservation_id";

/// Bytes this reservation added to the in-flight total.
pub const COUNTED_BYTES_COLUMN: &str = "counted_bytes";

pub const EXPIRES_AT_COLUMN: &str = "expires_at";
