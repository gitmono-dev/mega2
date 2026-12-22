//! Immutable projection storage shared by fixed native scopes and composite
//! views. Only a descriptor root can start a read, never a client-supplied ID.
use std::collections::{BTreeMap, BTreeSet};

use mst2_codec::metapage::{Entry, EntryKind, Page, page_id};
use sea_orm::{
    ConnectionTrait, DatabaseConnection, DatabaseTransaction, DbBackend, QueryResult, Statement,
    TransactionTrait, Value,
};
use sha2::{Digest, Sha256};

use super::{
    Storage,
    base_storage::StorageConnector,
    native_chunk_map::capture_schema,
    native_snapshot_session::MetadataRouteRequest,
    qualified_metadata_family::{RootedDirectoryWindow, RootedLookupBatch, RootedLookupStatus},
    storage_locator::{LocatorKind, StorageLocator},
};
use crate::ceres::snapshot::{
    error::{SnapshotError, SnapshotErrorCode},
    namespace::projection::{Delta, Directory, Id, Info, Link, Summary, integrity},
    retention_dag::MetadataPagePayload,
    runtime::SnapshotContext,
    view::{abs_view_path, validate_scope_relative_path},
};

type Result<T> = std::result::Result<T, SnapshotError>;
type Pages = Vec<(Id, Vec<u8>)>;

pub(crate) fn projected(storage: &Storage, ctx: &SnapshotContext) -> bool {
    !storage.config().mst2.publication_enabled || ctx.lease_id.starts_with("ns-")
}

#[derive(Clone)]
pub(crate) struct ProjectionDb {
    pub(super) db: DatabaseConnection,
    prefix: String,
}

pub(super) fn db_error(error: impl std::fmt::Display) -> SnapshotError {
    tracing::warn!(%error,"fixed projection storage error");
    SnapshotError::new(
        SnapshotErrorCode::Internal,
        "fixed projection storage error",
    )
}
pub(super) fn id(row: &QueryResult, column: &str) -> Result<Id> {
    row.try_get::<Vec<u8>>("", column)
        .map_err(db_error)?
        .try_into()
        .map_err(|_| integrity("invalid persisted projection digest"))
}

fn missing() -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::MetadataNotReady,
        "fixed projection is incomplete",
    )
}
fn absent() -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::PathNotFound,
        "fixed metadata route does not resolve",
    )
}

impl ProjectionDb {
    pub(crate) async fn open(storage: &Storage) -> Result<Self> {
        let db = storage.mono_storage().get_connection().clone();
        let schema = capture_schema(&db).await?;
        Ok(Self {
            db,
            prefix: format!("\"{}\".", schema.replace('"', "\"\"")),
        })
    }

    #[cfg(test)]
    pub(crate) async fn for_connection(db: DatabaseConnection) -> Result<Self> {
        let schema = capture_schema(&db).await?;
        Ok(Self {
            db,
            prefix: format!("\"{}\".", schema.replace('"', "\"\"")),
        })
    }

    pub(super) fn sql<const N: usize>(&self, sql: &str, values: [Value; N]) -> Statement {
        Statement::from_sql_and_values(DbBackend::Postgres, sql.replace("@.", &self.prefix), values)
    }

    pub(super) async fn directory(&self, key: Id) -> Result<Directory> {
        self.load_directory(&self.db, key).await
    }

    pub(super) async fn load_directory<C: ConnectionTrait>(
        &self,
        conn: &C,
        key: Id,
    ) -> Result<Directory> {
        let row = conn
            .query_one_raw(self.sql(
                "SELECT manifest FROM @.mst2_projection_directory WHERE id=$1",
                [key.to_vec().into()],
            ))
            .await
            .map_err(db_error)?
            .ok_or_else(missing)?;
        let bytes: Vec<u8> = row.try_get("", "manifest").map_err(db_error)?;
        if <Id>::from(Sha256::digest(&bytes)) != key {
            return Err(integrity("directory manifest mismatch"));
        }
        serde_json::from_slice(&bytes).map_err(integrity)
    }

    pub(crate) async fn reuse(&self, key: &Id) -> Result<Option<Summary>> {
        let row = self
            .db
            .query_one_raw(self.sql(
                "SELECT directory_id FROM @.mst2_projection_reuse WHERE source_key=$1",
                [key.to_vec().into()],
            ))
            .await
            .map_err(db_error)?;
        let Some(row) = row else { return Ok(None) };
        let directory_id = id(&row, "directory_id")?;
        let dir = self.directory(directory_id).await?;
        if dir.source_key != Some(*key) {
            return Err(integrity("reuse proof identifies another source tree"));
        }
        self.page(dir.page).await?;
        Ok(Some(dir.summary(directory_id)))
    }

    /// Skip existing physical pages before packing a segment. The transaction
    /// serializes segment creation to avoid writing a second copy on a race.
    pub(crate) async fn install(&self, delta: &Delta) -> Result<usize> {
        if delta.directories.is_empty() {
            return Ok(0);
        }
        let txn = self.db.begin().await.map_err(db_error)?;
        txn.execute_raw(self.sql(
            "LOCK TABLE @.mst2_projection_segment IN SHARE ROW EXCLUSIVE MODE",
            [],
        ))
        .await
        .map_err(db_error)?;
        let mut segment = Vec::new();
        let mut size = 0;
        let mut written = 0;
        for page in delta.pages.delta_pages() {
            let statement = self.sql(
                "SELECT 1 FROM @.mst2_storage_locator WHERE storage_domain='mtp2' AND identity=$1",
                [page.id.to_vec().into()],
            );
            let row = txn.query_one_raw(statement).await.map_err(db_error)?;
            if row.is_some() {
                if self.load_page(&txn, page.id).await? != page.bytes {
                    return Err(integrity("conflicting persisted MTP2 page"));
                }
                continue;
            }
            if size + page.bytes.len() > 1_048_576 {
                self.pack(&txn, &segment).await?;
                size = 0;
                segment.clear();
            }
            segment.push(page);
            written += 1;
            size += page.bytes.len();
        }
        self.pack(&txn, &segment).await?;
        for (key, manifest) in &delta.directories {
            let statement = self.sql(
                "INSERT INTO @.mst2_projection_directory(id, manifest) VALUES($1, $2)
                 ON CONFLICT DO NOTHING",
                [key.to_vec().into(), manifest.clone().into()],
            );
            txn.execute_raw(statement).await.map_err(db_error)?;
        }
        for (key, dir) in &delta.reuse {
            let statement = self.sql(
                "INSERT INTO @.mst2_projection_reuse(source_key, directory_id) VALUES($1, $2)
                 ON CONFLICT DO NOTHING",
                [key.to_vec().into(), dir.to_vec().into()],
            );
            txn.execute_raw(statement).await.map_err(db_error)?;
        }
        txn.commit().await.map_err(db_error)?;
        Ok(written)
    }

    async fn pack(&self, txn: &DatabaseTransaction, pages: &[&MetadataPagePayload]) -> Result<()> {
        if pages.is_empty() {
            return Ok(());
        }
        let payload: Vec<u8> = pages.iter().flat_map(|p| p.bytes.iter().copied()).collect();
        let key = hex::encode(Sha256::digest(&payload));
        txn.execute_raw(self.sql(
            "INSERT INTO @.mst2_projection_segment(key,payload) VALUES($1,$2)",
            [key.clone().into(), payload.into()],
        ))
        .await
        .map_err(db_error)?;
        let mut offset = 0i64;
        for page in pages {
            let (kind, start) = if pages.len() == 1 {
                ("METADATA_PAGE", None)
            } else {
                ("SEGMENT", Some(offset))
            };
            let statement = self.sql(
                "INSERT INTO @.mst2_storage_locator(storage_domain, identity, kind, backend_id, key, byte_offset, length, generation, state)
                 VALUES ('mtp2', $1, $2, 'postgres', $3, $4, $5, 1, 'VERIFIED')",
                [
page.id.to_vec().into(),
kind.into(),
key.clone().into(),
start.into(),
(page.size as i64).into(),
],
            );
            txn.execute_raw(statement).await.map_err(db_error)?;
            offset += page.size as i64;
        }
        Ok(())
    }

    pub(super) async fn load_page<C: ConnectionTrait>(&self, conn: &C, key: Id) -> Result<Vec<u8>> {
        let statement = self.sql(
            "SELECT l.*, pg_catalog.substr(s.payload, COALESCE(l.byte_offset, 0)::integer+1, l.length::integer) AS bytes
             FROM @.mst2_storage_locator l JOIN @.mst2_projection_segment s ON s.key=l.key
             WHERE l.storage_domain='mtp2' AND l.identity=$1",
            [key.to_vec().into()],
        );
        let row = conn
            .query_one_raw(statement)
            .await
            .map_err(db_error)?
            .ok_or_else(missing)?;
        let locator = StorageLocator::from_row(&row)?;
        let range = locator.physical_range(0..locator.length)?;
        let bytes: Vec<u8> = row.try_get("", "bytes").map_err(db_error)?;
        // Compaction (spec 10 §4) bumps the generation; any positive one is
        // valid, and `from_row` already rejects zero.
        if locator.backend_id != "postgres"
            || locator.kind == LocatorKind::RawObject
            || bytes.len() as u64 != range.end - range.start
            || page_id(&bytes) != key
        {
            return Err(integrity("persisted MTP2 locator or bytes disagree"));
        }
        Ok(bytes)
    }

    pub(crate) async fn page(&self, key: Id) -> Result<Vec<u8>> {
        self.load_page(&self.db, key).await
    }

    pub(crate) async fn bind(&self, sid: &str, root: Summary) -> Result<()> {
        let statement = self.sql(
            "INSERT INTO @.mst2_fixed_projection(snapshot_id, directory_id) VALUES ($1, $2)
             ON CONFLICT DO NOTHING",
            [sid.into(), root.id.to_vec().into()],
        );
        self.db.execute_raw(statement).await.map_err(db_error)?;
        if self.root(sid).await? != root {
            return Err(integrity("snapshot already bound to another projection"));
        }
        Ok(())
    }

    pub(super) async fn root(&self, sid: &str) -> Result<Summary> {
        let row = self
            .db
            .query_one_raw(self.sql(
                "SELECT directory_id FROM @.mst2_fixed_projection WHERE snapshot_id=$1",
                [sid.into()],
            ))
            .await
            .map_err(db_error)?
            .ok_or_else(missing)?;
        let key = id(&row, "directory_id")?;
        Ok(self.directory(key).await?.summary(key))
    }

    pub(crate) async fn reader(storage: &Storage, ctx: &SnapshotContext) -> Result<Reader> {
        let db = Self::open(storage).await?;
        let root = db.root(&ctx.built.snapshot_id).await?;
        if root.page != ctx.built.descriptor.metadata_root {
            return Err(integrity("descriptor root mismatch"));
        }
        let mut reader = Reader::new(db, root);
        reader.native_proofs = !ctx.lease_id.starts_with("ns-");
        Ok(reader)
    }
}

/// A scoped walker can ask for immutable bytes only. Neither this interface
/// nor the walk has access to Git refs, source paths or registry lookups.
#[async_trait::async_trait]
pub(crate) trait ProjectionRead: Send + Sync {
    async fn page(&self, key: Id) -> Result<Vec<u8>>;
    async fn directory(&self, key: Id) -> Result<Directory>;
}

#[async_trait::async_trait]
impl ProjectionRead for ProjectionDb {
    async fn page(&self, key: Id) -> Result<Vec<u8>> {
        self.page(key).await
    }
    async fn directory(&self, key: Id) -> Result<Directory> {
        self.directory(key).await
    }
}

pub(crate) struct Reader<S = ProjectionDb> {
    db: S,
    root: Summary,
    pub info: BTreeMap<String, Info>,
    proofs: Pages,
    seen: BTreeSet<Id>,
    proof_bytes: usize,
    // Unbound native clients expect the original scoped_proof_pages chain.
    // Composite proofs also carry radix pages that establish each crossing.
    native_proofs: bool,
    collect: bool,
}

impl<S: ProjectionRead> Reader<S> {
    pub(super) fn new(db: S, root: Summary) -> Self {
        Self {
            db,
            root,
            info: BTreeMap::new(),
            proofs: Vec::new(),
            seen: BTreeSet::new(),
            proof_bytes: 0,
            native_proofs: false,
            collect: false,
        }
    }

    async fn proof(&mut self, key: Id) -> Result<Page> {
        let bytes = self.db.page(key).await?;
        let (page, _) = Page::decode(&bytes).map_err(integrity)?;
        if self.collect && self.seen.insert(key) {
            self.proof_bytes += bytes.len();
            if self.proof_bytes > 1_048_576 {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::ProofBudgetExceeded,
                    "use metadata/pages for large proofs",
                ));
            }
            self.proofs.push((key, bytes));
        }
        Ok(page)
    }

    async fn entry(&mut self, mut page: Page, name: &[u8]) -> Result<Option<Entry>> {
        loop {
            match page {
                Page::Leaf { entries } => return Ok(entries.into_iter().find(|e| e.name == name)),
                Page::Branch {
                    prefix,
                    terminal,
                    children,
                } => {
                    if name == prefix {
                        return Ok(terminal);
                    }
                    let Some(label) = name.strip_prefix(prefix.as_slice()).and_then(|v| v.first())
                    else {
                        return Ok(None);
                    };
                    let Some(child) = children.into_iter().find(|c| c.label == *label) else {
                        return Ok(None);
                    };
                    page = self.proof(child.child_page_id).await?;
                }
            }
        }
    }

    async fn walk(
        &mut self,
        path: &str,
    ) -> Result<(RootedLookupStatus, Summary, Vec<(String, Id)>)> {
        validate_scope_relative_path(path)?;
        let mut dir = self.root;
        let mut prefix = "/".to_owned();
        let mut parts = path[1..].split_terminator('/').peekable();
        let mut ancestors = Vec::new();
        loop {
            self.info.insert(prefix.clone(), dir.info);
            ancestors.push((prefix.clone(), dir.page));
            let page = self.proof(dir.page).await?;
            let Some(name) = parts.next() else {
                return Ok((RootedLookupStatus::Directory(dir.page), dir, ancestors));
            };
            let Some(entry) = self.entry(page, name.as_bytes()).await? else {
                return Ok((RootedLookupStatus::Absent, dir, ancestors));
            };
            let manifest = self.db.directory(dir.id).await?;
            if manifest.summary(dir.id) != dir {
                return Err(integrity("directory link mismatch"));
            }
            match manifest.links.get(name).ok_or_else(missing)? {
                Link::Directory(child) if entry.is_dir() && child.page == entry.child_root => {
                    dir = *child;
                    prefix = abs_view_path(&prefix, &format!("/{name}"));
                }
                Link::File(oid) if !entry.is_dir() => {
                    let status = if parts.peek().is_some() {
                        RootedLookupStatus::NotDirectory {
                            symlink: entry.kind == EntryKind::Symlink,
                        }
                    } else {
                        RootedLookupStatus::File {
                            entry,
                            git_oid: oid.clone(),
                        }
                    };
                    return Ok((status, dir, ancestors));
                }
                _ => return Err(integrity("fixed link disagrees with MTP2 entry")),
            }
        }
    }

    pub(super) async fn scope(&mut self, path: &str) -> Result<Summary> {
        Ok(self.require_directory(path).await?.0)
    }

    async fn require_directory(&mut self, path: &str) -> Result<(Summary, Vec<(String, Id)>)> {
        let (status, dir, ancestors) = self.walk(path).await?;
        match status {
            RootedLookupStatus::Directory(_) => Ok((dir, ancestors)),
            RootedLookupStatus::Absent => Err(absent()),
            _ => Err(SnapshotError::new(
                SnapshotErrorCode::NotDirectory,
                "fixed path is not a directory",
            )),
        }
    }

    pub(crate) async fn lookup(&mut self, paths: &[String]) -> Result<RootedLookupBatch> {
        let mut results = Vec::with_capacity(paths.len());
        self.collect = !self.native_proofs;
        let mut directories = BTreeMap::new();
        for path in paths {
            let (status, _, chain) = self.walk(path).await?;
            if self.native_proofs && matches!(status, RootedLookupStatus::Directory(_)) {
                directories.insert(path, chain);
            }
            results.push(status);
        }
        // Match the original reverse directory order, deepest proof first.
        self.collect = true;
        for chain in directories.into_values().rev() {
            for (_, id) in chain.into_iter().rev() {
                if !self.seen.contains(&id) {
                    self.proof(id).await?;
                }
            }
        }
        Ok(RootedLookupBatch {
            results,
            proof_pages: std::mem::take(&mut self.proofs),
        })
    }

    pub(crate) async fn window(
        &mut self,
        path: &str,
        after: Option<&str>,
        limit: usize,
    ) -> Result<RootedDirectoryWindow> {
        self.collect = !self.native_proofs;
        let (dir, ancestors) = self.require_directory(path).await?;
        if self.native_proofs {
            for (_, id) in &ancestors {
                self.proofs.push((*id, self.db.page(*id).await?));
            }
        }
        let manifest = self.db.directory(dir.id).await?;
        let mut pending = vec![dir.page];
        let mut entries = Vec::new();
        let mut entry_count = 0;
        while let Some(key) = pending.pop() {
            let page = self.proof(key).await?;
            if key == dir.page {
                entry_count = page.total_entries();
            }
            let direct = match page {
                Page::Leaf { entries } => entries,
                Page::Branch {
                    prefix,
                    terminal,
                    children,
                } => {
                    for child in children.iter().rev() {
                        let mut lower = prefix.clone();
                        lower.push(child.label);
                        if after.is_none_or(|v| {
                            lower.as_slice() > v.as_bytes() || v.as_bytes().starts_with(&lower)
                        }) {
                            pending.push(child.child_page_id);
                        }
                    }
                    terminal.into_iter().collect()
                }
            };
            entries.extend(
                direct
                    .into_iter()
                    .filter(|e| after.is_none_or(|v| e.name.as_slice() > v.as_bytes())),
            );
            if entries.len() > limit {
                break;
            }
        }
        let has_more = entries.len() > limit;
        entries.truncate(limit);
        for entry in entries.iter().filter(|e| e.is_dir()) {
            let name = std::str::from_utf8(&entry.name).map_err(integrity)?;
            let Some(Link::Directory(child)) = manifest.links.get(name) else {
                return Err(missing());
            };
            if child.page != entry.child_root {
                return Err(integrity("directory child mismatch"));
            }
            self.info
                .insert(abs_view_path(path, &format!("/{name}")), child.info);
        }
        Ok(RootedDirectoryWindow {
            directory_root: dir.page,
            entry_count,
            entries,
            has_more,
            ancestors,
            proof_pages: std::mem::take(&mut self.proofs),
        })
    }

    pub(crate) async fn routes(&mut self, items: &[MetadataRouteRequest<'_>]) -> Result<Pages> {
        let mut seen = BTreeSet::new();
        let mut output = Vec::new();
        for item in items {
            let mut key = self.scope(item.directory_path).await?.page;
            let mut labels = item.route.iter();
            loop {
                let bytes = self.db.page(key).await?;
                let (page, _) = Page::decode(&bytes).map_err(integrity)?;
                if seen.insert(key) {
                    output.push((key, bytes));
                }
                let Some(label) = labels.next() else { break };
                let Page::Branch { children, .. } = page else {
                    return Err(absent());
                };
                key = children
                    .into_iter()
                    .find(|c| c.label == *label)
                    .ok_or_else(absent)?
                    .child_page_id;
            }
            if item
                .expected_digest
                .is_some_and(|d| d != format!("sha256:{}", hex::encode(key)))
            {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::DigestMismatch,
                    "metadata route digest mismatch",
                ));
            }
        }
        Ok(output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ceres::snapshot::namespace::NodeClass;

    #[derive(Clone)]
    struct Memory {
        pages: std::sync::Arc<BTreeMap<Id, Vec<u8>>>,
        manifest: Vec<u8>,
    }
    #[async_trait::async_trait]
    impl ProjectionRead for Memory {
        async fn page(&self, key: Id) -> Result<Vec<u8>> {
            self.pages.get(&key).cloned().ok_or_else(missing)
        }
        async fn directory(&self, key: Id) -> Result<Directory> {
            assert_eq!(key, <Id>::from(Sha256::digest(&self.manifest)));
            serde_json::from_slice(&self.manifest).map_err(integrity)
        }
    }

    #[tokio::test]
    async fn ing_09_persisted_walk_matches_all_codec_pages_and_byte_order_offline() {
        let mut entries: Vec<_> = (0..1543)
            .map(|n| {
                let name = format!("é-{n:04}");
                Entry::file(EntryKind::Regular, name.as_bytes(), n, [7; 32])
            })
            .collect();
        for name in ["é-", "é-0", "B", "a", "é-01"] {
            entries.push(Entry::file(
                EntryKind::Executable,
                name.as_bytes(),
                1,
                [3; 32],
            ));
        }
        entries.sort_by(|a, b| a.name.cmp(&b.name));
        let bytes = Page::build(&entries).unwrap();
        let mut delta = Delta::default();
        delta.pages.add_directory(&bytes, &entries).unwrap();
        let pages: BTreeMap<_, _> = delta
            .pages
            .delta_pages()
            .map(|p| (p.id, p.bytes.clone()))
            .collect();
        let manifest = Directory {
            source_key: None,
            page: page_id(&bytes),
            info: Info {
                class: NodeClass::NativeTree,
                release: false,
            },
            bounds: Default::default(),
            links: BTreeMap::new(),
        };
        let encoded = serde_json::to_vec(&manifest).unwrap();
        let root = manifest.summary(Sha256::digest(&encoded).into());
        let store = Memory {
            pages: std::sync::Arc::new(pages),
            manifest: encoded,
        };
        let mut seen = BTreeSet::new();
        let mut pending = vec![Vec::new()];
        while let Some(route) = pending.pop() {
            let expected = Page::pages_along_route(&entries, &route).unwrap();
            let actual = Reader::new(store.clone(), root)
                .routes(&[MetadataRouteRequest {
                    directory_path: "/",
                    route: &route,
                    expected_digest: None,
                }])
                .await
                .unwrap();
            assert_eq!(actual.len(), expected.len());
            for ((id, raw), reference) in actual.iter().zip(&expected) {
                assert_eq!(*id, page_id(reference), "wrong page id at {route:?}");
                assert_eq!(raw, reference, "wrong MTP2 bytes at {route:?}");
                seen.insert(*id);
            }
            if let Page::Branch { children, .. } = Page::decode(expected.last().unwrap()).unwrap().0
            {
                for child in children {
                    let mut next = route.clone();
                    next.push(child.label);
                    pending.push(next);
                }
            }
        }
        assert_eq!(seen.len(), store.pages.len());
        for limit in [1, 17, 128, 256] {
            let mut cursor = None;
            let mut output = Vec::new();
            loop {
                let window = Reader::new(store.clone(), root)
                    .window("/", cursor.as_deref(), limit)
                    .await
                    .unwrap();
                assert_eq!(window.entry_count, entries.len() as u64);
                assert_eq!(
                    window.entries.len(),
                    limit.min(entries.len() - output.len())
                );
                output.extend(window.entries);
                if !window.has_more {
                    break;
                }
                cursor = Some(String::from_utf8(output.last().unwrap().name.clone()).unwrap());
            }
            assert_eq!(
                output, entries,
                "cursor sliced a branch incorrectly, limit {limit}"
            );
        }
    }
}
