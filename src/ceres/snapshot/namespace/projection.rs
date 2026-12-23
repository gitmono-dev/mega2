//! Project exactly one fixed subtree. Source membership is established before
//! consulting reusable tree IDs. Paths and binding policies never live in MTP2.
use std::collections::{BTreeMap, BTreeSet};

use git_internal::{
    hash::{HashKind, ObjectHash},
    internal::object::{tree::Tree, types::ObjectType},
};
use mst2_codec::{
    metapage::{Entry, Page, page_id},
    namespace::{NamespaceBinding, SourceSnapshot},
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::{
    BindingPolicy, FixedBinding, FixedNamespaceIndex, FixedSourceReader, NamespaceError, NodeClass,
    SourceEntry, SourceKind, SourceNode, SourceOutcome, append_absolute, components,
};
use crate::{
    ceres::snapshot::{
        error::{SnapshotError, SnapshotErrorCode},
        resolver::FsKind,
        retention_dag::{MetadataDagBuilder, MetadataDagLimits},
        rooted_metadata_projection::{PathBounds, projection_facts},
        view::{abs_view_path, validate_scope_relative_path},
    },
    jupiter::{
        storage::{Storage, fixed_projection::ProjectionDb},
        utils::converter::{tree_from_git_model_with_kind, tree_from_mega_model_with_kind},
    },
};

pub(crate) type Id = [u8; 32];

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
pub(crate) struct Info {
    pub class: NodeClass,
    pub release: bool,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
pub(crate) struct Summary {
    pub id: Id,
    pub page: Id,
    pub info: Info,
    bounds: PathBounds,
}

#[derive(Serialize, Deserialize)]
pub(crate) enum Link {
    File(String),
    Directory(Summary),
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Directory {
    pub source_key: Option<Id>,
    pub page: Id,
    pub info: Info,
    pub(crate) bounds: PathBounds,
    pub links: BTreeMap<String, Link>,
}

impl Directory {
    pub fn summary(&self, id: Id) -> Summary {
        Summary {
            id,
            page: self.page,
            info: self.info,
            bounds: self.bounds,
        }
    }
}

pub(crate) struct Delta {
    pub pages: MetadataDagBuilder,
    pub directories: BTreeMap<Id, Vec<u8>>,
    pub reuse: BTreeMap<Id, Id>,
    pub reused: usize,
}

impl Default for Delta {
    fn default() -> Self {
        Self {
            pages: MetadataDagBuilder::new(MetadataDagLimits::default()),
            directories: BTreeMap::new(),
            reuse: BTreeMap::new(),
            reused: 0,
        }
    }
}

pub(crate) fn integrity(e: impl std::fmt::Display) -> SnapshotError {
    SnapshotError::new(SnapshotErrorCode::IntegrityError, e.to_string())
}

#[derive(Clone)]
struct Source {
    repo: Option<i64>,
    root: String,
    scope: String,
}

impl Source {
    fn absolute(&self, relative: &str) -> Result<String, SnapshotError> {
        let path = abs_view_path(&self.scope, &format!("/{relative}"));
        validate_scope_relative_path(&path)?;
        Ok(path)
    }
}

type Facts = BTreeMap<String, (u64, Id)>;
type SourceEntries = BTreeMap<String, Option<SourceNode>>;

/// Every input is addressed by a fixed identity. The walker has no way to
/// follow a ref or to query a mutable repository path during construction.
#[async_trait::async_trait]
trait ProjectionInput: Sync {
    async fn tree(&self, repo: Option<i64>, oid: &str) -> Result<Tree, SnapshotError>;
    async fn commit_root(&self, repo: Option<i64>, oid: &str) -> Result<String, SnapshotError>;
    async fn facts(&self, oids: BTreeSet<String>) -> Result<Facts, SnapshotError>;
    async fn reuse(&self, key: &Id) -> Result<Option<Summary>, SnapshotError>;
}

struct FixedInput<'a> {
    storage: &'a Storage,
    db: &'a ProjectionDb,
    kind: HashKind,
}

#[async_trait::async_trait]
impl ProjectionInput for FixedInput<'_> {
    async fn tree(&self, repo: Option<i64>, oid: &str) -> Result<Tree, SnapshotError> {
        let missing = || {
            SnapshotError::new(
                SnapshotErrorCode::ObjectUnavailable,
                "fixed source tree missing",
            )
        };
        if let Some(repo) = repo {
            let model = self
                .storage
                .git_db_storage()
                .get_tree_by_hash(repo, oid)
                .await
                .map_err(integrity)?
                .ok_or_else(missing)?;
            // Tree::from_bytes accepts its ID from the caller. Check the raw
            // bytes before using this imported tree as membership evidence.
            let computed = ObjectHash::from_type_and_data_for_kind(
                self.kind,
                ObjectType::Tree,
                &model.sub_trees,
            )
            .map_err(integrity)?;
            if computed.to_string() != oid {
                return Err(integrity("import tree content disagrees with its ID"));
            }
            tree_from_git_model_with_kind(model, self.kind)
        } else {
            let model = self
                .storage
                .mono_storage()
                .get_tree_by_hash(oid)
                .await
                .map_err(integrity)?
                .ok_or_else(missing)?;
            tree_from_mega_model_with_kind(model, self.kind)
        }
        .map_err(integrity)
    }
    async fn commit_root(&self, repo: Option<i64>, oid: &str) -> Result<String, SnapshotError> {
        let missing = || integrity("fixed source commit missing");
        let root = if let Some(repo) = repo {
            self.storage
                .git_db_storage()
                .get_commit_by_hash(repo, oid)
                .await
                .map_err(integrity)?
                .ok_or_else(missing)?
                .tree
        } else {
            self.storage
                .mono_storage()
                .get_commit_by_hash(oid)
                .await
                .map_err(integrity)?
                .ok_or_else(missing)?
                .tree
        };
        Ok(root)
    }
    async fn facts(&self, oids: BTreeSet<String>) -> Result<Facts, SnapshotError> {
        projection_facts(self.storage, oids).await
    }
    async fn reuse(&self, key: &Id) -> Result<Option<Summary>, SnapshotError> {
        self.db.reuse(key).await
    }
}

fn unsupported_entry() -> SnapshotError {
    SnapshotError::new(
        SnapshotErrorCode::UnsupportedEntry,
        "gitlink entries are not supported in this profile",
    )
}

/// Materialize only the tree records needed by the synchronous prefix index.
/// A missing cache record is an error. Only a missing name in a loaded parent
/// constitutes proof of absence.
struct Trees<'a> {
    input: &'a dyn ProjectionInput,
    kind: HashKind,
    entries: BTreeMap<(Option<i64>, String), SourceEntries>,
    count: usize,
}

impl Trees<'_> {
    async fn load(&mut self, repo: Option<i64>, oid: &str) -> Result<(), SnapshotError> {
        let key = (repo, oid.to_owned());
        if self.entries.contains_key(&key) {
            return Ok(());
        }
        let tree = self.input.tree(repo, oid).await?;
        if tree.id.to_string() != oid {
            return Err(integrity("fixed tree ID mismatch"));
        }
        self.count += tree.tree_items.len();
        if self.count > MetadataDagLimits::default().entries
            || self.entries.len() >= MetadataDagLimits::default().nodes
        {
            return Err(SnapshotError::new(
                SnapshotErrorCode::LimitExceeded,
                "source tree projection exceeds budget",
            ));
        }
        let mut direct = BTreeMap::new();
        // A gitlink outside the attested scope cannot invalidate that scope.
        // Remember unsupported names and reject traversal or listing of them.
        for item in tree.tree_items {
            let node = FsKind::from_git_mode(item.mode).map(|fs_kind| SourceNode {
                fs_kind,
                oid: item.id.to_string(),
            });
            if item.name.is_empty()
                || item.name.contains('/')
                || direct.insert(item.name, node).is_some()
            {
                return Err(integrity("invalid or duplicate tree entry"));
            }
        }
        self.entries.insert(key, direct);
        Ok(())
    }

    async fn parents(&mut self, source: &Source, path: &str) -> Result<(), SnapshotError> {
        source.absolute(path)?;
        let mut oid = source.root.clone();
        for component in path.split_terminator('/') {
            self.load(source.repo, &oid).await?;
            let Some(child) = self.children(source, &oid)?.get(component) else {
                break;
            };
            let child = child.as_ref().ok_or_else(unsupported_entry)?;
            if child.fs_kind != FsKind::Directory {
                break;
            }
            oid = child.oid.clone();
        }
        Ok(())
    }

    fn children(&self, source: &Source, oid: &str) -> Result<&SourceEntries, SnapshotError> {
        self.entries
            .get(&(source.repo, oid.to_owned()))
            .ok_or_else(|| integrity("unloaded fixed parent"))
    }

    async fn attest(
        &mut self,
        repo: Option<i64>,
        snapshot: &SourceSnapshot,
    ) -> Result<Source, NamespaceError> {
        let root = self.input.commit_root(repo, snapshot.commit_oid()).await?;
        let commit = Source {
            repo,
            root,
            scope: "/".into(),
        };
        let scope = snapshot.scope_path();
        self.parents(&commit, &scope[1..]).await?;
        match self.resolve(&commit, &scope[1..])? {
            SourceOutcome::Found(node)
                if node.fs_kind == FsKind::Directory && node.oid == snapshot.root_tree_oid() =>
            {
                Ok(Source {
                    repo,
                    root: node.oid,
                    scope: scope.into(),
                })
            }
            _ => Err(integrity("scope does not attest the declared source tree").into()),
        }
    }
}

impl FixedSourceReader<Source> for Trees<'_> {
    fn resolve(&mut self, source: &Source, path: &str) -> Result<SourceOutcome, SnapshotError> {
        source.absolute(path)?;
        let mut node = SourceNode {
            fs_kind: FsKind::Directory,
            oid: source.root.clone(),
        };
        for name in path.split_terminator('/') {
            if node.fs_kind != FsKind::Directory {
                return Ok(SourceOutcome::AbsentProven);
            }
            let Some(child) = self.children(source, &node.oid)?.get(name) else {
                return Ok(SourceOutcome::AbsentProven);
            };
            node = child.clone().ok_or_else(unsupported_entry)?;
        }
        Ok(SourceOutcome::Found(node))
    }

    fn list(&mut self, source: &Source, path: &str) -> Result<Vec<SourceEntry>, SnapshotError> {
        let SourceOutcome::Found(node) = self.resolve(source, path)? else {
            return Err(integrity("missing directory"));
        };
        self.children(source, &node.oid)?
            .iter()
            .map(|(name, node)| {
                Ok(SourceEntry {
                    name: name.clone(),
                    node: node.clone().ok_or_else(unsupported_entry)?,
                })
            })
            .collect()
    }
}

struct Builder<'a> {
    trees: Trees<'a>,
    index: FixedNamespaceIndex<Source>,
    delta: Delta,
    memo: BTreeMap<Id, Summary>,
}

impl Builder<'_> {
    async fn directory(&mut self, path: &str) -> Result<Summary, NamespaceError> {
        let route = self.index.route(path)?;
        let source_path = route.source.absolute(&route.source_path)?;
        let node = self.trees.resolve(route.source, &route.source_path)?;
        let release = route.policy == BindingPolicy::ImmutableRelease;
        let has_mounts = self
            .index
            .prefix(path)
            .is_some_and(|n| !n.children.is_empty());
        let mut cache = None;
        if let SourceOutcome::Found(node) = node {
            if node.fs_kind != FsKind::Directory {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::NotDirectory,
                    "projection scope is not a directory",
                )
                .into());
            }
            if !has_mounts {
                let key = serde_json::to_vec(&(
                    "mst2.tree.v1",
                    crate::jupiter::storage::mono_storage::MST2_VERIFICATION_VERSION,
                    route.source.repo,
                    self.tag(&node.oid)?,
                    route.mount_path == Some(path),
                    release,
                ))
                .map_err(integrity)?;
                let key: Id = Sha256::digest(key).into();
                let found = match self.memo.get(&key) {
                    Some(summary) => Some(*summary),
                    None => self.trees.input.reuse(&key).await?,
                };
                if let Some(summary) = found {
                    summary.bounds.validate_at(path)?;
                    summary.bounds.validate_at(&source_path)?;
                    self.delta.reused += 1;
                    return Ok(summary);
                }
                cache = Some(key);
            }
            self.trees.load(route.source.repo, &node.oid).await?;
        }
        let listed = self.index.list(path, &mut self.trees)?.ok_or_else(|| {
            SnapshotError::new(
                SnapshotErrorCode::PathNotFound,
                "projection scope is absent",
            )
        })?;
        let info = Info {
            class: listed.node_class,
            release,
        };
        let entries: Vec<_> = listed
            .entries
            .into_iter()
            .map(|e| (e.name, e.fs_kind, e.oid))
            .collect();
        let requested = entries
            .iter()
            .filter(|(_, kind, _)| *kind != FsKind::Directory)
            .filter_map(|(_, _, oid)| oid.clone())
            .collect();
        let facts = self.trees.input.facts(requested).await?;
        let mut encoded = Vec::with_capacity(entries.len());
        let mut bounds = PathBounds::default();
        let mut links = BTreeMap::new();
        for (name, kind, oid) in entries {
            let child_path = append_absolute(path, &name);
            validate_scope_relative_path(&child_path)?;
            if kind == FsKind::Directory {
                let child = Box::pin(self.directory(&child_path)).await?;
                bounds.include(&name, child.bounds)?;
                encoded.push(Entry::dir(name.as_bytes(), child.page));
                links.insert(name, Link::Directory(child));
            } else {
                let selected = self.index.route(&child_path)?;
                selected.source.absolute(&selected.source_path)?;
                let oid = oid.ok_or_else(|| integrity("missing fixed file OID"))?;
                let (size, digest) = facts
                    .get(&oid)
                    .ok_or_else(|| integrity("missing verified fact"))?;
                bounds.include(&name, PathBounds::default())?;
                encoded.push(Entry::file(
                    kind.entry_kind(),
                    name.as_bytes(),
                    *size,
                    *digest,
                ));
                links.insert(name, Link::File(self.tag(&oid)?));
            }
        }
        bounds.validate_at(path)?;
        if !has_mounts {
            bounds.validate_at(&source_path)?;
        }
        let bytes = Page::build(&encoded).map_err(integrity)?;
        self.delta.pages.add_directory(&bytes, &encoded)?;
        let directory = Directory {
            source_key: cache,
            page: page_id(&bytes),
            info,
            bounds,
            links,
        };
        let manifest = serde_json::to_vec(&directory).map_err(integrity)?;
        let id = Sha256::digest(&manifest).into();
        self.delta.directories.insert(id, manifest);
        let summary = directory.summary(id);
        if let Some(key) = cache {
            self.delta.reuse.insert(key, id);
            self.memo.insert(key, summary);
        }
        Ok(summary)
    }

    fn tag(&self, oid: &str) -> Result<String, SnapshotError> {
        ObjectHash::from_hex_for_kind(self.trees.kind, oid)
            .map(|oid| oid.to_tagged_string())
            .map_err(integrity)
    }
}

pub(crate) async fn build(
    db: &ProjectionDb,
    storage: &Storage,
    root: &str,
    scope: &str,
    bindings: &[(NamespaceBinding, Option<i64>)],
) -> Result<(Summary, Delta), NamespaceError> {
    let kind = storage
        .config()
        .monorepo
        .object_hash_kind()
        .map_err(integrity)?;
    project(
        &FixedInput { storage, db, kind },
        kind,
        root,
        scope,
        bindings,
    )
    .await
}

async fn project(
    input: &dyn ProjectionInput,
    kind: HashKind,
    root: &str,
    scope: &str,
    bindings: &[(NamespaceBinding, Option<i64>)],
) -> Result<(Summary, Delta), NamespaceError> {
    validate_scope_relative_path(scope)?;
    let mut trees = Trees {
        input,
        kind,
        entries: BTreeMap::new(),
        count: 0,
    };
    let native = Source {
        repo: None,
        root: root.into(),
        scope: "/".into(),
    };
    let mut fixed = Vec::new();
    let mut checkouts = BTreeSet::new();
    for (binding, repo) in bindings {
        let source = trees.attest(*repo, binding.source()).await?;
        trees.parents(&source, binding.source_subpath()).await?;
        let source_kind = if repo.is_some() {
            SourceKind::Import
        } else {
            checkouts.insert(binding.mount_path().to_owned());
            SourceKind::Native
        };
        fixed.push(FixedBinding {
            mount_path: binding.mount_path().into(),
            source,
            source_kind,
            source_subpath: binding.source_subpath().into(),
            policy: binding.policy(),
        });
    }
    let index = FixedNamespaceIndex::prefixes(native, fixed, checkouts)?;
    // Preload the crossing parents using the same exclusion rule as the
    // validator. An exact mount cannot hide a file in the covered source.
    for binding in &index.bindings {
        let parts = components(&binding.mount_path);
        for length in 0..=parts.len() {
            let path = format!("/{}", parts[..length].join("/"));
            let route = index.route_inner(&path, length == parts.len())?;
            trees.parents(route.source, &route.source_path).await?;
        }
    }
    index.validate_sources(&mut trees)?;
    let route = index.route(scope)?;
    trees.parents(route.source, &route.source_path).await?;
    let mut builder = Builder {
        trees,
        index,
        delta: Delta::default(),
        memo: BTreeMap::new(),
    };
    let root = builder.directory(scope).await?;
    let rebuilt_bytes = builder
        .delta
        .pages
        .delta_pages()
        .try_fold(0u64, |acc, page| {
            acc.checked_add(page.bytes.len() as u64)
                .ok_or_else(|| integrity("metadata delta byte total overflow"))
        })?;
    if rebuilt_bytes > 0 {
        crate::ceres::snapshot::metrics::record_rebuild(rebuilt_bytes);
    }
    Ok((root, builder.delta))
}

#[cfg(test)]
mod tests {
    use git_internal::internal::object::tree::{TreeItem, TreeItemMode};

    use super::*;
    use crate::ceres::view::tree_source::build_tree;

    const KIND: HashKind = HashKind::Sha1;
    const REPO: Option<i64> = Some(42);
    const SOURCE: &str = "22222222-2222-4222-8222-222222222222";

    #[derive(Default)]
    struct Memory {
        trees: BTreeMap<(Option<i64>, String), Tree>,
        commits: BTreeMap<String, String>,
        facts: Facts,
        reused: BTreeMap<Id, Summary>,
    }

    #[async_trait::async_trait]
    impl ProjectionInput for Memory {
        async fn tree(&self, repo: Option<i64>, oid: &str) -> Result<Tree, SnapshotError> {
            self.trees
                .get(&(repo, oid.into()))
                .cloned()
                .ok_or_else(|| integrity("unexpected tree read"))
        }
        async fn commit_root(&self, repo: Option<i64>, oid: &str) -> Result<String, SnapshotError> {
            assert_eq!(repo, REPO);
            self.commits
                .get(oid)
                .cloned()
                .ok_or_else(|| integrity("unknown commit"))
        }
        async fn facts(&self, oids: BTreeSet<String>) -> Result<Facts, SnapshotError> {
            Ok(oids
                .into_iter()
                .map(|oid| {
                    let fact = self.facts[&oid];
                    (oid, fact)
                })
                .collect())
        }
        async fn reuse(&self, key: &Id) -> Result<Option<Summary>, SnapshotError> {
            Ok(self.reused.get(key).copied())
        }
    }

    impl Memory {
        fn tree_at(&mut self, repo: Option<i64>, items: Vec<TreeItem>) -> ObjectHash {
            let tree = build_tree(KIND, items).unwrap();
            let oid = tree.id;
            self.trees.insert((repo, oid.to_string()), tree);
            oid
        }
        fn file(&mut self, name: &str, raw: &[u8]) -> TreeItem {
            let oid = ObjectHash::from_type_and_data_for_kind(KIND, ObjectType::Blob, raw).unwrap();
            self.facts.insert(
                oid.to_string(),
                (raw.len() as u64, Sha256::digest(raw).into()),
            );
            TreeItem::new(TreeItemMode::Blob, oid, name.into())
        }
        fn version(&mut self, version: &str, stable: ObjectHash) -> SourceSnapshot {
            let file = self.file("value", version.as_bytes());
            let changed = self.tree_at(REPO, vec![file]);
            let src = self.tree_at(REPO, vec![dir("stable", stable), dir("changed", changed)]);
            let scope = self.tree_at(REPO, vec![dir("src", src)]);
            let root = self.tree_at(REPO, vec![dir("inner", scope)]);
            let commit = ObjectHash::from_type_and_data_for_kind(
                KIND,
                ObjectType::Commit,
                version.as_bytes(),
            )
            .unwrap()
            .to_string();
            self.commits.insert(commit.clone(), root.to_string());
            SourceSnapshot::new(SOURCE.into(), "/inner".into(), commit, scope.to_string()).unwrap()
        }
        fn persist(&mut self, delta: &Delta) {
            for (key, id) in &delta.reuse {
                let dir: Directory = serde_json::from_slice(&delta.directories[id]).unwrap();
                self.reused.insert(*key, dir.summary(*id));
            }
        }
    }

    fn dir(name: &str, oid: ObjectHash) -> TreeItem {
        TreeItem::new(TreeItemMode::Tree, oid, name.into())
    }

    fn mount(path: &str, source: &SourceSnapshot, sub: &str) -> (NamespaceBinding, Option<i64>) {
        (
            NamespaceBinding::new(
                path.into(),
                source.clone(),
                sub.into(),
                BindingPolicy::Mutable,
            )
            .unwrap(),
            REPO,
        )
    }

    #[tokio::test]
    async fn ing_02_graft_reuses_an_unavailable_sibling_and_matches_cold_page_bytes() {
        let mut db = Memory::default();
        let root = db.tree_at(None, vec![]).to_string();
        let file = db.file("untouched", b"fixed");
        let stable = db.tree_at(REPO, vec![file]);
        let a = db.version("one", stable);
        let b = db.version("two", stable);
        let (_, first) = project(&db, KIND, &root, "/", &[mount("/lib", &a, "src")])
            .await
            .unwrap();
        let (expected, cold) = project(&db, KIND, &root, "/", &[mount("/lib", &b, "src")])
            .await
            .unwrap();
        db.persist(&first);
        // A traversal of the unchanged source subtree is now a hard failure.
        db.trees.remove(&(REPO, stable.to_string()));
        let (actual, warm) = project(&db, KIND, &root, "/", &[mount("/lib", &b, "src")])
            .await
            .unwrap();
        assert_eq!(actual, expected);
        assert_eq!(warm.reused, 1);
        let pages = |d: &Delta| {
            d.pages
                .delta_pages()
                .map(|p| (p.id, p.bytes.clone()))
                .collect::<BTreeMap<_, _>>()
        };
        let mut reused = pages(&first);
        let cold = pages(&cold);
        reused.retain(|k, _| cold.contains_key(k));
        assert_eq!(reused.len(), 1);
        assert_eq!(pages(&warm).len(), 3);
        reused.extend(pages(&warm));
        assert_eq!(reused, cold);
    }

    #[tokio::test]
    async fn ns_05_subpath_conflicts_and_nested_precedence_use_only_scoped_sources() {
        let mut db = Memory::default();
        let file = db.file("file", b"native");
        let root = db.tree_at(None, vec![file]).to_string();
        let stable = db.tree_at(REPO, vec![]);
        let a = db.version("outer", stable);
        let b = db.version("inner", stable);
        for sub in ["missing", "src/changed/value"] {
            assert!(matches!(
                project(&db, KIND, &root, "/", &[mount("/lib", &a, sub)]).await,
                Err(NamespaceError::SourceSubpathNotDirectory(_))
            ));
        }
        assert!(
            matches!(project(&db,KIND,&root,"/",&[mount("/file/lib",&a,"src")]).await,
            Err(NamespaceError::Conflict(p)) if p=="/file")
        );
        let mounts = [
            mount("/x/lib", &a, "src"),
            mount("/x/lib/changed", &b, "src/changed"),
        ];
        let (root_dir, delta) = project(&db, KIND, &root, "/", &mounts).await.unwrap();
        let child = |dir: Summary, name: &str| {
            let dir: Directory = serde_json::from_slice(&delta.directories[&dir.id]).unwrap();
            let Link::Directory(child) = dir.links[name] else {
                panic!("expected directory")
            };
            child
        };
        let x = child(root_dir, "x");
        assert_eq!(x.info.class, NodeClass::Aggregate);
        let lib = child(x, "lib");
        let changed = child(lib, "changed");
        assert_eq!(changed.info.class, NodeClass::ImportRoot);
        let expected = Page::build(&[Entry::file(
            mst2_codec::metapage::EntryKind::Regular,
            b"value",
            5,
            Sha256::digest(b"inner").into(),
        )])
        .unwrap();
        assert_eq!(changed.page, page_id(&expected));
    }
}
