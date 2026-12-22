//! A locator is physical placement, never proof of path membership. Callers
//! authenticate a page ID or a source receipt independently of these rows.
use std::ops::Range;

use futures::StreamExt;
use sea_orm::QueryResult;
use sha2::{Digest, Sha256};

use crate::{
    ceres::snapshot::error::{SnapshotError, SnapshotErrorCode},
    orbit_api::{
        factory::MegaObjectStorageWrapper,
        object_storage::{ObjectKey, ObjectNamespace},
    },
};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum LocatorKind {
    RawObject,
    MetadataPage,
    Segment,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum LocatorState {
    Pending,
    Verified,
    Retired,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct StorageLocator {
    pub storage_domain: String,
    pub kind: LocatorKind,
    pub backend_id: String,
    pub key: String,
    pub offset: Option<u64>,
    pub length: u64,
    pub generation: u64,
    pub state: LocatorState,
}

fn invalid() -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::IntegrityError,
        "invalid or mismatched storage locator",
    )
}

impl StorageLocator {
    pub(super) fn from_row(row: &QueryResult) -> Result<Self, SnapshotError> {
        let field = |name| row.try_get::<String>("", name).map_err(|_| invalid());
        let number = |name| {
            row.try_get::<i64>("", name)
                .ok()
                .and_then(|v| u64::try_from(v).ok())
                .filter(|n| *n > 0)
                .ok_or_else(invalid)
        };
        Ok(Self {
            storage_domain: field("storage_domain")?,
            kind: match field("kind")?.as_str() {
                "RAW_OBJECT" => LocatorKind::RawObject,
                "METADATA_PAGE" => LocatorKind::MetadataPage,
                "SEGMENT" => LocatorKind::Segment,
                _ => return Err(invalid()),
            },
            backend_id: field("backend_id")?,
            key: field("key")?,
            offset: row
                .try_get::<Option<i64>>("", "byte_offset")
                .map_err(|_| invalid())?
                .map(u64::try_from)
                .transpose()
                .map_err(|_| invalid())?,
            length: number("length")?,
            generation: number("generation")?,
            state: match field("state")?.as_str() {
                "VERIFIED" => LocatorState::Verified,
                "PENDING" => LocatorState::Pending,
                "RETIRED" => LocatorState::Retired,
                _ => return Err(invalid()),
            },
        })
    }

    pub fn physical_range(&self, range: Range<u64>) -> Result<Range<u64>, SnapshotError> {
        if self.state != LocatorState::Verified {
            return Err(unsupported());
        }
        let base = self.offset.unwrap_or_default();
        if self.generation == 0
            || range.start >= range.end
            || range.end > self.length
            || (self.kind == LocatorKind::Segment) != self.offset.is_some()
            || base.checked_add(self.length).is_none()
        {
            return Err(invalid());
        }
        Ok(base + range.start..base + range.end)
    }

    pub(super) fn check_raw(
        &self,
        scope: &[u8],
        oid: &str,
        size: u64,
        generation: i64,
    ) -> Result<(), SnapshotError> {
        if self.kind != LocatorKind::RawObject
            || self.storage_domain != "git"
            || self.key != oid
            || self.backend_id != hex::encode(scope)
            || self.offset.is_some()
            || self.length != size
            || i64::try_from(self.generation).ok() != Some(generation)
        {
            return Err(invalid());
        }
        if self.state == LocatorState::Retired {
            return Err(unsupported());
        }
        Ok(())
    }
}

pub(crate) fn unsupported() -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::RangeNotSupported,
        "verified exact ranges are unavailable for this source",
    )
}

/// Verify the final chunk, including the non-aligned tail, on the exact-read
/// interface. Never use the adapter's fallback-capable range method.
pub(super) async fn verify_range(
    objects: &MegaObjectStorageWrapper,
    oid: &str,
    size: u64,
    digest: [u8; 32],
) -> Result<(), SnapshotError> {
    use mst2_codec::chunkmap::CHUNK_SIZE;
    let width = u64::from(CHUNK_SIZE);
    let start = size.checked_sub(1).ok_or_else(invalid)? / width * width;
    let key = ObjectKey {
        namespace: ObjectNamespace::Git,
        key: oid.into(),
    };
    let (mut stream, meta) = objects
        .inner
        .probe_exact_range(&key, start, size)
        .await
        .map_err(|_| unsupported())?
        .ok_or_else(unsupported)?;
    if u64::try_from(meta.size).ok() != Some(size) {
        return Err(invalid());
    }
    let mut remaining = size - start;
    let mut hash = Sha256::new();
    while let Some(part) = stream.next().await {
        let part = part.map_err(|_| invalid())?;
        remaining = remaining
            .checked_sub(part.len() as u64)
            .ok_or_else(invalid)?;
        hash.update(part);
        tokio::task::yield_now().await;
    }
    if remaining != 0 || <[u8; 32]>::from(hash.finalize()) != digest {
        return Err(invalid());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ing_01_segment_offsets_are_checked_before_io() {
        let mut locator = StorageLocator {
            storage_domain: "mtp2".into(),
            kind: LocatorKind::Segment,
            backend_id: "postgres".into(),
            key: "x".into(),
            offset: Some(19),
            length: 17,
            generation: 1,
            state: LocatorState::Verified,
        };
        assert_eq!(locator.physical_range(1..17).unwrap(), 20..36);
        assert!(locator.physical_range(0..18).is_err());
        assert!(locator.physical_range(1..1).is_err());
        locator.offset = Some(u64::MAX);
        assert!(locator.physical_range(0..1).is_err());
        locator.offset = Some(0);
        for state in [LocatorState::Pending, LocatorState::Retired] {
            locator.state = state;
            assert_eq!(
                locator.physical_range(0..1).unwrap_err().code,
                SnapshotErrorCode::RangeNotSupported
            );
        }
    }

    #[tokio::test]
    async fn ing_08_real_exact_range_must_match_final_chunk_digest_size_and_eof() {
        let git = crate::jupiter::service::git_service::GitService::mock();
        let width = mst2_codec::chunkmap::CHUNK_SIZE as usize;
        let mut bytes = vec![7u8; width + 3];
        bytes[width..].copy_from_slice(b"end");
        let size = bytes.len() as u64;
        let oid = git.save_object_from_raw(bytes.into()).await.unwrap();
        let digest = Sha256::digest(b"end").into();
        verify_range(&git.obj_storage, &oid, size, digest)
            .await
            .unwrap();
        for (n, hash) in [(size, [0; 32]), (size - 1, digest), (size + 1, digest)] {
            assert!(verify_range(&git.obj_storage, &oid, n, hash).await.is_err());
        }
        let mut locator = StorageLocator {
            storage_domain: "git".into(),
            kind: LocatorKind::RawObject,
            backend_id: "ab".into(),
            key: oid.clone(),
            offset: None,
            length: size,
            generation: 8,
            state: LocatorState::Verified,
        };
        locator.check_raw(&[0xab], &oid, size, 8).unwrap();
        assert!(locator.check_raw(&[0xab], &oid, size, 7).is_err());
        assert!(locator.check_raw(&[0xcd], &oid, size, 8).is_err());
        locator.state = LocatorState::Retired;
        assert!(locator.check_raw(&[0xab], &oid, size, 8).is_err());
    }
}
