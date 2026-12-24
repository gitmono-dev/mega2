//! Checkpoint projection read from one published traces commit (MTR-14).
//!
//! Every object is read through [`TraceObjectService::read_fetch_member`]
//! on the connection the caller already holds. That is the unified reader:
//! legacy and pre-activation states use this stream's object key, and
//! `active` uses the typed row. The journal tip is fail-closed. A nested
//! reference that is not a visible member of this stream degrades to empty
//! bytes so the journal can still be indexed; a visible member that fails
//! integrity does not. The parser in [`crate::ceres::traces::parser`] decides
//! layout and role validity. Nothing is written.

use std::{
    collections::{HashMap, HashSet},
    sync::Mutex,
    time::{Duration, Instant},
};

use sea_orm::{ConnectionTrait, DatabaseBackend, EntityTrait, Statement};

use crate::{
    callisto::trace_stream,
    ceres::traces::{
        ingest::{RawTreeMode, verified_commit_links},
        manifest::{self, ManifestStore},
        parser::{
            self, CaptureSchema, CheckpointLocation, CheckpointParse, InvalidCheckpoint,
            MAX_CHECKPOINTS,
        },
    },
    common::errors::{MegaError, TracesError},
    jupiter::service::trace_object_service::{RawObjectType, RawReadControl, TraceObjectService},
};

/// Deadline control for projection reads. Background projection work has no
/// request cancellation, only this wall-clock budget.
pub(crate) struct ProjectionControl {
    deadline: Instant,
}

impl ProjectionControl {
    pub(crate) fn new(budget: Duration) -> Self {
        Self {
            deadline: Instant::now() + budget,
        }
    }
}

impl RawReadControl for ProjectionControl {
    fn check(&self) -> Result<(), MegaError> {
        if Instant::now() >= self.deadline {
            Err(TracesError::QueryTimeout.into())
        } else {
            Ok(())
        }
    }

    async fn checkpoint(&self) -> Result<(), MegaError> {
        self.check()?;
        tokio::task::yield_now().await;
        self.check()
    }

    async fn run<T: Send>(
        &self,
        future: impl std::future::Future<Output = Result<T, MegaError>> + Send,
    ) -> Result<T, MegaError> {
        self.check()?;
        match tokio::time::timeout_at(self.deadline.into(), future).await {
            Ok(value) => {
                self.check()?;
                value
            }
            Err(_) => Err(TracesError::QueryTimeout.into()),
        }
    }
}

/// Checkpoints located in one commit, in raw tree order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct CommitCheckpoints {
    pub(crate) commit_oid: String,
    pub(crate) root_tree: String,
    pub(crate) parents: Vec<String>,
    /// `Libra-Parent-Commit` trailer. This is not one of `parents`.
    pub(crate) code_commit: Option<String>,
    /// Schema verdict aligned with `checkpoints`. Unknown schemas stay here
    /// instead of deleting the archived objects.
    pub(crate) schemas: Vec<CaptureSchema>,
    pub(crate) checkpoints: Vec<CheckpointParse>,
}

/// One stream, one journal row, one transaction. Only small verified
/// objects enter the cache. Reserve room for hash buckets, keys and headers
/// even for zero length blobs. The caller drops it before transaction end.
#[derive(Default)]
pub(crate) struct ProjectionCache {
    entries: Mutex<SmallObjects>,
}

#[derive(Default)]
struct SmallObjects {
    bytes: usize,
    seen_large: HashSet<String>,
    by_oid: HashMap<String, (RawObjectType, Vec<u8>)>,
}

impl ProjectionCache {
    const MAX_BYTES: usize = 8 * 1024 * 1024;
    const MAX_OBJECT: usize = 256 * 1024;
    const MAX_ENTRIES: usize = 4096;

    pub(crate) fn get(
        &self,
        oid: &str,
        expected: RawObjectType,
    ) -> Result<Option<Vec<u8>>, MegaError> {
        let cache = self
            .entries
            .lock()
            .map_err(|_| TracesError::ObjectIntegrity)?;
        match cache.by_oid.get(oid) {
            Some((kind, bytes)) if *kind == expected => Ok(Some(bytes.clone())),
            Some(_) => Err(TracesError::ObjectIntegrity.into()),
            None => Ok(None),
        }
    }

    fn insert(&self, oid: &str, kind: RawObjectType, bytes: &[u8]) -> Result<(), MegaError> {
        if bytes.len() > Self::MAX_OBJECT {
            return Ok(());
        }
        let mut cache = self
            .entries
            .lock()
            .map_err(|_| TracesError::ObjectIntegrity)?;
        // An append-only transcript has many distinct, never reused tails.
        // Give larger blobs a second-hit admission policy so they cannot
        // evict all of the recurring prefix. Charge for the history too.
        if kind == RawObjectType::Blob && bytes.len() > 16 * 1024 && !cache.seen_large.contains(oid)
        {
            if cache.seen_large.len() < Self::MAX_ENTRIES && cache.bytes + 256 <= Self::MAX_BYTES {
                cache.seen_large.insert(oid.to_owned());
                cache.bytes += 256;
            }
            return Ok(());
        }
        let charge = bytes.len() + 512;
        if cache.bytes + charge <= Self::MAX_BYTES
            && cache.by_oid.len() < Self::MAX_ENTRIES
            && !cache.by_oid.contains_key(oid)
        {
            cache.by_oid.insert(oid.to_owned(), (kind, bytes.to_vec()));
            cache.bytes += charge;
        }
        Ok(())
    }
}

pub(crate) struct TraceProjectionService<'a> {
    objects: TraceObjectService,
    cache: Option<&'a ProjectionCache>,
}

impl<'a> TraceProjectionService<'a> {
    pub(crate) fn new(objects: TraceObjectService) -> Self {
        Self {
            objects,
            cache: None,
        }
    }

    pub(crate) fn for_transaction(objects: TraceObjectService, cache: &'a ProjectionCache) -> Self {
        Self {
            objects,
            cache: Some(cache),
        }
    }

    /// Parse every checkpoint in the tree of `commit_oid` in `stream_id`.
    ///
    /// `db` is the caller's connection, including an open transaction. The
    /// journal tip and checkpoint directory trees must be visible. Optional non-members degrade
    /// inside the reader; a visible member's integrity failure stays
    /// `object_integrity`.
    pub(crate) async fn checkpoints_at_commit<D>(
        &self,
        db: &D,
        stream_id: &str,
        commit_oid: &str,
        control: &impl RawReadControl,
    ) -> Result<CommitCheckpoints, MegaError>
    where
        D: ConnectionTrait,
    {
        self.new_checkpoints(
            db,
            stream_id,
            commit_oid,
            None,
            &Default::default(),
            control,
        )
        .await
    }

    pub(crate) async fn new_checkpoints<D: ConnectionTrait>(
        &self,
        db: &D,
        stream_id: &str,
        commit_oid: &str,
        old_tip: Option<&str>,
        known: &std::collections::HashMap<String, String>,
        control: &impl RawReadControl,
    ) -> Result<CommitCheckpoints, MegaError> {
        let stream = trace_stream::Entity::find_by_id(stream_id.to_owned())
            .one(db)
            .await?
            .ok_or(TracesError::UnknownScope)?;
        let hash_bytes = match stream.hash_kind.as_str() {
            "sha1" => 20,
            "sha256" => 32,
            _ => return Err(TracesError::ObjectIntegrity.into()),
        };
        let reader = StreamReader {
            objects: &self.objects,
            cache: self.cache,
            db,
            stream_id,
            hash_kind: &stream.hash_kind,
            control,
        };
        let commit_oid = commit_oid.to_ascii_lowercase();
        let commit = reader
            .read_member(&commit_oid, RawObjectType::Commit)
            .await?;
        let code_commit = parser::code_commit_trailer(&commit);
        let links = verified_commit_links(&commit, hash_bytes * 2, control)
            .map_err(|_| MegaError::from(TracesError::ObjectIntegrity))?;
        let root = reader.structural_tree(&links.tree).await?;
        let mut checkpoints = Vec::new();
        let mut schemas = Vec::new();
        if let Some(checkpoint_root) = parser::checkpoint_root(&root, hash_bytes, control)? {
            let prefixes = reader.structural_tree(&checkpoint_root).await?;
            for prefix in parser::checkpoint_children(&prefixes, hash_bytes, control)? {
                control.checkpoint().await?;
                if checkpoints.len() >= MAX_CHECKPOINTS {
                    return Err(TracesError::ResponseBudget.into());
                }
                if prefix.mode != RawTreeMode::Tree {
                    checkpoints.push(CheckpointParse::Invalid {
                        key: parser::raw_key(prefix.name, b""),
                        tree_oid: prefix.oid,
                        reason: InvalidCheckpoint::LayoutMode,
                    });
                    schemas.push(CaptureSchema::Unsupported);
                    continue;
                }
                let leaves = reader.structural_tree(&prefix.oid).await?;
                for leaf in parser::checkpoint_children(&leaves, hash_bytes, control)? {
                    control.checkpoint().await?;
                    if checkpoints.len() >= MAX_CHECKPOINTS {
                        return Err(TracesError::ResponseBudget.into());
                    }
                    let (checkpoint, schema) =
                        match (leaf.mode, parser::checkpoint_id(prefix.name, leaf.name)) {
                            (RawTreeMode::Tree, Ok(checkpoint_id)) => {
                                if let Some(tree) = known.get(&checkpoint_id) {
                                    if tree != &leaf.oid {
                                        return Err(TracesError::ObjectIntegrity.into());
                                    }
                                    continue;
                                }
                                // A large first publication can contain hundreds of
                                // checkpoints. Bound each descriptor as well as the batch.
                                tokio::time::timeout(
                                    Duration::from_secs(30),
                                    reader.checkpoint(CheckpointLocation {
                                        checkpoint_id,
                                        tree_oid: leaf.oid,
                                    }),
                                )
                                .await
                                .map_err(|_| TracesError::QueryTimeout)??
                            }
                            (mode, id) => (
                                CheckpointParse::Invalid {
                                    key: parser::raw_key(prefix.name, leaf.name),
                                    tree_oid: leaf.oid,
                                    reason: if mode == RawTreeMode::Tree {
                                        id.err().unwrap_or(InvalidCheckpoint::LayoutKey)
                                    } else {
                                        InvalidCheckpoint::LayoutMode
                                    },
                                },
                                CaptureSchema::Unsupported,
                            ),
                        };
                    checkpoints.push(checkpoint);
                    schemas.push(schema);
                    tracing::trace!(
                        completed = checkpoints.len(),
                        "trace snapshot descriptor verified"
                    );
                }
            }
        }
        reader
            .link_sources(&commit_oid, old_tip, hash_bytes, &mut checkpoints)
            .await?;
        control.check()?;
        Ok(CommitCheckpoints {
            commit_oid,
            root_tree: links.tree,
            parents: links.parents,
            code_commit,
            schemas,
            checkpoints,
        })
    }
}

struct StreamReader<'a, D, C> {
    objects: &'a TraceObjectService,
    cache: Option<&'a ProjectionCache>,
    db: &'a D,
    stream_id: &'a str,
    hash_kind: &'a str,
    control: &'a C,
}

impl<D, C> StreamReader<'_, D, C>
where
    D: ConnectionTrait,
    C: RawReadControl,
{
    /// Journal tip. Missing membership is an integrity error, not a degraded reference.
    async fn read_member(&self, oid: &str, expected: RawObjectType) -> Result<Vec<u8>, MegaError> {
        self.control.check()?;
        self.load_visible(oid, expected).await
    }

    // A missing directory is not an empty Git tree. Both replay passes
    // would otherwise agree on a truncated checkpoint inventory.
    async fn structural_tree(&self, oid: &str) -> Result<Vec<u8>, MegaError> {
        self.read_reference(oid, RawObjectType::Tree, true).await
    }

    /// Nested reference. A non-member or an unparseable id degrades to empty
    /// bytes. A visible member still fails closed on integrity.
    async fn read(&self, oid: &str, expected: RawObjectType) -> Result<Vec<u8>, MegaError> {
        self.read_reference(oid, expected, false).await
    }

    async fn read_reference(
        &self,
        oid: &str,
        expected: RawObjectType,
        required: bool,
    ) -> Result<Vec<u8>, MegaError> {
        self.control.check()?;
        let missing = || {
            if required {
                Err(MegaError::from(TracesError::ObjectIntegrity))
            } else {
                Ok(Vec::new())
            }
        };
        if !oid_shape(self.hash_kind, oid) {
            return missing();
        }
        if let Some(cache) = self.cache
            && let Some(bytes) = cache.get(oid, expected)?
        {
            return Ok(bytes);
        }
        if !self.visible_member(oid).await? {
            return missing();
        }
        let bytes = self.load_visible(oid, expected).await?;
        if let Some(cache) = self.cache {
            cache.insert(oid, expected, &bytes)?;
        }
        Ok(bytes)
    }

    async fn load_visible(&self, oid: &str, expected: RawObjectType) -> Result<Vec<u8>, MegaError> {
        let object = self
            .objects
            .read_fetch_member(self.db, self.stream_id, self.hash_kind, oid, self.control)
            .await?;
        if object.object_type() != expected {
            return Err(TracesError::ObjectIntegrity.into());
        }
        Ok(object.into_bytes())
    }

    async fn visible_member(&self, oid: &str) -> Result<bool, MegaError> {
        // Pin membership until commit. The projection transaction already
        // holds the corresponding storage-state lock for this stream.
        let lock = if self.cache.is_some() {
            " FOR SHARE"
        } else {
            ""
        };
        let row = self
            .db
            .query_one_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                format!(
                    "SELECT visible FROM trace_object
                 WHERE stream_id COLLATE \"C\" = $1 COLLATE \"C\"
                   AND hash_kind COLLATE \"C\" = $2 COLLATE \"C\"
                   AND oid COLLATE \"C\" = $3 COLLATE \"C\"{lock}"
                ),
                [self.stream_id.into(), self.hash_kind.into(), oid.into()],
            ))
            .await
            .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
        let Some(row) = row else {
            return Ok(false);
        };
        row.try_get("", "visible")
            .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))
    }
    /// Walk only a proven linear history. Merges and missing ancestry
    /// have no unambiguous introducer and must never inherit the tip trailer.
    async fn link_sources(
        &self,
        tip: &str,
        old_tip: Option<&str>,
        hash_bytes: usize,
        checkpoints: &mut [CheckpointParse],
    ) -> Result<(), MegaError> {
        let mut pending: std::collections::HashMap<_, _> = checkpoints
            .iter_mut()
            .filter_map(|c| match c {
                CheckpointParse::Parsed(p) => Some((p.location.checkpoint_id.clone(), p)),
                _ => None,
            })
            .collect();
        let mut current = tip.to_owned();
        let mut seen = std::collections::HashSet::new();
        while !pending.is_empty()
            && Some(current.as_str()) != old_tip
            && seen.insert(current.clone())
        {
            self.control.checkpoint().await?;
            let commit = self.read(&current, RawObjectType::Commit).await?;
            if commit.is_empty() {
                break;
            }
            let links = verified_commit_links(&commit, hash_bytes * 2, self.control)
                .map_err(|_| MegaError::from(TracesError::ObjectIntegrity))?;
            if links.parents.len() > 1 {
                break;
            }
            let parent = links.parents.first();
            if let Some((key, oid)) = parser::source_pair(&commit)
                && let Some(parsed) = pending.get_mut(key)
                && self
                    .tree_for_key(&links.tree, key, hash_bytes)
                    .await?
                    .as_deref()
                    == Some(&parsed.location.tree_oid)
            {
                let introduced = if let Some(parent) = parent {
                    let parent_commit = self.read(parent, RawObjectType::Commit).await?;
                    if parent_commit.is_empty() {
                        break;
                    }
                    let links = verified_commit_links(&parent_commit, hash_bytes * 2, self.control)
                        .map_err(|_| MegaError::from(TracesError::ObjectIntegrity))?;
                    self.tree_for_key(&links.tree, key, hash_bytes)
                        .await?
                        .is_none()
                } else {
                    true
                };
                if introduced {
                    parsed.source_code_oid = Some(oid);
                    pending.remove(key);
                }
            }
            let Some(parent) = parent else {
                break;
            };
            current = parent.clone();
        }
        Ok(())
    }

    async fn tree_for_key(
        &self,
        root: &str,
        key: &str,
        hash_bytes: usize,
    ) -> Result<Option<String>, MegaError> {
        let mut tree = root.to_owned();
        for name in [
            parser::CHECKPOINT_ROOT,
            &key.as_bytes()[..2],
            &key.as_bytes()[2..],
        ] {
            let bytes = self.read_member(&tree, RawObjectType::Tree).await?;
            let mut children = parser::checkpoint_children(&bytes, hash_bytes, self.control)?
                .into_iter()
                .filter(|child| child.name == name);
            let Some(child) = children.next() else {
                return Ok(None);
            };
            if children.next().is_some() || child.mode != RawTreeMode::Tree {
                return Ok(Some(String::new()));
            }
            tree = child.oid;
        }
        Ok(Some(tree))
    }
    async fn checkpoint(
        &self,
        location: CheckpointLocation,
    ) -> Result<(CheckpointParse, CaptureSchema), MegaError> {
        let hash_bytes = if self.hash_kind == "sha256" { 32 } else { 20 };
        let tree = self.structural_tree(&location.tree_oid).await?;
        let roles = match parser::checkpoint_roles(&tree, hash_bytes, self.control)? {
            Ok(roles) => roles,
            Err(reason) => {
                return Ok((
                    CheckpointParse::Invalid {
                        key: location.checkpoint_id,
                        tree_oid: location.tree_oid,
                        reason,
                    },
                    CaptureSchema::Unsupported,
                ));
            }
        };
        let metadata = match &roles.metadata {
            Some(oid) => self.read(oid, RawObjectType::Blob).await?,
            None => Vec::new(),
        };
        let manifest = match &roles.manifest {
            Some(oid) => self.read(oid, RawObjectType::Blob).await?,
            None => Vec::new(),
        };
        let parsed = parser::parse_checkpoint(location, &roles, &metadata, &manifest);
        let schema = parser::classify_capture(&metadata, &manifest);
        let CheckpointParse::Parsed(mut parsed) = parsed else {
            return Ok((parsed, schema));
        };
        match manifest::verify_snapshot(
            &manifest,
            &parsed.location.tree_oid,
            hash_bytes,
            self.control,
            self,
        )
        .await?
        {
            Ok(descriptor) => {
                parsed.transcript = descriptor;
                Ok((CheckpointParse::Parsed(parsed), schema))
            }
            Err(reason) => Ok((
                CheckpointParse::Invalid {
                    key: parsed.location.checkpoint_id,
                    tree_oid: parsed.location.tree_oid,
                    reason,
                },
                schema,
            )),
        }
    }
}

fn oid_shape(hash_kind: &str, oid: &str) -> bool {
    let width = match hash_kind {
        "sha1" => 40,
        "sha256" => 64,
        _ => return false,
    };
    oid.len() == width && oid.bytes().all(|byte| byte.is_ascii_hexdigit())
}

impl<D, C> ManifestStore for StreamReader<'_, D, C>
where
    D: ConnectionTrait,
    C: RawReadControl,
{
    async fn load(&self, oid: &str, kind: RawObjectType) -> Result<Vec<u8>, MegaError> {
        self.read(oid, kind).await
    }
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use chrono::Utc;
    use git_internal::{hash::HashKind, internal::object::types::ObjectType};
    use sea_orm::{
        ActiveModelTrait, ColumnTrait, DatabaseConnection, PaginatorTrait, QueryFilter, Set,
    };
    use uuid::Uuid;

    use super::*;
    use crate::{
        callisto::{trace_object, trace_principal, trace_target},
        ceres::traces::{
            admission::IngestAdmission,
            ingest::decode_wire_pack,
            publication::tests::{Fixture, local_store},
        },
        jupiter::{
            migration::apply_migrations, service::trace_object_service::raw_object_oid,
            tests::test_db_connection,
        },
    };

    /// Real Libra traces pack fetched from the H1 TraceRepo after an
    /// `agent push --mega2` of three seeded checkpoints (two temporary, one
    /// committed). See `tests/data/traces/README.md`.
    const LIBRA_H2_PACK: &[u8] =
        include_bytes!("../../../tests/data/traces/libra-h2-three-checkpoints.pack");
    const LIBRA_H2_TIP: &str = "d9bf5910abfdcd70f6ba5ec0ec1c69ba453075f7";

    #[test]
    fn projection_cache_bounds_and_types() {
        let cache = ProjectionCache::default();
        let blob = RawObjectType::Blob;
        let block = vec![1; ProjectionCache::MAX_OBJECT];
        for n in 0..40 {
            let oid = format!("{n:040x}");
            cache.insert(&oid, blob, &block).unwrap();
            assert!(cache.get(&oid, blob).unwrap().is_none());
            cache.insert(&oid, blob, &block).unwrap();
        }
        let first = "0".repeat(40);
        assert_eq!(cache.get(&first, blob).unwrap().unwrap(), block);
        assert!(cache.get(&first, RawObjectType::Tree).is_err());
        assert!(cache.get(&format!("{:040x}", 39), blob).unwrap().is_none());
        let next = ProjectionCache::default();
        assert!(next.get(&first, blob).unwrap().is_none());
        next.insert(&first, blob, &vec![0; ProjectionCache::MAX_OBJECT + 1])
            .unwrap();
        assert!(next.get(&first, blob).unwrap().is_none());
    }

    fn budget() -> ProjectionControl {
        ProjectionControl::new(Duration::from_secs(30))
    }

    async fn database() -> (tempfile::TempDir, DatabaseConnection) {
        let directory = tempfile::tempdir().unwrap();
        let db = test_db_connection(directory.path()).await;
        apply_migrations(&db, true).await.unwrap();
        (directory, db)
    }

    async fn stream(db: &DatabaseConnection, hash_kind: &str) -> String {
        let now = Utc::now().fixed_offset();
        let principal = trace_principal::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        let target_id = Uuid::new_v4().to_string();
        trace_target::ActiveModel {
            id: Set(target_id.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/project/{target_id}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap();
        trace_stream::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal.id),
            target_id: Set(target_id),
            source_repo_id: Set("libra-h2-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set(hash_kind.to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .unwrap()
        .id
    }

    /// Store raw objects and their visible membership for `stream_id`.
    async fn archive(
        db: &DatabaseConnection,
        objects: &TraceObjectService,
        stream_id: &str,
        hash_kind: &str,
        entries: &[(String, Vec<u8>)],
    ) {
        for (oid, bytes) in entries {
            objects
                .put_raw(stream_id, hash_kind, oid, bytes)
                .await
                .unwrap();
            trace_object::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                stream_id: Set(stream_id.to_owned()),
                hash_kind: Set(hash_kind.to_owned()),
                oid: Set(oid.clone()),
                visible: Set(true),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .unwrap();
        }
    }

    async fn libra_objects() -> Vec<(String, Vec<u8>)> {
        let decoded =
            decode_wire_pack(&mut IngestAdmission::start(), HashKind::Sha1, LIBRA_H2_PACK)
                .await
                .unwrap();
        let mut out = Vec::new();
        for (kind, payload) in decoded.entries() {
            let raw_type = match kind {
                ObjectType::Commit => RawObjectType::Commit,
                ObjectType::Tree => RawObjectType::Tree,
                ObjectType::Blob => RawObjectType::Blob,
                ObjectType::Tag => RawObjectType::Tag,
                other => panic!("unexpected {other:?}"),
            };
            let oid = raw_object_oid("sha1", raw_type, payload, &budget())
                .await
                .unwrap();
            out.push((oid, payload.to_vec()));
        }
        out
    }

    #[tokio::test]
    async fn checkpoint_parse_projection_real_libra_history() {
        let (_db_dir, db) = database().await;
        let (_store_dir, store) = local_store().await;
        let objects = TraceObjectService::new(store);
        let stream_id = stream(&db, "sha1").await;
        let entries = libra_objects().await;
        assert_eq!(entries.len(), 33, "the fixture pack holds the full closure");
        archive(&db, &objects, &stream_id, "sha1", &entries).await;
        let service = TraceProjectionService::new(objects);

        let tip = service
            .checkpoints_at_commit(&db, &stream_id, LIBRA_H2_TIP, &budget())
            .await
            .unwrap();
        assert_eq!(tip.root_tree, "1282df59d3908488a1dfc2e9d9621b4539b6e4b6");
        assert_eq!(tip.parents, ["ad49fd98a85bcbb30d754b4d2ed63ca4061753a8"]);
        let parsed: BTreeMap<_, _> = tip
            .checkpoints
            .iter()
            .map(|checkpoint| match checkpoint {
                CheckpointParse::Parsed(parsed) => (
                    parsed.location.checkpoint_id.clone(),
                    (
                        parsed.location.tree_oid.clone(),
                        parsed.metadata_oid.clone(),
                        parsed.manifest_oid.clone(),
                    ),
                ),
                other => panic!("real Libra checkpoint did not parse: {other:?}"),
            })
            .collect();
        assert_eq!(
            parsed.keys().cloned().collect::<Vec<_>>(),
            [
                "1c6cc65e-f8bd-409a-8f0e-69fda086a5d0",
                "b09030ec-0419-4fd9-861e-0252c2ae7a00",
                "d7cf0133-e2f6-425b-81e7-d44dc0540e02",
            ]
        );
        let committed = &parsed["1c6cc65e-f8bd-409a-8f0e-69fda086a5d0"];
        assert_eq!(committed.1, "00f0558c1153658d99dd0068a7c3146d7caeb871");
        assert_eq!(committed.2, "99e59a9a157f71fc5ed9ef46a0836da18df113fb");
        // The checkpoint tree OID is the raw `checkpoint/1c/<rest>` entry.
        let name = b"40000 6cc65e-f8bd-409a-8f0e-69fda086a5d0\0";
        let prefix_tree = entries
            .iter()
            .find(|(_, bytes)| bytes.windows(name.len()).any(|window| window == name))
            .expect("prefix tree");
        let raw_entry_oid = {
            let at = prefix_tree
                .1
                .windows(name.len())
                .position(|window| window == name)
                .unwrap()
                + name.len();
            hex::encode(&prefix_tree.1[at..at + 20])
        };
        assert_eq!(committed.0, raw_entry_oid);

        let parent = service
            .checkpoints_at_commit(&db, &stream_id, &tip.parents[0], &budget())
            .await
            .unwrap();
        assert_eq!(
            parent.checkpoints.len(),
            2,
            "each Libra commit carries all checkpoints so far"
        );
        assert!(
            parent
                .checkpoints
                .iter()
                .all(|checkpoint| matches!(checkpoint, CheckpointParse::Parsed(_)))
        );
    }

    #[tokio::test]
    async fn checkpoint_parse_projection_invalid_keeps_archive() {
        let (_db_dir, db) = database().await;
        let (_store_dir, store) = local_store().await;
        let objects = TraceObjectService::new(store);
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            let mut fixture = Fixture::new(kind);
            let hash_kind = fixture.hash_kind();
            let good_metadata = fixture.object("blob", br#"{"checkpoint_id":"abcd"}"#);
            let good_manifest = fixture.object("blob", br#"{"checkpoint_id":"abcd"}"#);
            let good = fixture.tree(&[
                ("100644", b"manifest.json", &good_manifest),
                ("100644", b"metadata.json", &good_metadata),
            ]);
            let not_json = fixture.object("blob", b"{not json");
            let broken = fixture.tree(&[
                ("100644", b"manifest.json", &good_manifest),
                ("100644", b"metadata.json", &not_json),
            ]);
            let other = fixture.object("blob", br#"{"checkpoint_id":"zzzz"}"#);
            let mismatch = fixture.tree(&[
                ("100644", b"manifest.json", &other),
                ("100644", b"metadata.json", &good_metadata),
            ]);
            let no_manifest = fixture.tree(&[("100644", b"metadata.json", &good_metadata)]);
            let stray = fixture.object("blob", b"stray");
            let prefix_ab = fixture.tree(&[
                ("40000", b"cd", &good),
                ("40000", b"ef", &broken),
                ("40000", b"gh", &mismatch),
                ("40000", b"ij", &no_manifest),
                ("100644", b"kl", &stray),
            ]);
            let prefix_bad = fixture.tree(&[("40000", b"x", &good)]);
            let checkpoints = fixture.tree(&[
                ("40000", b"ab", &prefix_ab),
                ("40000", b"abc", &prefix_bad),
                ("100644", b"zz", &stray),
            ]);
            let root = fixture.tree(&[("40000", b"checkpoint", &checkpoints)]);
            let commit = fixture.commit(&root, None);
            let stream_id = stream(&db, hash_kind).await;
            let entries: Vec<_> = fixture
                .objects
                .iter()
                .map(|(oid, _, bytes)| (oid.clone(), bytes.clone()))
                .collect();
            archive(&db, &objects, &stream_id, hash_kind, &entries).await;
            let service = TraceProjectionService::new(objects.clone());
            let result = service
                .checkpoints_at_commit(&db, &stream_id, &commit, &budget())
                .await
                .unwrap();
            let summary: Vec<_> = result
                .checkpoints
                .iter()
                .map(|checkpoint| match checkpoint {
                    CheckpointParse::Parsed(parsed) => {
                        (parsed.location.checkpoint_id.clone(), "parsed")
                    }
                    CheckpointParse::Invalid { key, reason, .. } => (key.clone(), reason.as_str()),
                })
                .collect();
            assert_eq!(
                summary,
                [
                    ("abcd".to_owned(), "parsed"),
                    ("abef".to_owned(), "metadata_not_object"),
                    ("abgh".to_owned(), "id_mismatch"),
                    ("abij".to_owned(), "missing_manifest"),
                    ("ab/kl".to_owned(), "layout_mode"),
                    ("abc/x".to_owned(), "layout_key"),
                    ("zz/".to_owned(), "layout_mode"),
                ],
                "{hash_kind}"
            );
            // Invalid captures leave every archived object readable.
            for (oid, bytes) in &entries {
                assert_eq!(
                    objects
                        .get_raw(&stream_id, hash_kind, oid)
                        .await
                        .unwrap()
                        .as_deref(),
                    Some(bytes.as_slice())
                );
            }
            assert_eq!(
                trace_object::Entity::find()
                    .filter(trace_object::Column::StreamId.eq(&stream_id))
                    .filter(trace_object::Column::Visible.eq(true))
                    .count(&db)
                    .await
                    .unwrap(),
                entries.len() as u64
            );

            // A commit outside the stream membership is an integrity error.
            let foreign = stream(&db, hash_kind).await;
            assert!(matches!(
                service
                    .checkpoints_at_commit(&db, &foreign, &commit, &budget())
                    .await,
                Err(MegaError::Traces(TracesError::ObjectIntegrity))
            ));
            // A tree OID passed as a commit is rejected by type.
            assert!(matches!(
                service
                    .checkpoints_at_commit(&db, &stream_id, &root, &budget())
                    .await,
                Err(MegaError::Traces(TracesError::ObjectIntegrity))
            ));
        }
        assert!(matches!(
            TraceProjectionService::new(objects)
                .checkpoints_at_commit(&db, &Uuid::new_v4().to_string(), LIBRA_H2_TIP, &budget())
                .await,
            Err(MegaError::Traces(TracesError::UnknownScope))
        ));
    }

    #[tokio::test]
    async fn checkpoint_parse_projection_without_checkpoints_and_deadline() {
        let (_db_dir, db) = database().await;
        let (_store_dir, store) = local_store().await;
        let objects = TraceObjectService::new(store);
        let mut fixture = Fixture::new(HashKind::Sha1);
        let blob = fixture.object("blob", b"plain");
        let root = fixture.tree(&[("100644", b"checkpoint", &blob)]);
        let commit = fixture.commit(&root, None);
        let stream_id = stream(&db, "sha1").await;
        let entries: Vec<_> = fixture
            .objects
            .iter()
            .map(|(oid, _, bytes)| (oid.clone(), bytes.clone()))
            .collect();
        archive(&db, &objects, &stream_id, "sha1", &entries).await;
        let service = TraceProjectionService::new(objects);
        let result = service
            .checkpoints_at_commit(&db, &stream_id, &commit, &budget())
            .await
            .unwrap();
        assert!(
            result.checkpoints.is_empty(),
            "a blob named checkpoint is not a root"
        );
        assert!(matches!(
            service
                .checkpoints_at_commit(
                    &db,
                    &stream_id,
                    &commit,
                    &ProjectionControl::new(Duration::ZERO)
                )
                .await,
            Err(MegaError::Traces(TracesError::QueryTimeout))
        ));
    }

    #[tokio::test]
    async fn resource_integrity_projection_real_and_invalid_keeps_archive() {
        let (_db_dir, db) = database().await;
        let (_store_dir, store) = local_store().await;
        let objects = TraceObjectService::new(store);
        let stream_id = stream(&db, "sha1").await;
        let entries = libra_objects().await;
        archive(&db, &objects, &stream_id, "sha1", &entries).await;
        let service = TraceProjectionService::new(objects.clone());
        let tip = service
            .checkpoints_at_commit(&db, &stream_id, LIBRA_H2_TIP, &budget())
            .await
            .unwrap();
        assert!(
            tip.checkpoints
                .iter()
                .all(|checkpoint| matches!(checkpoint, CheckpointParse::Parsed(_))),
            "real Libra resources match their manifest: {:?}",
            tip.checkpoints
        );

        let mut fixture = Fixture::new(HashKind::Sha1);
        let metadata_bytes = br#"{"checkpoint_id":"abcd"}"#;
        let metadata = fixture.object("blob", metadata_bytes);
        let missing = fixture.object("blob", b"not-the-declared-path");
        let manifest_body = format!(
            r#"{{"entries":{{"metadata":{{"path":"metadata.json","oid":"{metadata}","byte_len":{metadata_len}}},"lifecycle_events":{{"path":"events/lifecycle.jsonl","oid":"{missing}","byte_len":21}},"transcript":{{"path":"transcript/claude_code.jsonl","oid":"{missing}","byte_len":21}},"redaction_report":{{"path":"redaction_report.json","oid":"{missing}","byte_len":21}},"content_hash":{{"path":"content_hash.txt","oid":"{missing}","byte_len":21}}}},"content_hash":{{"algorithm":"sha256","path":"content_hash.txt","coverage":["metadata","lifecycle_events","transcript","redaction_report"]}}}}"#,
            metadata_len = metadata_bytes.len()
        );
        let manifest = fixture.object("blob", manifest_body.as_bytes());
        let leaf = fixture.tree(&[
            ("100644", b"manifest.json", &manifest),
            ("100644", b"metadata.json", &metadata),
            ("100644", b"stray", &missing),
        ]);
        let prefix = fixture.tree(&[("40000", b"cd", &leaf)]);
        let checkpoints = fixture.tree(&[("40000", b"ab", &prefix)]);
        let root = fixture.tree(&[("40000", b"checkpoint", &checkpoints)]);
        let commit = fixture.commit(&root, None);
        let broken: Vec<_> = fixture
            .objects
            .iter()
            .map(|(oid, _, bytes)| (oid.clone(), bytes.clone()))
            .collect();
        let broken_stream = stream(&db, "sha1").await;
        archive(&db, &objects, &broken_stream, "sha1", &broken).await;
        let result = service
            .checkpoints_at_commit(&db, &broken_stream, &commit, &budget())
            .await
            .unwrap();
        assert!(matches!(
            result.checkpoints.as_slice(),
            [CheckpointParse::Invalid {
                reason: InvalidCheckpoint::PartPath,
                ..
            }]
        ));
        for (oid, bytes) in &broken {
            assert_eq!(
                objects
                    .get_raw(&broken_stream, "sha1", oid)
                    .await
                    .unwrap()
                    .as_deref(),
                Some(bytes.as_slice()),
                "an invalid resource leaves the archive in place"
            );
        }
    }

    #[tokio::test]
    async fn capture_schema_projection_keeps_trailer_off_the_parent_list() {
        let (_db_dir, db) = database().await;
        let (_store_dir, store) = local_store().await;
        let objects = TraceObjectService::new(store);
        let stream_id = stream(&db, "sha1").await;
        let code = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
        let git_parent = "cccccccccccccccccccccccccccccccccccccccc";
        let mut fixture = Fixture::new(HashKind::Sha1);
        let metadata_bytes = br#"{"schema_version":2,"checkpoint_id":"abcd","agent_kind":"claude_code","created_at":1700000000}"#;
        let manifest_bytes = br#"{"schema_version":1,"checkpoint_id":"abcd","entries":{"lifecycle_events":{"schema_version":2},"transcript":{"redaction":"redacted"}}}"#;
        let metadata = fixture.object("blob", metadata_bytes);
        let manifest = fixture.object("blob", manifest_bytes);
        let leaf = fixture.tree(&[
            ("100644", b"manifest.json", &manifest),
            ("100644", b"metadata.json", &metadata),
        ]);
        let prefix = fixture.tree(&[("40000", b"cd", &leaf)]);
        let checkpoints = fixture.tree(&[("40000", b"ab", &prefix)]);
        let root = fixture.tree(&[("40000", b"checkpoint", &checkpoints)]);
        let commit_bytes = format!(
            "tree {root}\nparent {git_parent}\nauthor Test <test@example.test> 0 +0000\ncommitter Test <test@example.test> 0 +0000\n\ncheckpoint\n\nLibra-Parent-Commit: {code}\n"
        );
        let commit = fixture.object("commit", commit_bytes.as_bytes());
        let stored: Vec<_> = fixture
            .objects
            .iter()
            .map(|(oid, _, bytes)| (oid.clone(), bytes.clone()))
            .collect();
        archive(&db, &objects, &stream_id, "sha1", &stored).await;
        let service = TraceProjectionService::new(objects.clone());
        let result = service
            .checkpoints_at_commit(&db, &stream_id, &commit, &budget())
            .await
            .unwrap();
        assert_eq!(result.parents, [git_parent]);
        assert_eq!(result.code_commit.as_deref(), Some(code));
        assert!(!result.parents.iter().any(|parent| parent == code));
        assert!(matches!(
            result.schemas.as_slice(),
            [CaptureSchema::Supported {
                agent_kind,
                created_at: 1_700_000_000,
                redacted: true,
                missing_raw: false,
            }] if agent_kind == "claude_code"
        ));
        for (oid, bytes) in &stored {
            assert_eq!(
                objects
                    .get_raw(&stream_id, "sha1", oid)
                    .await
                    .unwrap()
                    .as_deref(),
                Some(bytes.as_slice())
            );
        }

        let mut unknown = Fixture::new(HashKind::Sha1);
        let metadata = unknown.object(
            "blob",
            br#"{"schema_version":9,"checkpoint_id":"abcd","created_at":1700000000}"#,
        );
        let manifest = unknown.object("blob", br#"{"schema_version":9,"checkpoint_id":"abcd"}"#);
        let leaf = unknown.tree(&[
            ("100644", b"manifest.json", &manifest),
            ("100644", b"metadata.json", &metadata),
        ]);
        let prefix = unknown.tree(&[("40000", b"cd", &leaf)]);
        let checkpoints = unknown.tree(&[("40000", b"ab", &prefix)]);
        let root = unknown.tree(&[("40000", b"checkpoint", &checkpoints)]);
        let commit = unknown.commit(&root, None);
        let stored: Vec<_> = unknown
            .objects
            .iter()
            .map(|(oid, _, bytes)| (oid.clone(), bytes.clone()))
            .collect();
        let unknown_stream = stream(&db, "sha1").await;
        archive(&db, &objects, &unknown_stream, "sha1", &stored).await;
        let result = service
            .checkpoints_at_commit(&db, &unknown_stream, &commit, &budget())
            .await
            .unwrap();
        assert!(matches!(
            result.checkpoints.as_slice(),
            [CheckpointParse::Parsed(_)]
        ));
        assert_eq!(result.schemas, [CaptureSchema::Unsupported]);
        assert!(result.code_commit.is_none());
        assert!(result.parents.is_empty());
    }
}
