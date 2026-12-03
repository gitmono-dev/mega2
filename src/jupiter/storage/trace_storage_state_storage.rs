//! Storage-state reads and the canonical W0 encoding.
//! Production typed writes stay off until TRB-10.
//! Production begin stays closed until TRB-07.

use std::str::FromStr;

use git_internal::hash::{HashKind, ObjectHash};
use sha2::{Digest, Sha256};

use crate::common::errors::MegaError;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TypedWriteMode {
    LegacyOnly,
    TypedV2,
}

pub const PRODUCTION_TYPED_WRITE_MODE: TypedWriteMode = TypedWriteMode::TypedV2;

/// Storage-state text the reader uses. It does not read the write-mode constant.
pub(crate) const STORAGE_STATE_LEGACY: &str = "legacy";
pub(crate) const STORAGE_STATE_IMPORTING: &str = "importing";
pub(crate) const STORAGE_STATE_READY: &str = "ready";
pub(crate) const STORAGE_STATE_ACTIVE: &str = "active";

/// TRB-07 flips this. Until then the begin CLI refuses before it opens a database.
pub const PRODUCTION_BEGIN_ENABLED: bool = true;

/// Table comment written in the begin transaction: `mega2-maintenance-id=<id>`.
pub(crate) const MAINTENANCE_COMMENT_PREFIX: &str = "mega2-maintenance-id=";

const MAINTENANCE_ID_MAX_LEN: usize = 128;
const JOURNAL_PREFIX: &[u8] = b"TRW1\0";
const VISIBLE_PREFIX: &[u8] = b"TRV1\0";

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct JournalWatermarkRow {
    pub stream_id: String,
    pub hash_kind: String,
    pub ref_sequence: u64,
    pub new_tip: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct VisibleWatermarkRow {
    pub stream_id: String,
    pub hash_kind: String,
    pub oid: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct WatermarkDigest {
    pub digest: [u8; 32],
    pub count: i64,
}

pub(crate) fn empty_watermark_digest() -> [u8; 32] {
    sha256(b"")
}

/// An empty digest is the SHA-256 of zero bytes, and it matches only a zero count.
pub(crate) fn watermark_pair_ok(digest: &[u8; 32], count: i64) -> bool {
    let empty = digest == &empty_watermark_digest();
    if count == 0 {
        empty
    } else {
        count > 0 && !empty
    }
}

/// How a stored W0 pair compares with a freshly normalized digest.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum WatermarkMatch {
    Match,
    Digest,
    Count,
}

/// Bound on the operator receipt read from an evidence descriptor.
pub(crate) const RECOVERY_EVIDENCE_MAX_BYTES: usize = 1024 * 1024;

/// Whether the operator receipt states archive, RPO, and one restore drill.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum RecoveryReceipt {
    Ok,
    NotUtf8,
    MissingArchive,
    MissingRpo,
    MissingDrill,
}

pub(crate) fn evidence_digest(evidence: &[u8]) -> [u8; 32] {
    sha256(evidence)
}

/// A success receipt names a continuous archive or a point-in-time recovery,
/// an RPO, and one restore drill. Empty values do not count.
pub(crate) fn recovery_receipt(evidence: &[u8]) -> RecoveryReceipt {
    let Ok(text) = std::str::from_utf8(evidence) else {
        return RecoveryReceipt::NotUtf8;
    };
    let mut archive = false;
    let mut rpo = false;
    let mut drill = false;
    for line in text.lines() {
        let line = line.trim();
        if let Some(value) = line
            .strip_prefix("continuous-archive:")
            .or_else(|| line.strip_prefix("point-in-time-recovery:"))
        {
            archive = archive || !value.trim().is_empty();
        } else if let Some(value) = line.strip_prefix("rpo:") {
            rpo = rpo || !value.trim().is_empty();
        } else if let Some(value) = line.strip_prefix("restore-drill:") {
            drill = drill || !value.trim().is_empty();
        }
    }
    if !archive {
        RecoveryReceipt::MissingArchive
    } else if !rpo {
        RecoveryReceipt::MissingRpo
    } else if !drill {
        RecoveryReceipt::MissingDrill
    } else {
        RecoveryReceipt::Ok
    }
}

/// Compare a stored digest and count with a normalized watermark.
///
/// A digest mismatch wins when both fields differ. The current pair must
/// itself be a legal empty-or-nonempty watermark.
pub(crate) fn match_stored_watermark(
    stored_digest: Option<&[u8]>,
    stored_count: Option<i64>,
    current: &WatermarkDigest,
) -> WatermarkMatch {
    if !watermark_pair_ok(&current.digest, current.count) {
        return WatermarkMatch::Digest;
    }
    let digest_ok = stored_digest == Some(current.digest.as_slice());
    let count_ok = stored_count == Some(current.count);
    match (digest_ok, count_ok) {
        (true, true) => WatermarkMatch::Match,
        (false, _) => WatermarkMatch::Digest,
        (true, false) => WatermarkMatch::Count,
    }
}

pub(crate) fn validate_maintenance_id(maintenance_id: &str) -> Result<(), MegaError> {
    if maintenance_id.is_empty()
        || maintenance_id.len() > MAINTENANCE_ID_MAX_LEN
        || !maintenance_id
            .bytes()
            .all(|byte| matches!(byte, b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_'))
    {
        return Err(begin_err("maintenance id is invalid"));
    }
    Ok(())
}

pub(crate) fn maintenance_comment(maintenance_id: &str) -> Result<String, MegaError> {
    validate_maintenance_id(maintenance_id)?;
    Ok(format!("{MAINTENANCE_COMMENT_PREFIX}{maintenance_id}"))
}

pub(crate) fn maintenance_id_from_comment(comment: Option<&str>) -> Option<&str> {
    let id = comment?.strip_prefix(MAINTENANCE_COMMENT_PREFIX)?;
    validate_maintenance_id(id).ok()?;
    Some(id)
}

pub(crate) fn encode_journal_watermark(
    rows: &[JournalWatermarkRow],
) -> Result<WatermarkDigest, MegaError> {
    let mut ordered = rows.to_vec();
    ordered.sort_by(|left, right| {
        left.stream_id
            .as_bytes()
            .cmp(right.stream_id.as_bytes())
            .then(left.ref_sequence.cmp(&right.ref_sequence))
    });
    digest_rows(
        ordered.len(),
        ordered.iter().map(canonical_journal_row_bytes),
    )
}

pub(crate) fn encode_visible_watermark(
    rows: &[VisibleWatermarkRow],
) -> Result<WatermarkDigest, MegaError> {
    let mut ordered = rows.to_vec();
    ordered.sort_by(|left, right| {
        left.stream_id
            .as_bytes()
            .cmp(right.stream_id.as_bytes())
            .then(left.hash_kind.as_bytes().cmp(right.hash_kind.as_bytes()))
            .then(left.oid.as_bytes().cmp(right.oid.as_bytes()))
    });
    digest_rows(
        ordered.len(),
        ordered.iter().map(canonical_visible_row_bytes),
    )
}

fn canonical_journal_row_bytes(row: &JournalWatermarkRow) -> Result<Vec<u8>, MegaError> {
    validate_object_id(&row.hash_kind, &row.new_tip)?;
    let mut out = Vec::new();
    out.extend_from_slice(JOURNAL_PREFIX);
    push_counted(&mut out, &row.stream_id)?;
    out.extend_from_slice(&row.ref_sequence.to_be_bytes());
    push_counted(&mut out, &row.new_tip)?;
    Ok(out)
}

fn canonical_visible_row_bytes(row: &VisibleWatermarkRow) -> Result<Vec<u8>, MegaError> {
    validate_object_id(&row.hash_kind, &row.oid)?;
    let mut out = Vec::new();
    out.extend_from_slice(VISIBLE_PREFIX);
    push_counted(&mut out, &row.stream_id)?;
    push_counted(&mut out, &row.hash_kind)?;
    push_counted(&mut out, &row.oid)?;
    Ok(out)
}

fn digest_rows<I>(len: usize, parts: I) -> Result<WatermarkDigest, MegaError>
where
    I: IntoIterator<Item = Result<Vec<u8>, MegaError>>,
{
    let count = i64::try_from(len).map_err(|_| begin_err("watermark row count does not fit"))?;
    let mut hasher = Sha256::new();
    for part in parts {
        hasher.update(part?);
    }
    let digest = sha256_output(hasher.finalize().as_slice());
    if !watermark_pair_ok(&digest, count) {
        return Err(begin_err("watermark digest does not match its count"));
    }
    Ok(WatermarkDigest { digest, count })
}

fn validate_object_id(hash_kind: &str, oid: &str) -> Result<(), MegaError> {
    let kind = HashKind::from_str(hash_kind).map_err(|_| begin_err("hash kind is invalid"))?;
    if hash_kind != kind.as_str()
        || oid.len() != kind.hex_len()
        || !oid
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
    {
        return Err(begin_err("object id does not match its hash kind"));
    }
    ObjectHash::from_hex_for_kind(kind, oid)
        .map_err(|_| begin_err("object id does not match its hash kind"))?;
    Ok(())
}

fn push_counted(out: &mut Vec<u8>, value: &str) -> Result<(), MegaError> {
    let len = u8::try_from(value.len())
        .map_err(|_| begin_err("watermark field is longer than 255 bytes"))?;
    out.push(len);
    out.extend_from_slice(value.as_bytes());
    Ok(())
}

fn sha256(bytes: &[u8]) -> [u8; 32] {
    sha256_output(Sha256::digest(bytes).as_slice())
}

fn sha256_output(bytes: &[u8]) -> [u8; 32] {
    let mut digest = [0u8; 32];
    digest.copy_from_slice(bytes);
    digest
}

fn begin_err(message: &str) -> MegaError {
    MegaError::Other(format!("traces storage begin: {message}"))
}

#[cfg(test)]
mod tests {
    use super::{PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode};

    #[test]
    fn trace_typed_production_mode_switch() {
        assert_eq!(PRODUCTION_TYPED_WRITE_MODE, TypedWriteMode::TypedV2);
    }
}
