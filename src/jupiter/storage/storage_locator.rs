//! A locator is physical placement, never proof of path membership. Callers
//! authenticate a page ID or a source receipt independently of these rows.
use std::ops::Range;

use futures::StreamExt;
use sea_orm::{ConnectionTrait, QueryResult};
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

// Spec 10 §4 locator compaction for MTP2 page locators.
//
//   1. write the new location      (`compaction_write`,  journal WRITTEN)
//   2. verify digest and length    (`compaction_verify`, journal VERIFIED)
//   3. bump the generation (CAS)   (`compaction_bump`,   journal BUMPED)
//   4. wait for old readers/leases (`compaction_drain`,  journal DRAINED)
//   5. delete the old location     (`compaction_delete_old`, DELETED)
//
// Until step 3 commits the locator row is untouched, so an abort or crash at
// any earlier point leaves the old object readable; `compaction_recover`
// aborts such journals after a restart and resumes bumped ones. Every read
// re-reads the locator row in the same statement as the bytes, and a lease
// created before the bump keeps the old location until it ends.

/// Journal state of one page move (`mst2_locator_compaction.state`).
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum CompactionState {
    Written,
    Verified,
    Bumped,
    Drained,
    Deleted,
    Aborted,
}

impl CompactionState {
    fn parse(state: &str) -> Result<Self, SnapshotError> {
        Ok(match state {
            "WRITTEN" => Self::Written,
            "VERIFIED" => Self::Verified,
            "BUMPED" => Self::Bumped,
            "DRAINED" => Self::Drained,
            "DELETED" => Self::Deleted,
            "ABORTED" => Self::Aborted,
            _ => return Err(invalid()),
        })
    }
}

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub(crate) struct CompactionRecovery {
    pub aborted: usize,
    pub resumed: usize,
}

struct Journal {
    identity: Vec<u8>,
    length: i64,
    old_key: String,
    old_generation: i64,
    new_kind: String,
    new_key: String,
    new_offset: Option<i64>,
    state: CompactionState,
}

fn db_error(error: impl std::fmt::Display) -> SnapshotError {
    super::fixed_projection::db_error(error)
}

impl super::fixed_projection::ProjectionDb {
    async fn journal<C: sea_orm::ConnectionTrait>(
        &self,
        conn: &C,
        id: &str,
        lock: bool,
    ) -> Result<Journal, SnapshotError> {
        let row = conn
            .query_one_raw(self.sql(
                if lock {
                    "SELECT * FROM @.mst2_locator_compaction WHERE compaction_id=$1::uuid FOR UPDATE"
                } else {
                    "SELECT * FROM @.mst2_locator_compaction WHERE compaction_id=$1::uuid"
                },
                [id.into()],
            ))
            .await
            .map_err(db_error)?
            .ok_or_else(invalid)?;
        let text = |name| row.try_get::<String>("", name).map_err(|_| invalid());
        Ok(Journal {
            identity: row.try_get("", "identity").map_err(|_| invalid())?,
            length: row.try_get("", "length").map_err(|_| invalid())?,
            old_key: text("old_key")?,
            old_generation: row.try_get("", "old_generation").map_err(|_| invalid())?,
            new_kind: text("new_kind")?,
            new_key: text("new_key")?,
            new_offset: row.try_get("", "new_offset").map_err(|_| invalid())?,
            state: CompactionState::parse(&text("state")?)?,
        })
    }

    async fn set_state<C: sea_orm::ConnectionTrait>(
        &self,
        conn: &C,
        id: &str,
        from: &[&str],
        to: &str,
    ) -> Result<(), SnapshotError> {
        let bump = if to == "BUMPED" {
            ", bumped_at=clock_timestamp()"
        } else {
            ""
        };
        // `from` holds journal state constants only, never caller input.
        let from = from
            .iter()
            .map(|state| format!("'{state}'"))
            .collect::<Vec<_>>()
            .join(",");
        let changed = conn
            .execute_raw(self.sql(
                &format!(
                    "UPDATE @.mst2_locator_compaction SET state=$2, updated_at=clock_timestamp(){bump} \
                     WHERE compaction_id=$1::uuid AND state IN ({from})"
                ),
                [id.into(), to.into()],
            ))
            .await
            .map_err(db_error)?;
        if changed.rows_affected() != 1 {
            return Err(SnapshotError::new(
                SnapshotErrorCode::Conflict,
                "locator compaction is not in the expected state",
            ));
        }
        Ok(())
    }

    /// Step 1. Copy `pages` (in order) into one new segment and journal each
    /// move. The live locators are not touched. Pages whose bytes already
    /// sit at the new key are skipped.
    pub(crate) async fn compaction_write(
        &self,
        pages: &[[u8; 32]],
    ) -> Result<Vec<String>, SnapshotError> {
        use sea_orm::TransactionTrait;
        let txn = self.db.begin().await.map_err(db_error)?;
        let result = async {
            txn.execute_raw(self.sql(
                "LOCK TABLE @.mst2_projection_segment IN SHARE ROW EXCLUSIVE MODE",
                [],
            ))
            .await
            .map_err(db_error)?;
            let mut current = Vec::with_capacity(pages.len());
            for page in pages {
                let row = txn
                    .query_one_raw(self.sql(
                        "SELECT * FROM @.mst2_storage_locator WHERE storage_domain='mtp2' AND identity=$1",
                        [page.to_vec().into()],
                    ))
                    .await
                    .map_err(db_error)?
                    .ok_or_else(invalid)?;
                let locator = StorageLocator::from_row(&row)?;
                let bytes = self.load_page(&txn, *page).await?;
                current.push((*page, locator, bytes));
            }
            let payload: Vec<u8> = current.iter().flat_map(|(_, _, b)| b.iter().copied()).collect();
            if payload.len() < 20 || payload.len() > 1_048_576 {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::LimitExceeded,
                    "compacted segment must hold 20..=1048576 bytes",
                ));
            }
            let key = hex::encode(Sha256::digest(&payload));
            txn.execute_raw(self.sql(
                "INSERT INTO @.mst2_projection_segment(key,payload) VALUES($1,$2) ON CONFLICT (key) DO NOTHING",
                [key.clone().into(), payload.into()],
            ))
            .await
            .map_err(db_error)?;
            let single = current.len() == 1;
            let mut ids = Vec::new();
            let mut offset = 0i64;
            for (page, locator, bytes) in &current {
                let start = offset;
                offset += bytes.len() as i64;
                if locator.key == key {
                    continue;
                }
                let id = uuid::Uuid::new_v4().to_string();
                let (new_kind, new_offset) = if single {
                    ("METADATA_PAGE", None)
                } else {
                    ("SEGMENT", Some(start))
                };
                txn.execute_raw(self.sql(
                    "INSERT INTO @.mst2_locator_compaction(compaction_id,storage_domain,identity,length,
                       old_kind,old_key,old_offset,old_generation,new_kind,new_key,new_offset,state)
                     VALUES ($1::uuid,'mtp2',$2,$3,$4,$5,$6,$7,$8,$9,$10,'WRITTEN')",
                    [
                        id.clone().into(),
                        page.to_vec().into(),
                        (locator.length as i64).into(),
                        match locator.kind {
                            LocatorKind::MetadataPage => "METADATA_PAGE",
                            _ => "SEGMENT",
                        }
                        .into(),
                        locator.key.clone().into(),
                        locator.offset.map(|o| o as i64).into(),
                        (locator.generation as i64).into(),
                        new_kind.into(),
                        key.clone().into(),
                        new_offset.into(),
                    ],
                ))
                .await
                .map_err(db_error)?;
                ids.push(id);
            }
            Ok(ids)
        }
        .await;
        super::mst2_retention::finish(txn, result).await
    }

    /// Step 2. Re-read the new location; its bytes must hash to the identity
    /// and have the old length.
    pub(crate) async fn compaction_verify(&self, id: &str) -> Result<(), SnapshotError> {
        let journal = self.journal(&self.db, id, false).await?;
        if journal.state != CompactionState::Written {
            return Err(SnapshotError::new(
                SnapshotErrorCode::Conflict,
                "only a written compaction can be verified",
            ));
        }
        let row = self
            .db
            .query_one_raw(self.sql(
                "SELECT pg_catalog.substr(payload, COALESCE($2::bigint, 0)::integer+1, $3::integer) AS bytes
                 FROM @.mst2_projection_segment WHERE key=$1",
                [
                    journal.new_key.clone().into(),
                    journal.new_offset.into(),
                    journal.length.into(),
                ],
            ))
            .await
            .map_err(db_error)?
            .ok_or_else(invalid)?;
        let bytes: Vec<u8> = row.try_get("", "bytes").map_err(db_error)?;
        if bytes.len() as i64 != journal.length
            || mst2_codec::metapage::page_id(&bytes).as_slice() != journal.identity.as_slice()
        {
            self.compaction_abort(id).await?;
            return Err(invalid());
        }
        self.set_state(&self.db, id, &["WRITTEN"], "VERIFIED").await
    }

    /// Step 3. Atomically point the locator at the verified new location and
    /// bump its generation. A lost CAS aborts; the old location stays valid.
    pub(crate) async fn compaction_bump(&self, id: &str) -> Result<u64, SnapshotError> {
        use sea_orm::TransactionTrait;
        let txn = self.db.begin().await.map_err(db_error)?;
        let result = async {
            let journal = self.journal(&txn, id, true).await?;
            if journal.state != CompactionState::Verified {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::Conflict,
                    "only a verified compaction can bump the locator",
                ));
            }
            let row = txn
                .query_one_raw(self.sql(
                    "UPDATE @.mst2_storage_locator SET kind=$4, key=$5, byte_offset=$6, generation=generation+1
                     WHERE storage_domain='mtp2' AND identity=$1 AND generation=$2 AND key=$3 AND state='VERIFIED'
                     RETURNING generation",
                    [
                        journal.identity.clone().into(),
                        journal.old_generation.into(),
                        journal.old_key.clone().into(),
                        journal.new_kind.clone().into(),
                        journal.new_key.clone().into(),
                        journal.new_offset.into(),
                    ],
                ))
                .await
                .map_err(db_error)?;
            let Some(row) = row else {
                return Ok(None);
            };
            self.set_state(&txn, id, &["VERIFIED"], "BUMPED").await?;
            let generation: i64 = row.try_get("", "generation").map_err(db_error)?;
            Ok(Some(u64::try_from(generation).map_err(|_| invalid())?))
        }
        .await;
        match super::mst2_retention::finish(txn, result).await? {
            Some(generation) => Ok(generation),
            None => {
                self.compaction_abort(id).await?;
                Err(SnapshotError::new(
                    SnapshotErrorCode::Conflict,
                    "locator moved during compaction; the old location stays authoritative",
                ))
            }
        }
    }

    /// Step 4. `true` once no lease that existed at the bump is still active.
    pub(crate) async fn compaction_drain(&self, id: &str) -> Result<bool, SnapshotError> {
        let journal = self.journal(&self.db, id, false).await?;
        match journal.state {
            CompactionState::Drained | CompactionState::Deleted => return Ok(true),
            CompactionState::Bumped => {}
            _ => {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::Conflict,
                    "only a bumped compaction drains",
                ));
            }
        }
        let row = self
            .db
            .query_one_raw(self.sql(
                "SELECT EXISTS(SELECT 1 FROM @.mst2_snapshot_lease l, @.mst2_locator_compaction c
                   WHERE c.compaction_id=$1::uuid AND l.state='ACTIVE' AND l.created_at <= c.bumped_at
                     AND l.expires_at_unix >= extract(epoch FROM clock_timestamp())::bigint) AS busy",
                [id.into()],
            ))
            .await
            .map_err(db_error)?
            .ok_or_else(invalid)?;
        if row.try_get::<bool>("", "busy").map_err(db_error)? {
            return Ok(false);
        }
        self.set_state(&self.db, id, &["BUMPED"], "DRAINED").await?;
        Ok(true)
    }

    /// Step 5. Delete the old segment unless another locator or open
    /// compaction still uses it; either way this move is finished.
    pub(crate) async fn compaction_delete_old(&self, id: &str) -> Result<(), SnapshotError> {
        use sea_orm::TransactionTrait;
        let txn = self.db.begin().await.map_err(db_error)?;
        let result = async {
            let journal = self.journal(&txn, id, true).await?;
            if journal.state == CompactionState::Deleted {
                return Ok(());
            }
            if journal.state != CompactionState::Drained {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::Conflict,
                    "the old location is deleted only after readers drain",
                ));
            }
            self.delete_unreferenced_segment(&txn, &journal.old_key, id)
                .await?;
            self.set_state(&txn, id, &["DRAINED"], "DELETED").await
        }
        .await;
        super::mst2_retention::finish(txn, result).await
    }

    /// Abort before the bump: the old locator never changed. The new copy is
    /// dropped when nothing else uses it.
    pub(crate) async fn compaction_abort(&self, id: &str) -> Result<(), SnapshotError> {
        use sea_orm::TransactionTrait;
        let txn = self.db.begin().await.map_err(db_error)?;
        let result = async {
            let journal = self.journal(&txn, id, true).await?;
            match journal.state {
                CompactionState::Aborted => return Ok(()),
                CompactionState::Written | CompactionState::Verified => {}
                _ => {
                    return Err(SnapshotError::new(
                        SnapshotErrorCode::Conflict,
                        "a bumped compaction finishes forward; it cannot abort",
                    ));
                }
            }
            self.set_state(&txn, id, &["WRITTEN", "VERIFIED"], "ABORTED")
                .await?;
            self.delete_unreferenced_segment(&txn, &journal.new_key, id)
                .await
        }
        .await;
        super::mst2_retention::finish(txn, result).await
    }

    async fn delete_unreferenced_segment(
        &self,
        txn: &sea_orm::DatabaseTransaction,
        key: &str,
        except: &str,
    ) -> Result<(), SnapshotError> {
        txn.execute_raw(self.sql(
            "LOCK TABLE @.mst2_projection_segment IN SHARE ROW EXCLUSIVE MODE",
            [],
        ))
        .await
        .map_err(db_error)?;
        txn.execute_raw(self.sql(
            "DELETE FROM @.mst2_projection_segment s WHERE s.key=$1
               AND NOT EXISTS(SELECT 1 FROM @.mst2_storage_locator l WHERE l.storage_domain='mtp2' AND l.key=s.key)
               AND NOT EXISTS(SELECT 1 FROM @.mst2_locator_compaction c WHERE c.compaction_id<>$2::uuid
                 AND c.state IN ('WRITTEN','VERIFIED','BUMPED','DRAINED') AND (c.old_key=s.key OR c.new_key=s.key))",
            [key.into(), except.into()],
        ))
        .await
        .map_err(db_error)?;
        Ok(())
    }

    /// After a restart: journals that never bumped are aborted (the old
    /// location is still the live one); bumped ones resume draining.
    pub(crate) async fn compaction_recover(&self) -> Result<CompactionRecovery, SnapshotError> {
        let rows = self
            .db
            .query_all_raw(self.sql(
                "SELECT compaction_id::text AS compaction_id, state FROM @.mst2_locator_compaction
                 WHERE state IN ('WRITTEN','VERIFIED','BUMPED','DRAINED') ORDER BY created_at",
                [],
            ))
            .await
            .map_err(db_error)?;
        let mut report = CompactionRecovery::default();
        for row in rows {
            let id: String = row.try_get("", "compaction_id").map_err(db_error)?;
            let state: String = row.try_get("", "state").map_err(db_error)?;
            match CompactionState::parse(&state)? {
                CompactionState::Written | CompactionState::Verified => {
                    self.compaction_abort(&id).await?;
                    report.aborted += 1;
                }
                CompactionState::Bumped | CompactionState::Drained => {
                    if self.compaction_drain(&id).await? {
                        self.compaction_delete_old(&id).await?;
                    }
                    report.resumed += 1;
                }
                _ => {}
            }
        }
        Ok(report)
    }

    /// Run every step for `pages`; returns the moves still waiting on
    /// readers that existed at the bump.
    pub(crate) async fn compact(&self, pages: &[[u8; 32]]) -> Result<Vec<String>, SnapshotError> {
        let mut waiting = Vec::new();
        for id in self.compaction_write(pages).await? {
            self.compaction_verify(&id).await?;
            self.compaction_bump(&id).await?;
            if self.compaction_drain(&id).await? {
                self.compaction_delete_old(&id).await?;
            } else {
                waiting.push(id);
            }
        }
        Ok(waiting)
    }
}

#[cfg(test)]
#[path = "storage_locator_compaction_tests.rs"]
mod compaction_tests;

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
