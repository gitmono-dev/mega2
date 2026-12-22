use std::{
    collections::{HashMap, HashSet},
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use async_recursion::async_recursion;
use async_trait::async_trait;
use futures::{StreamExt, TryStreamExt};
use git_internal::{
    errors::GitError,
    hash::{HashKind, ObjectHash},
    internal::{
        metadata::{EntryMeta, MetaAttached},
        object::{
            blob::Blob,
            commit::Commit,
            tag::Tag,
            tree::{Tree, TreeItemMode},
        },
        pack::{encode::PackEncoder, entry::Entry},
    },
};
use sea_orm::{DatabaseTransaction, TransactionTrait};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;

use crate::{
    callisto::{
        git_commit, import_refs,
        import_repo_cleanups::{self, CleanupState},
        sea_orm_active_enums::{ActorTypeEnum, AuditActionEnum, RefTypeEnum, TargetTypeEnum},
    },
    ceres::{
        api_service::cache::GitObjectCache,
        pack::{FetchPackOptions, RepoHandler},
        protocol::{
            import_refs::{CommandType, RefCommand, Refs},
            repo::Repo,
        },
    },
    common::{
        errors::{ImportRepoError, MegaError, TracesError},
        utils::{ZERO_ID, is_protocol_zero_id},
    },
    jupiter::{
        service::push_queue_service::{
            AttachCommand, AttachExecContext, AttachOp, AttachPayload, EnqueueRequest,
            ExecuteOutcome, ExecuteRequest, QueueWaitResult, attach_operation_id,
            detach_operation_id, normalize_attach_commands,
        },
        storage::{
            Storage,
            audit_storage::{AuditStorage, IMPORT_REPO_REMOVE_KIND},
            base_storage::StorageConnector,
            git_db_storage::{
                CLEANUP_RESUME_BATCH, GitDbStorage, SWEEP_STATEMENT_BUDGET, SweepCounts,
            },
        },
    },
};
#[rustfmt::skip]
use crate::orbit_api::object_storage::MultiObjectByteStream;

const LEGACY_TRACES_REF: &str = "refs/libra/traces";
const LEGACY_VIEW_MAX_REFS: usize = 4096;
const LEGACY_VIEW_MAX_COMMITS: usize = 200_000;
const LEGACY_VIEW_MAX_OBJECTS: usize = 1_000_000;
const LEGACY_VIEW_TIMEOUT: Duration = Duration::from_secs(5);

struct CommitGraph {
    models: HashMap<String, git_commit::Model>,
    parents: HashMap<String, Vec<String>>,
}

struct CodeRefView {
    refs: Vec<import_refs::Model>,
    has_legacy_traces: bool,
    commits: Vec<git_commit::Model>,
    tag_ids: HashSet<String>,
    direct_objects: Vec<String>,
    contaminated_commits: HashSet<String>,
}

pub struct ImportRepo {
    pub storage: Storage,
    pub repo: Repo,
    pub command_list: Mutex<Vec<RefCommand>>,
    pub git_object_cache: Arc<GitObjectCache>,
    pub receive_pack_extra_timings_ms: Mutex<Vec<(String, u128)>>,
}

#[async_trait]
impl RepoHandler for ImportRepo {
    fn is_monorepo(&self) -> bool {
        false
    }

    fn object_hash_kind(&self) -> Result<HashKind, MegaError> {
        self.storage.config().monorepo.object_hash_kind()
    }

    fn save_entry_concurrency(&self) -> usize {
        self.storage.config().pack.save_entry_concurrency
    }

    fn receive_pack_extra_timings_ms(&self) -> Vec<(String, u128)> {
        std::mem::take(
            &mut self
                .receive_pack_extra_timings_ms
                .lock()
                .expect("receive_pack_extra_timings_ms lock poisoned"),
        )
    }

    fn sync_commands_after_unpack(&self, commands: &[RefCommand]) {
        *self
            .command_list
            .lock()
            .expect("command_list lock poisoned") = commands.to_vec();
    }

    async fn refs_with_head_hash(&self) -> Result<(String, Vec<Refs>), MegaError> {
        let view = tokio::time::timeout(LEGACY_VIEW_TIMEOUT, self.code_refs())
            .await
            .map_err(|_| TracesError::QueryTimeout)?
            .map_err(Self::legacy_view_error)?;
        let refs = view.refs.into_iter().map(Into::into).collect();
        self.code_head(refs, view.has_legacy_traces)
    }

    async fn receive_refs_with_head_hash(&self) -> Result<(String, Vec<Refs>), MegaError> {
        let raw_refs = self
            .storage
            .git_db_storage()
            .get_ref(self.repo.repo_id)
            .await
            .map_err(Self::legacy_view_error)?;
        let has_legacy_traces = raw_refs
            .iter()
            .any(|git_ref| git_ref.ref_name == LEGACY_TRACES_REF);
        let refs = raw_refs
            .into_iter()
            .filter(|git_ref| git_ref.ref_name != LEGACY_TRACES_REF)
            .map(Into::into)
            .collect();
        self.code_head(refs, has_legacy_traces)
    }

    async fn authorize_fetch(
        &self,
        want: &[String],
        have: &[String],
    ) -> Result<Vec<String>, MegaError> {
        tokio::time::timeout(LEGACY_VIEW_TIMEOUT, self.check_code_objects(want, have))
            .await
            .map_err(|_| TracesError::QueryTimeout)?
            .map_err(Self::legacy_view_error)
    }

    async fn finalize_receive_pack(&self) -> Result<(), MegaError> {
        let t0 = Instant::now();
        let t_fp = Instant::now();
        self.traverses_tree_and_update_filepath().await?;
        self.receive_pack_extra_timings_ms
            .lock()
            .expect("receive_pack_extra_timings_ms lock poisoned")
            .push((
                "import_filepath_update_ms".to_string(),
                t_fp.elapsed().as_millis(),
            ));

        let t_attach = Instant::now();
        self.attach_to_monorepo_parent().await?;
        self.receive_pack_extra_timings_ms
            .lock()
            .expect("receive_pack_extra_timings_ms lock poisoned")
            .extend([
                (
                    "import_attach_to_monorepo_parent_ms".to_string(),
                    t_attach.elapsed().as_millis(),
                ),
                (
                    "import_finalize_total_ms".to_string(),
                    t0.elapsed().as_millis(),
                ),
            ]);
        Ok(())
    }

    async fn save_entry(
        &self,
        entry_list: Vec<MetaAttached<Entry, EntryMeta>>,
    ) -> Result<(), MegaError> {
        self.storage
            .import_service
            .save_entry(self.repo.repo_id, &self.repo.repo_path, entry_list)
            .await
    }

    async fn update_pack_id(&self, temp_pack_id: &str, pack_id: &str) -> Result<(), MegaError> {
        let storage = self.storage.git_db_storage();
        storage.update_pack_id(temp_pack_id, pack_id).await
    }

    async fn check_entry(&self, _: &Entry) -> Result<(), GitError> {
        Ok(())
    }

    /// Depth-limited fetch is implemented below, so the capability may be
    /// advertised.
    fn supports_shallow_fetch(&self) -> bool {
        true
    }

    async fn shallow_pack(
        &self,
        want: Vec<String>,
        depth: u32,
        deepen_relative: bool,
    ) -> Result<(ReceiverStream<Vec<u8>>, Vec<String>), GitError> {
        self.build_code_pack(
            want,
            Vec::new(),
            FetchPackOptions {
                deepen_depth: Some(depth),
                deepen_relative,
                filter_spec: None,
                include_tag: false,
            },
        )
        .await
    }

    fn supports_filtered_fetch(&self) -> bool {
        true
    }

    async fn filtered_pack(
        &self,
        want: Vec<String>,
        have: Vec<String>,
        filter_spec: &str,
    ) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        let (stream, _) = self
            .build_code_pack(
                want,
                have,
                FetchPackOptions {
                    deepen_depth: None,
                    deepen_relative: false,
                    filter_spec: Some(filter_spec.to_owned()),
                    include_tag: false,
                },
            )
            .await?;
        Ok(stream)
    }

    fn supports_include_tag(&self) -> bool {
        true
    }

    async fn pack_with_options(
        &self,
        want: Vec<String>,
        have: Vec<String>,
        options: FetchPackOptions,
    ) -> Result<(ReceiverStream<Vec<u8>>, Vec<String>), GitError> {
        self.build_code_pack(want, have, options).await
    }

    async fn full_pack(&self, want: Vec<String>) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        let (stream, _) = self
            .build_code_pack(want, Vec::new(), FetchPackOptions::default())
            .await?;
        Ok(stream)
    }

    async fn incremental_pack(
        &self,
        want: Vec<String>,
        have: Vec<String>,
    ) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        let (stream, _) = self
            .build_code_pack(want, have, FetchPackOptions::default())
            .await?;
        Ok(stream)
    }

    async fn get_trees_by_hashes(&self, hashes: Vec<String>) -> Result<Vec<Tree>, MegaError> {
        Ok(self
            .storage
            .git_db_storage()
            .get_trees_by_hashes(self.repo.repo_id, hashes)
            .await
            .map_err(|e| GitError::CustomError(e.to_string()))?
            .into_iter()
            .map(|model| {
                crate::jupiter::utils::converter::tree_from_git_model_with_kind(
                    model,
                    self.object_hash_kind()?,
                )
            })
            .collect::<Result<Vec<_>, _>>()?)
    }

    async fn get_blobs_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<MultiObjectByteStream<'_>, MegaError> {
        Ok(self.storage.git_service.get_objects_stream(hashes))
    }

    async fn get_blob_metadata_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<HashMap<String, EntryMeta>, MegaError> {
        let models = self
            .storage
            .git_db_storage()
            .get_blobs_by_hashes(self.repo.repo_id, hashes)
            .await?;

        let map = models
            .into_iter()
            .map(|blob| {
                (
                    blob.blob_id.clone(),
                    EntryMeta {
                        pack_id: Some(blob.pack_id.clone()),
                        pack_offset: Some(blob.pack_offset as usize),
                        file_path: Some(blob.file_path.clone()),
                        is_delta: Some(blob.is_delta_in_pack),
                        // NOTE: We currently do not have CRC32 information available in the
                        // blob metadata returned from `git_db_storage()`. Downstream callers
                        // treat `None` as "CRC32 unknown" rather than "CRC32 invalid". Once
                        // pack index entries (or another source) expose CRC32 for these blobs,
                        // this should be populated with the actual checksum instead of `None`.
                        // TODO: Thread CRC32 from the underlying Git storage into `EntryMeta`.
                        crc32: None,
                    },
                )
            })
            .collect::<HashMap<String, EntryMeta>>();

        Ok(map)
    }

    async fn update_refs(&self, refs: &RefCommand) -> Result<(), GitError> {
        if refs.ref_type != RefTypeEnum::Tag {
            // Branch `import_refs` rows are written in the same DB transaction as monorepo attach.
            return Ok(());
        }
        // Tags are written right after unpack, one ref at a time, with the
        // receive-pack CAS (plan-20260923 ADR-FU-08 items 2 and 4), each in
        // its own transaction behind the liveness lock (ADR-FU-09 item 5).
        let txn = self
            .storage
            .git_db_storage()
            .get_connection()
            .begin()
            .await
            .map_err(|e| GitError::CustomError(e.to_string()))?;
        let applied = match self.write_tag_ref_in_txn(refs, &txn).await {
            Ok(applied) => applied,
            Err(e) => {
                let _ = txn.rollback().await;
                return Err(GitError::CustomError(e.to_string()));
            }
        };
        if applied {
            txn.commit()
                .await
                .map_err(|e| GitError::CustomError(e.to_string()))?;
        } else {
            let _ = txn.rollback().await;
        }
        if !applied {
            return Err(GitError::CustomError(
                ImportRepoError::StaleRef {
                    ref_name: refs.ref_name.clone(),
                    expected: refs.old_id.clone(),
                }
                .to_string(),
            ));
        }
        Ok(())
    }

    async fn check_commit_exist(&self, hash: &str) -> bool {
        self.storage
            .git_db_storage()
            .get_commit_by_hash(self.repo.repo_id, hash)
            .await
            .ok()
            .flatten()
            .is_some()
    }

    async fn check_object_exist(&self, hash: &str) -> bool {
        self.storage
            .git_db_storage()
            .object_exists(self.repo.repo_id, hash)
            .await
            .unwrap_or(false)
    }

    async fn check_default_branch(&self) -> bool {
        let storage = self.storage.git_db_storage();
        storage
            .default_branch_exist(self.repo.repo_id)
            .await
            .unwrap_or(false)
    }

    async fn traverses_tree_and_update_filepath(&self) -> Result<(), MegaError> {
        // A repository removed meanwhile is refused before any object is read
        // (plan-20260923 ADR-FU-09 item 5).
        if !import_repo_is_live(&self.storage, self.repo.repo_id, &self.repo.repo_path).await? {
            return Err(ImportRepoError::Removed {
                path: self.repo.repo_path.clone(),
            }
            .into());
        }
        let pairs = match self.filepath_pairs().await {
            Ok(pairs) => pairs,
            Err(error) => return Err(self.removed_or(error).await),
        };
        self.storage
            .git_db_storage()
            .update_import_blob_filepaths_fenced(self.repo.repo_id, &self.repo.repo_path, pairs)
            .await
    }
}

#[allow(
    clippy::double_must_use,
    reason = "async_recursion adds must_use to the generated boxed Future"
)]
#[async_recursion]
pub(crate) async fn collect_git_blob_filepaths(
    storage: GitDbStorage,
    repo_id: i64,
    tree: Tree,
    path: PathBuf,
    kind: HashKind,
) -> Result<Vec<(String, String)>, MegaError> {
    let mut pairs = Vec::new();
    for item in tree.tree_items {
        if item.is_tree() {
            let child = crate::jupiter::utils::converter::tree_from_git_model_with_kind(
                storage
                    .get_tree_by_hash(repo_id, &item.id.to_string())
                    .await?
                    .ok_or_else(|| MegaError::NotFound(format!("tree {}", item.id)))?,
                kind,
            )?;
            pairs.extend(
                collect_git_blob_filepaths(
                    storage.clone(),
                    repo_id,
                    child,
                    path.join(item.name),
                    kind,
                )
                .await?,
            );
        } else {
            pairs.push((
                item.id.to_string(),
                path.join(item.name).to_string_lossy().into_owned(),
            ));
        }
    }
    Ok(pairs)
}

impl ImportRepo {
    /// Stable fingerprint of a repository's refs, used to detect a ref change
    /// between authorization and pack construction.
    async fn ref_fingerprint(
        storage: &crate::jupiter::storage::git_db_storage::GitDbStorage,
        repo_id: i64,
    ) -> Result<String, MegaError> {
        let rows = storage.get_ref(repo_id).await?;
        Ok(Self::fingerprint_from_ref_rows(&rows))
    }

    fn fingerprint_from_ref_rows(rows: &[import_refs::Model]) -> String {
        let mut entries: Vec<String> = rows
            .iter()
            .map(|row| format!("{}={}", row.ref_name, row.ref_git_id))
            .collect();
        entries.sort();
        entries.join("\n")
    }

    fn peel_tag_chain(
        start_id: &str,
        tags_by_id: &HashMap<String, Tag>,
    ) -> Result<(Vec<String>, String), MegaError> {
        let mut chain = Vec::new();
        let mut visited = HashSet::new();
        let mut cursor = start_id.to_owned();
        while let Some(tag) = tags_by_id.get(&cursor) {
            if !visited.insert(cursor.clone()) {
                return Err(TracesError::ObjectIntegrity.into());
            }
            chain.push(cursor);
            cursor = tag.object_hash.to_string();
        }
        Ok((chain, cursor))
    }

    /// Unified code-pack planner and materializer for `ImportRepo`.
    ///
    /// Handles `full`, `incremental`, `shallow` (`deepen_depth`), and `blob:none`
    /// (`filter_spec`) under a single `LEGACY_VIEW_TIMEOUT` and capacity envelope,
    /// binds `CodeRefView` and `refs_before` from one ref snapshot, resolves tag
    /// chains via `get_tags_by_hashes` without full-table scans, subtracts the
    /// complete `have` commit+tree closure, attaches authorized tag chains when
    /// `include_tag` is set, materializes only the planned closure objects, and
    /// verifies `refs_before == refs_after` before encoding.
    pub(crate) async fn build_code_pack(
        &self,
        want: Vec<String>,
        have: Vec<String>,
        options: FetchPackOptions,
    ) -> Result<(ReceiverStream<Vec<u8>>, Vec<String>), GitError> {
        tokio::time::timeout(
            LEGACY_VIEW_TIMEOUT,
            self.build_code_pack_inner(want, have, options),
        )
        .await
        .map_err(|_| super::pack_error_from_mega(&TracesError::QueryTimeout.into()))?
        .map_err(|e| super::pack_error_from_mega(&Self::legacy_view_error(e)))
    }

    async fn build_code_pack_inner(
        &self,
        want: Vec<String>,
        have: Vec<String>,
        options: FetchPackOptions,
    ) -> Result<(ReceiverStream<Vec<u8>>, Vec<String>), MegaError> {
        if let Some(ref spec) = options.filter_spec
            && spec != "blob:none"
        {
            return Err(MegaError::Other(format!("unsupported filter spec: {spec}")));
        }
        let filter_blobs = options.filter_spec.as_deref() == Some("blob:none");
        let pack_config = &self.storage.config().pack;
        let storage = self.storage.git_db_storage();
        let kind = self.object_hash_kind()?;
        let repo_id = self.repo.repo_id;

        // 1. Single-snapshot authorization and fingerprint binding.
        let (view, refs_before) = self.code_refs_with_fingerprint().await?;
        let authorized_have = self
            .check_code_objects_with_view(&view, &want, &have)
            .await?;

        // 2. Iteratively load tag chains starting only from `want`, `authorized_have`,
        // and authorized `refs/tags/*` in `view.refs` (no full-table `get_tags_by_repo_id`).
        let mut tag_seeds: Vec<String> = want.clone();
        tag_seeds.extend(authorized_have.iter().cloned());
        if options.include_tag {
            for git_ref in &view.refs {
                if git_ref.ref_type == RefTypeEnum::Tag
                    || git_ref.ref_name.starts_with("refs/tags/")
                {
                    tag_seeds.push(git_ref.ref_git_id.clone());
                }
            }
        }
        let mut tags_by_id: HashMap<String, Tag> = HashMap::new();
        let mut queried_tag_ids: HashSet<String> = HashSet::new();
        let mut pending_tag_ids: Vec<String> = tag_seeds
            .into_iter()
            .filter(|id| queried_tag_ids.insert(id.clone()))
            .collect();
        while !pending_tag_ids.is_empty() {
            let mut batch = Vec::new();
            while batch.len() < 512 {
                let Some(id) = pending_tag_ids.pop() else {
                    break;
                };
                batch.push(id);
            }
            let models = storage.get_tags_by_hashes(repo_id, batch).await?;
            for model in models {
                let tag =
                    crate::jupiter::utils::converter::tag_from_git_model_with_kind(model, kind)?;
                let target = tag.object_hash.to_string();
                let tag_id = tag.id.to_string();
                tags_by_id.insert(tag_id, tag);
                if tags_by_id.len() > LEGACY_VIEW_MAX_REFS {
                    return Err(TracesError::ResponseBudget.into());
                }
                if queried_tag_ids.insert(target.clone()) {
                    pending_tag_ids.push(target);
                }
            }
        }

        // 3. Compute the `have` object closure `have_objs` (tags, commits + all ancestors,
        // and all reachable trees + blobs).
        let mut have_objs: HashSet<String> = HashSet::new();
        if !authorized_have.is_empty() {
            let mut have_terminals: Vec<String> = Vec::new();
            for id in &authorized_have {
                let (tag_chain, terminal) = Self::peel_tag_chain(id, &tags_by_id)?;
                for tag_id in tag_chain {
                    have_objs.insert(tag_id);
                }
                if !have_terminals.contains(&terminal) {
                    have_terminals.push(terminal);
                }
            }
            let mut seen_have_commits: HashSet<String> = HashSet::new();
            let mut have_root_trees: Vec<String> = Vec::new();
            let mut initial_models = Vec::new();
            for chunk in have_terminals.chunks(512) {
                initial_models.extend(
                    storage
                        .get_commits_by_hashes(repo_id, &chunk.to_vec())
                        .await?,
                );
            }
            let mut commit_frontier: Vec<git_commit::Model> = Vec::new();
            for model in initial_models {
                if seen_have_commits.insert(model.commit_id.clone()) {
                    have_objs.insert(model.commit_id.clone());
                    have_root_trees.push(model.tree.clone());
                    commit_frontier.push(model);
                }
            }
            if seen_have_commits.len() > LEGACY_VIEW_MAX_COMMITS {
                return Err(TracesError::ResponseBudget.into());
            }
            while !commit_frontier.is_empty() {
                let mut parent_ids: Vec<String> = Vec::new();
                for model in commit_frontier.drain(..) {
                    let parents = serde_json::from_value::<Vec<String>>(model.parents_id.clone())
                        .map_err(|_| TracesError::ObjectIntegrity)?;
                    for parent_id in parents {
                        if seen_have_commits.insert(parent_id.clone()) {
                            parent_ids.push(parent_id);
                        }
                    }
                }
                if seen_have_commits.len() > LEGACY_VIEW_MAX_COMMITS {
                    return Err(TracesError::ResponseBudget.into());
                }
                for chunk in parent_ids.chunks(512) {
                    let batch = chunk.to_vec();
                    let models = storage.get_commits_by_hashes(repo_id, &batch).await?;
                    if models.len() != batch.len() {
                        return Err(TracesError::ObjectIntegrity.into());
                    }
                    for model in models {
                        have_objs.insert(model.commit_id.clone());
                        have_root_trees.push(model.tree.clone());
                        commit_frontier.push(model);
                    }
                }
            }
            let non_commit_haves: Vec<String> = have_terminals
                .into_iter()
                .filter(|id| !seen_have_commits.contains(id))
                .collect();
            for id in &non_commit_haves {
                have_objs.insert(id.clone());
            }
            if !non_commit_haves.is_empty() {
                let tree_models = storage
                    .get_trees_by_hashes(repo_id, non_commit_haves)
                    .await?;
                for model in tree_models {
                    have_root_trees.push(model.tree_id);
                }
            }
            let mut visited_have_trees: HashSet<String> = HashSet::new();
            let mut pending_have_trees: Vec<String> = Vec::new();
            for tree_id in have_root_trees {
                if visited_have_trees.insert(tree_id.clone()) {
                    have_objs.insert(tree_id.clone());
                    pending_have_trees.push(tree_id);
                }
            }
            if have_objs.len() > LEGACY_VIEW_MAX_OBJECTS {
                return Err(TracesError::ResponseBudget.into());
            }
            while !pending_have_trees.is_empty() {
                let mut batch = Vec::new();
                while batch.len() < 512 {
                    let Some(tree_id) = pending_have_trees.pop() else {
                        break;
                    };
                    batch.push(tree_id);
                }
                let models = storage.get_trees_by_hashes(repo_id, batch.clone()).await?;
                if models.len() != batch.len() {
                    return Err(TracesError::ObjectIntegrity.into());
                }
                for model in models {
                    let tree = crate::jupiter::utils::converter::tree_from_git_model_with_kind(
                        model, kind,
                    )?;
                    for item in tree.tree_items {
                        let item_id = item.id.to_string();
                        have_objs.insert(item_id.clone());
                        if have_objs.len() > LEGACY_VIEW_MAX_OBJECTS {
                            return Err(TracesError::ResponseBudget.into());
                        }
                        if item.mode == TreeItemMode::Tree
                            && visited_have_trees.insert(item_id.clone())
                        {
                            pending_have_trees.push(item_id);
                        }
                    }
                }
            }
        }

        // 4. Peel `want` tag chains and build the base closure `B(mode)`.
        let mut b_set: HashSet<String> = HashSet::new();
        let mut planned_tag_ids: Vec<String> = Vec::new();
        let mut planned_tag_set: HashSet<String> = HashSet::new();
        let mut want_terminals: Vec<String> = Vec::new();
        for id in &want {
            let (tag_chain, terminal) = Self::peel_tag_chain(id, &tags_by_id)?;
            for tag_id in tag_chain {
                if !have_objs.contains(&tag_id) {
                    b_set.insert(tag_id.clone());
                    if planned_tag_set.insert(tag_id.clone()) {
                        planned_tag_ids.push(tag_id);
                    }
                }
            }
            if !want_terminals.contains(&terminal) {
                want_terminals.push(terminal);
            }
        }

        let mut initial_commit_models = Vec::new();
        for chunk in want_terminals.chunks(512) {
            initial_commit_models.extend(
                storage
                    .get_commits_by_hashes(repo_id, &chunk.to_vec())
                    .await?,
            );
        }
        let mut commit_terminal_ids: HashSet<String> = HashSet::new();
        let mut initial_commits: Vec<Commit> = Vec::new();
        for model in initial_commit_models {
            commit_terminal_ids.insert(model.commit_id.clone());
            let commit =
                crate::jupiter::utils::converter::commit_from_git_model_with_kind(model, kind)?;
            if !have_objs.contains(&commit.id.to_string()) {
                initial_commits.push(commit);
            }
        }

        let mut planned_commits: Vec<Commit> = Vec::new();
        let mut shallow_boundary: Vec<String> = Vec::new();
        if !initial_commits.is_empty() {
            let mut seen_commits: HashSet<String> = HashSet::new();
            let mut level: Vec<Commit> = Vec::new();
            for commit in initial_commits {
                if seen_commits.insert(commit.id.to_string()) {
                    planned_commits.push(commit.clone());
                    level.push(commit);
                }
            }
            if seen_commits.len() > LEGACY_VIEW_MAX_COMMITS {
                return Err(TracesError::ResponseBudget.into());
            }
            if let Some(depth) = options.deepen_depth {
                for step in 0..depth {
                    if step + 1 == depth {
                        break;
                    }
                    let mut next_ids: Vec<String> = Vec::new();
                    for commit in &level {
                        for parent_id in &commit.parent_commit_ids {
                            let parent_id = parent_id.to_string();
                            if !have_objs.contains(&parent_id)
                                && seen_commits.insert(parent_id.clone())
                            {
                                next_ids.push(parent_id);
                            }
                        }
                    }
                    if seen_commits.len() > LEGACY_VIEW_MAX_COMMITS {
                        return Err(TracesError::ResponseBudget.into());
                    }
                    if next_ids.is_empty() {
                        break;
                    }
                    let mut next_level: Vec<Commit> = Vec::new();
                    for chunk in next_ids.chunks(512) {
                        let batch = chunk.to_vec();
                        let models = storage.get_commits_by_hashes(repo_id, &batch).await?;
                        if models.len() != batch.len() {
                            return Err(TracesError::ObjectIntegrity.into());
                        }
                        for model in models {
                            let parent =
                                crate::jupiter::utils::converter::commit_from_git_model_with_kind(
                                    model, kind,
                                )?;
                            planned_commits.push(parent.clone());
                            next_level.push(parent);
                        }
                    }
                    level = next_level;
                }
                let included: HashSet<String> =
                    planned_commits.iter().map(|c| c.id.to_string()).collect();
                shallow_boundary = planned_commits
                    .iter()
                    .filter(|commit| {
                        commit.parent_commit_ids.iter().any(|parent| {
                            let pid = parent.to_string();
                            !included.contains(&pid) && !have_objs.contains(&pid)
                        })
                    })
                    .map(|commit| commit.id.to_string())
                    .collect();
            } else {
                let mut frontier = level;
                while !frontier.is_empty() {
                    let mut next_ids: Vec<String> = Vec::new();
                    for commit in frontier.drain(..) {
                        for parent_id in commit.parent_commit_ids {
                            let parent_id = parent_id.to_string();
                            if !have_objs.contains(&parent_id)
                                && seen_commits.insert(parent_id.clone())
                            {
                                next_ids.push(parent_id);
                            }
                        }
                    }
                    if seen_commits.len() > LEGACY_VIEW_MAX_COMMITS {
                        return Err(TracesError::ResponseBudget.into());
                    }
                    if next_ids.is_empty() {
                        break;
                    }
                    for chunk in next_ids.chunks(512) {
                        let batch = chunk.to_vec();
                        let models = storage.get_commits_by_hashes(repo_id, &batch).await?;
                        if models.len() != batch.len() {
                            return Err(TracesError::ObjectIntegrity.into());
                        }
                        for model in models {
                            let parent =
                                crate::jupiter::utils::converter::commit_from_git_model_with_kind(
                                    model, kind,
                                )?;
                            planned_commits.push(parent.clone());
                            frontier.push(parent);
                        }
                    }
                }
            }
            for commit in &planned_commits {
                b_set.insert(commit.id.to_string());
            }
        }

        // Resolve non-commit want terminals (explicit trees or explicit blobs).
        let non_commit_terminals: Vec<String> = want_terminals
            .iter()
            .filter(|id| !commit_terminal_ids.contains(*id))
            .cloned()
            .collect();
        let mut tree_terminal_ids: HashSet<String> = HashSet::new();
        if !non_commit_terminals.is_empty() {
            for chunk in non_commit_terminals.chunks(512) {
                let tree_models = storage.get_trees_by_hashes(repo_id, chunk.to_vec()).await?;
                for model in tree_models {
                    tree_terminal_ids.insert(model.tree_id);
                }
            }
        }
        let blob_terminal_ids: Vec<String> = non_commit_terminals
            .into_iter()
            .filter(|id| !tree_terminal_ids.contains(id))
            .collect();
        if !blob_terminal_ids.is_empty() {
            let mut found_blobs = 0usize;
            for chunk in blob_terminal_ids.chunks(512) {
                let models = storage.get_blobs_by_hashes(repo_id, chunk.to_vec()).await?;
                found_blobs += models.len();
            }
            if found_blobs != blob_terminal_ids.len() {
                return Err(TracesError::UnknownScope.into());
            }
        }

        // Walk root trees and subtrees in batches of 512.
        let mut root_tree_ids: Vec<String> = planned_commits
            .iter()
            .map(|c| c.tree_id.to_string())
            .collect();
        root_tree_ids.extend(tree_terminal_ids.iter().cloned());

        let mut planned_trees: Vec<Tree> = Vec::new();
        let mut visited_trees: HashSet<String> = HashSet::new();
        let mut planned_blob_ids: Vec<String> = Vec::new();
        let mut planned_blob_set: HashSet<String> = HashSet::new();
        let mut traversed_objects: HashSet<String> = b_set.clone();

        let mut pending_tree_ids: Vec<String> = Vec::new();
        for tree_id in root_tree_ids {
            traversed_objects.insert(tree_id.clone());
            if !have_objs.contains(&tree_id) && visited_trees.insert(tree_id.clone()) {
                b_set.insert(tree_id.clone());
                pending_tree_ids.push(tree_id);
            }
        }
        if traversed_objects.len() > LEGACY_VIEW_MAX_OBJECTS {
            return Err(TracesError::ResponseBudget.into());
        }

        while !pending_tree_ids.is_empty() {
            let mut batch = Vec::new();
            while batch.len() < 512 {
                let Some(tree_id) = pending_tree_ids.pop() else {
                    break;
                };
                batch.push(tree_id);
            }
            let models = storage.get_trees_by_hashes(repo_id, batch.clone()).await?;
            if models.len() != batch.len() {
                return Err(TracesError::ObjectIntegrity.into());
            }
            for model in models {
                let tree =
                    crate::jupiter::utils::converter::tree_from_git_model_with_kind(model, kind)?;
                for item in &tree.tree_items {
                    let item_id = item.id.to_string();
                    traversed_objects.insert(item_id.clone());
                    if traversed_objects.len() > LEGACY_VIEW_MAX_OBJECTS {
                        return Err(TracesError::ResponseBudget.into());
                    }
                    if have_objs.contains(&item_id) {
                        continue;
                    }
                    match item.mode {
                        TreeItemMode::Tree => {
                            if visited_trees.insert(item_id.clone()) {
                                b_set.insert(item_id.clone());
                                pending_tree_ids.push(item_id);
                            }
                        }
                        TreeItemMode::Blob | TreeItemMode::BlobExecutable | TreeItemMode::Link => {
                            if !filter_blobs {
                                b_set.insert(item_id.clone());
                                if planned_blob_set.insert(item_id.clone()) {
                                    planned_blob_ids.push(item_id);
                                }
                            }
                        }
                        TreeItemMode::Commit => {}
                    }
                }
                planned_trees.push(tree);
            }
        }

        for blob_id in blob_terminal_ids {
            traversed_objects.insert(blob_id.clone());
            if traversed_objects.len() > LEGACY_VIEW_MAX_OBJECTS {
                return Err(TracesError::ResponseBudget.into());
            }
            if !have_objs.contains(&blob_id) {
                b_set.insert(blob_id.clone());
                if planned_blob_set.insert(blob_id.clone()) {
                    planned_blob_ids.push(blob_id);
                }
            }
        }

        // 5. Attach authorized tag chains `T(B)` when `options.include_tag` is set.
        // Only chains rooted at an authorized `refs/tags/*` in `view.refs` whose
        // peeled target is in the base closure `B(mode)` (`b_base`) are attached.
        if options.include_tag {
            let b_base = b_set.clone();
            for git_ref in &view.refs {
                if git_ref.ref_type == RefTypeEnum::Tag
                    || git_ref.ref_name.starts_with("refs/tags/")
                {
                    let (tag_chain, terminal) =
                        Self::peel_tag_chain(&git_ref.ref_git_id, &tags_by_id)?;
                    if !tag_chain.is_empty() && b_base.contains(&terminal) {
                        for tag_id in tag_chain {
                            if !have_objs.contains(&tag_id) {
                                b_set.insert(tag_id.clone());
                                if planned_tag_set.insert(tag_id.clone()) {
                                    planned_tag_ids.push(tag_id);
                                }
                            }
                        }
                    }
                }
            }
        }

        if b_set.len() > LEGACY_VIEW_MAX_OBJECTS {
            return Err(TracesError::ResponseBudget.into());
        }

        // 6. Materialize only the planned closure objects (commits, trees, blobs, tags).
        let mut entries: Vec<MetaAttached<Entry, EntryMeta>> = Vec::with_capacity(b_set.len());
        for commit in planned_commits {
            entries.push(MetaAttached {
                inner: commit.into(),
                meta: EntryMeta::new(),
            });
        }
        for tree in planned_trees {
            entries.push(MetaAttached {
                inner: tree.into(),
                meta: EntryMeta::new(),
            });
        }
        if !planned_blob_ids.is_empty() {
            let mut blob_meta: HashMap<String, EntryMeta> = HashMap::new();
            for chunk in planned_blob_ids.chunks(512) {
                blob_meta.extend(self.get_blob_metadata_by_hashes(chunk.to_vec()).await?);
            }
            let default_meta = EntryMeta::default();
            let mut blobs_stream = self
                .storage
                .git_service
                .get_objects_stream(planned_blob_ids.clone());
            let mut loaded_blobs: HashMap<String, MetaAttached<Entry, EntryMeta>> =
                HashMap::with_capacity(planned_blob_ids.len());
            while let Some(item) = blobs_stream.next().await {
                let (_, stream, _) =
                    item.map_err(|e| MegaError::Other(format!("blob stream read failed: {e}")))?;
                let data = stream
                    .try_fold(Vec::new(), |mut acc, bytes| async move {
                        acc.extend_from_slice(&bytes);
                        Ok(acc)
                    })
                    .await
                    .map_err(|e| MegaError::Other(format!("blob stream fold failed: {e}")))?;
                let blob = Blob::from_content_bytes_with_kind(kind, data)
                    .map_err(|e| MegaError::Other(e.to_string()))?;
                let blob_id = blob.id.to_string();
                let meta = blob_meta.get(&blob_id).unwrap_or(&default_meta).clone();
                loaded_blobs.insert(
                    blob_id,
                    MetaAttached {
                        inner: blob.into(),
                        meta,
                    },
                );
            }
            for blob_id in &planned_blob_ids {
                let entry = loaded_blobs
                    .remove(blob_id)
                    .ok_or(TracesError::ObjectIntegrity)?;
                entries.push(entry);
            }
        }
        for tag_id in planned_tag_ids {
            let tag = tags_by_id
                .get(&tag_id)
                .cloned()
                .ok_or(TracesError::ObjectIntegrity)?;
            entries.push(MetaAttached {
                inner: tag.into(),
                meta: EntryMeta::new(),
            });
        }

        let mut emitted_ids: HashSet<String> = HashSet::with_capacity(entries.len());
        entries.retain(|entry| emitted_ids.insert(entry.inner.hash.to_string()));
        if emitted_ids != b_set {
            return Err(TracesError::ObjectIntegrity.into());
        }
        let total = entries.len();
        if total > LEGACY_VIEW_MAX_OBJECTS {
            return Err(TracesError::ResponseBudget.into());
        }
        let _header_count = u32::try_from(total).map_err(|_| TracesError::ResponseBudget)?;

        // 7. Post-materialization ref-fingerprint check against the initial snapshot.
        let refs_after = Self::ref_fingerprint(&storage, repo_id).await?;
        if refs_before != refs_after {
            return Err(MegaError::Other(
                "refs changed while building the pack; retry the fetch".to_owned(),
            ));
        }

        // 8. Stream encoded pack entries. The dependency encoder requires a
        // nonzero object count, but a fully satisfied incremental request must
        // still return a valid empty PACK after all authorization/ref checks.
        let (stream_tx, stream_rx) = mpsc::channel(pack_config.channel_message_size);
        if total == 0 {
            stream_tx
                .send(Self::empty_code_pack(kind))
                .await
                .map_err(|e| MegaError::Other(format!("empty pack stream closed: {e}")))?;
            drop(stream_tx);
            return Ok((ReceiverStream::new(stream_rx), shallow_boundary));
        }
        let (entry_tx, entry_rx) = mpsc::channel(pack_config.channel_message_size);
        let encoder = PackEncoder::new_with_hash_kind(kind, total, 0, stream_tx);
        encoder
            .encode_async(entry_rx)
            .await
            .map_err(|e| MegaError::Other(format!("pack encode failed: {e}")))?;

        tokio::spawn(async move {
            for entry in entries {
                if entry_tx.send(entry).await.is_err() {
                    break;
                }
            }
        });

        Ok((ReceiverStream::new(stream_rx), shallow_boundary))
    }

    fn empty_code_pack(kind: HashKind) -> Vec<u8> {
        let mut pack = b"PACK\0\0\0\x02\0\0\0\0".to_vec();
        let checksum = ObjectHash::new_for_kind(kind, &pack);
        pack.extend_from_slice(&checksum.to_data());
        pack
    }

    fn legacy_view_error(error: MegaError) -> MegaError {
        match error {
            MegaError::Db(_) => TracesError::QueryTimeout.into(),
            other => other,
        }
    }

    fn code_head(&self, refs: Vec<Refs>, fallback: bool) -> Result<(String, Vec<Refs>), MegaError> {
        let (mut head, refs) = self.find_head_hash(refs)?;
        if fallback
            && is_protocol_zero_id(&head)
            && let Some(code_ref) = refs
                .iter()
                .find(|git_ref| git_ref.ref_name == "refs/heads/main")
                .or_else(|| {
                    refs.iter()
                        .find(|git_ref| git_ref.ref_name.starts_with("refs/heads/"))
                })
        {
            head.clone_from(&code_ref.ref_hash);
        }
        Ok((head, refs))
    }

    async fn load_commit_graph(&self, roots: Vec<String>) -> Result<CommitGraph, MegaError> {
        let storage = self.storage.git_db_storage();
        let mut pending = roots;
        let mut queried = HashSet::new();
        let mut graph = CommitGraph {
            models: HashMap::new(),
            parents: HashMap::new(),
        };
        while !pending.is_empty() {
            let mut batch = Vec::new();
            while batch.len() < 512 {
                let Some(hash) = pending.pop() else {
                    break;
                };
                if queried.insert(hash.clone()) {
                    batch.push(hash);
                }
            }
            if batch.is_empty() {
                continue;
            }
            if queried.len() > LEGACY_VIEW_MAX_COMMITS {
                return Err(TracesError::ResponseBudget.into());
            }
            let commits = storage
                .get_commits_by_hashes(self.repo.repo_id, &batch)
                .await?;
            if commits.len() != batch.len() {
                return Err(TracesError::ObjectIntegrity.into());
            }
            for commit in commits {
                let parents = serde_json::from_value::<Vec<String>>(commit.parents_id.clone())
                    .map_err(|_| TracesError::ObjectIntegrity)?;
                pending.extend(parents.iter().cloned());
                graph.parents.insert(commit.commit_id.clone(), parents);
                graph.models.insert(commit.commit_id.clone(), commit);
            }
        }
        Ok(graph)
    }

    fn reachable_commits(
        roots: &[String],
        parents: &HashMap<String, Vec<String>>,
    ) -> HashSet<String> {
        let mut seen = HashSet::new();
        let mut pending = roots.to_vec();
        while let Some(hash) = pending.pop() {
            if seen.insert(hash.clone())
                && let Some(ancestors) = parents.get(&hash)
            {
                pending.extend(ancestors.iter().cloned());
            }
        }
        seen
    }

    async fn code_refs(&self) -> Result<CodeRefView, MegaError> {
        Ok(self.code_refs_with_fingerprint().await?.0)
    }

    async fn code_refs_with_fingerprint(&self) -> Result<(CodeRefView, String), MegaError> {
        let storage = self.storage.git_db_storage();
        let mut refs = storage
            .get_ref_limited(self.repo.repo_id, (LEGACY_VIEW_MAX_REFS + 2) as u64)
            .await?;
        let mut trace_tip = refs
            .iter()
            .find(|row| row.ref_name == LEGACY_TRACES_REF)
            .map(|row| row.ref_git_id.clone());
        if refs.len() == LEGACY_VIEW_MAX_REFS + 2 && trace_tip.is_none() {
            trace_tip = storage
                .get_refs_by_names(self.repo.repo_id, &[LEGACY_TRACES_REF.to_owned()])
                .await?
                .into_iter()
                .next()
                .map(|row| row.ref_git_id);
            if trace_tip.is_none() {
                refs = storage.get_ref(self.repo.repo_id).await?;
                trace_tip = refs
                    .iter()
                    .find(|row| row.ref_name == LEGACY_TRACES_REF)
                    .map(|row| row.ref_git_id.clone());
            }
        }
        let fingerprint = Self::fingerprint_from_ref_rows(&refs);
        refs.retain(|row| row.ref_name != LEGACY_TRACES_REF);
        let has_legacy_traces = trace_tip.is_some();
        if !has_legacy_traces {
            return Ok((
                CodeRefView {
                    refs,
                    has_legacy_traces: false,
                    commits: Vec::new(),
                    tag_ids: HashSet::new(),
                    direct_objects: Vec::new(),
                    contaminated_commits: HashSet::new(),
                },
                fingerprint,
            ));
        }
        if refs.len() > LEGACY_VIEW_MAX_REFS {
            return Err(TracesError::ResponseBudget.into());
        }
        let tags: HashMap<_, _> = storage
            .get_tags_by_repo_id_limited(self.repo.repo_id, (LEGACY_VIEW_MAX_REFS + 1) as u64)
            .await?
            .into_iter()
            .map(|tag| (tag.tag_id.clone(), tag))
            .collect();
        if tags.len() > LEGACY_VIEW_MAX_REFS {
            return Err(TracesError::ResponseBudget.into());
        }
        let mut resolved = Vec::with_capacity(refs.len());
        for git_ref in refs {
            let mut target = git_ref.ref_git_id.clone();
            let mut tag_ids = HashSet::new();
            if git_ref.ref_type == RefTypeEnum::Tag {
                while let Some(tag) = tags.get(&target) {
                    if !tag_ids.insert(target.clone()) {
                        return Err(TracesError::ObjectIntegrity.into());
                    }
                    target = tag.object_id.clone();
                }
            }
            resolved.push((git_ref, target, tag_ids));
        }
        let targets: Vec<String> = resolved
            .iter()
            .map(|(_, target, _)| target.clone())
            .collect();
        let mut commit_targets = HashSet::new();
        for batch in targets.chunks(512) {
            commit_targets.extend(
                storage
                    .get_commits_by_hashes(self.repo.repo_id, &batch.to_vec())
                    .await?
                    .into_iter()
                    .map(|commit| commit.commit_id),
            );
        }
        let trace_tip = trace_tip.ok_or(TracesError::ObjectIntegrity)?;
        let mut roots = vec![trace_tip.clone()];
        roots.extend(commit_targets.iter().cloned());
        let graph = self.load_commit_graph(roots).await?;
        let trace_commits = Self::reachable_commits(&[trace_tip], &graph.parents);
        let mut descendants = HashMap::<String, Vec<String>>::new();
        for (child, parents) in &graph.parents {
            for parent in parents {
                descendants
                    .entry(parent.clone())
                    .or_default()
                    .push(child.clone());
            }
        }
        let mut contaminated = trace_commits.clone();
        let mut pending: Vec<String> = trace_commits.iter().cloned().collect();
        while let Some(hash) = pending.pop() {
            if let Some(children) = descendants.get(&hash) {
                for child in children {
                    if contaminated.insert(child.clone()) {
                        pending.push(child.clone());
                    }
                }
            }
        }
        let mut view = CodeRefView {
            refs: Vec::new(),
            has_legacy_traces,
            commits: Vec::new(),
            tag_ids: HashSet::new(),
            direct_objects: Vec::new(),
            contaminated_commits: HashSet::new(),
        };
        let mut clean_roots = Vec::new();
        let mut polluted_roots = Vec::new();
        for (git_ref, target, tag_ids) in resolved {
            if commit_targets.contains(&target) {
                if contaminated.contains(&target) {
                    polluted_roots.push(target);
                    continue;
                }
                clean_roots.push(target);
            } else if git_ref.ref_type == RefTypeEnum::Branch {
                return Err(TracesError::ObjectIntegrity.into());
            } else if storage.object_exists(self.repo.repo_id, &target).await? {
                view.direct_objects.push(target);
            } else {
                return Err(TracesError::ObjectIntegrity.into());
            }
            view.refs.push(git_ref);
            view.tag_ids.extend(tag_ids);
        }
        let clean_ids = Self::reachable_commits(&clean_roots, &graph.parents);
        let polluted_ids = Self::reachable_commits(&polluted_roots, &graph.parents);
        view.commits = clean_ids
            .iter()
            .filter_map(|hash| graph.models.get(hash).cloned())
            .collect();
        view.contaminated_commits = polluted_ids
            .difference(&trace_commits)
            .filter(|hash| contaminated.contains(*hash) && !clean_ids.contains(*hash))
            .cloned()
            .collect();
        Ok((view, fingerprint))
    }

    #[allow(
        clippy::double_must_use,
        reason = "async_recursion adds must_use to the generated boxed Future"
    )]
    #[async_recursion]
    async fn collect_code_tree_objects(
        &self,
        tree: Tree,
        authorized: &mut HashSet<String>,
    ) -> Result<(), MegaError> {
        let storage = self.storage.git_db_storage();
        for item in tree.tree_items {
            let hash = item.id.to_string();
            match item.mode {
                TreeItemMode::Tree if authorized.insert(hash.clone()) => {
                    let child = storage
                        .get_tree_by_hash(self.repo.repo_id, &hash)
                        .await?
                        .ok_or(TracesError::ObjectIntegrity)?;
                    let child = crate::jupiter::utils::converter::tree_from_git_model_with_kind(
                        child,
                        self.object_hash_kind()?,
                    )?;
                    self.collect_code_tree_objects(child, authorized).await?;
                }
                TreeItemMode::Blob | TreeItemMode::BlobExecutable | TreeItemMode::Link => {
                    authorized.insert(hash);
                }
                TreeItemMode::Tree | TreeItemMode::Commit => {}
            }
            if authorized.len() > LEGACY_VIEW_MAX_OBJECTS {
                return Err(TracesError::ResponseBudget.into());
            }
        }
        Ok(())
    }

    async fn check_code_objects(
        &self,
        want: &[String],
        have: &[String],
    ) -> Result<Vec<String>, MegaError> {
        let view = self.code_refs().await?;
        self.check_code_objects_with_view(&view, want, have).await
    }

    async fn check_code_objects_with_view(
        &self,
        view: &CodeRefView,
        want: &[String],
        have: &[String],
    ) -> Result<Vec<String>, MegaError> {
        if !view.has_legacy_traces || (want.is_empty() && have.is_empty()) {
            return Ok(have.to_vec());
        }
        let code_commits: HashSet<_> = view
            .commits
            .iter()
            .map(|commit| commit.commit_id.as_str())
            .collect();
        if want.iter().all(|hash| code_commits.contains(hash.as_str())) {
            return Ok(have
                .iter()
                .filter(|hash| code_commits.contains(hash.as_str()) || view.tag_ids.contains(*hash))
                .cloned()
                .collect());
        }
        let mut authorized = view.tag_ids.clone();
        let storage = self.storage.git_db_storage();
        for object_id in &view.direct_objects {
            if authorized.insert(object_id.clone())
                && let Some(tree) = storage
                    .get_tree_by_hash(self.repo.repo_id, object_id)
                    .await?
            {
                let tree = crate::jupiter::utils::converter::tree_from_git_model_with_kind(
                    tree,
                    self.object_hash_kind()?,
                )?;
                self.collect_code_tree_objects(tree, &mut authorized)
                    .await?;
            }
        }
        for commit in &view.commits {
            authorized.insert(commit.commit_id.clone());
            if authorized.insert(commit.tree.clone()) {
                let tree = storage
                    .get_tree_by_hash(self.repo.repo_id, &commit.tree)
                    .await?
                    .ok_or(TracesError::ObjectIntegrity)?;
                let tree = crate::jupiter::utils::converter::tree_from_git_model_with_kind(
                    tree,
                    self.object_hash_kind()?,
                )?;
                self.collect_code_tree_objects(tree, &mut authorized)
                    .await?;
            }
        }
        for hash in want {
            if authorized.contains(hash) {
                continue;
            }
            if view.contaminated_commits.contains(hash) {
                return Err(TracesError::TraceHistoryInCode.into());
            }
            return Err(TracesError::UnknownScope.into());
        }
        Ok(have
            .iter()
            .filter(|hash| code_commits.contains(hash.as_str()) || authorized.contains(*hash))
            .cloned()
            .collect())
    }

    /// One receive-pack tag write inside `txn`: the liveness lock, then
    /// Write a tag `import_refs` update with liveness fence and optional MST/2 publication.
    pub(crate) async fn write_tag_ref_in_txn(
        &self,
        refs: &RefCommand,
        txn: &DatabaseTransaction,
    ) -> Result<bool, MegaError> {
        use crate::{
            ceres::model::tag::is_immutable_release_tag,
            common::utils::canonicalize_mono_ref_path,
            jupiter::storage::mst2_publication_storage::{
                PublicationPreparation, PublicationRequest,
            },
        };

        let storage = self.storage.git_db_storage();
        storage
            .lock_live_import_repo(txn, self.repo.repo_id, &self.repo.repo_path)
            .await?;

        let mst2 = &self.storage.config().mst2;
        if mst2.publication_enabled
            && refs.ref_type == RefTypeEnum::Tag
            && is_immutable_release_tag(&refs.ref_name)
            && matches!(refs.command_type, CommandType::Delete | CommandType::Update)
        {
            return Err(MegaError::Other(format!(
                "MST2_PUBLICATION_CONFLICT: immutable release tag '{}' cannot be mutated or deleted",
                refs.ref_name
            )));
        }

        let publication = if mst2.publication_enabled && refs.ref_type == RefTypeEnum::Tag {
            let mono = self.storage.mono_storage();
            let canonical_path = canonicalize_mono_ref_path(&self.repo.repo_path)?;
            let cmd_kind = match refs.command_type {
                CommandType::Create => "create",
                CommandType::Update => "update",
                CommandType::Delete => "delete",
            };
            let op_id = format!(
                "mst2:import-tag:{}:{}:{}:{}",
                self.repo.repo_id, refs.ref_name, refs.old_id, refs.new_id
            );
            let req = PublicationRequest::for_writer(
                op_id,
                canonical_path,
                "import_tag",
                &[
                    cmd_kind.as_bytes(),
                    refs.ref_name.as_bytes(),
                    refs.old_id.as_bytes(),
                    refs.new_id.as_bytes(),
                ],
                mst2.writer_epoch_i64(),
            )
            .map_err(|error| MegaError::Other(error.to_string()))?;
            match mono
                .begin_publication_in_txn(txn, req)
                .await
                .map_err(|error| MegaError::Other(error.to_string()))?
            {
                PublicationPreparation::AlreadyCommitted(_) => {
                    let current = storage
                        .get_ref_by_name_in_txn(self.repo.repo_id, &refs.ref_name, txn)
                        .await?;
                    let matches_committed = match refs.command_type {
                        CommandType::Create | CommandType::Update => current
                            .as_ref()
                            .is_some_and(|row| row.ref_git_id == refs.new_id),
                        CommandType::Delete => current.is_none(),
                    };
                    return Ok(matches_committed);
                }
                PublicationPreparation::AlreadyCommittedNoop(_) => {
                    return Err(MegaError::Other(
                        "MST2_PUBLICATION_INTEGRITY_ERROR: import tag replayed a no-op".into(),
                    ));
                }
                PublicationPreparation::Prepared(prepared) => Some((mono, prepared)),
            }
        } else {
            None
        };

        let applied = match refs.command_type {
            CommandType::Create => {
                storage
                    .create_ref_if_absent(self.repo.repo_id, refs.clone().into(), txn)
                    .await?
            }
            CommandType::Delete => {
                storage
                    .remove_ref_if_unchanged(self.repo.repo_id, &refs.ref_name, &refs.old_id, txn)
                    .await?
            }
            CommandType::Update => {
                storage
                    .update_ref_if_unchanged(
                        self.repo.repo_id,
                        &refs.ref_name,
                        &refs.old_id,
                        &refs.new_id,
                        txn,
                    )
                    .await?
            }
        };
        if applied && let Some((mono, prepared)) = publication {
            mono.record_publication_in_txn(txn, prepared, &refs.old_id, &refs.new_id)
                .await
                .map_err(|error| MegaError::Other(error.to_string()))?;
        }
        Ok(applied)
    }

    /// `(blob_id, path)` of every blob under this push's head.
    async fn filepath_pairs(&self) -> Result<Vec<(String, String)>, MegaError> {
        // Prefer the branch tip from this receive-pack (same as `attach_to_monorepo_parent`).
        // DB `import_refs` is not updated until the attach transaction, so reading HEAD only
        // from the DB would still see the pre-push tip during finalize.
        let from_commands = {
            let cmds = self
                .command_list
                .lock()
                .expect("command_list lock poisoned");
            cmds.iter()
                .find(|c| c.ref_type == RefTypeEnum::Branch && !is_protocol_zero_id(&c.new_id))
                .map(|c| c.new_id.clone())
        };
        let Some(current_head) = from_commands else {
            return Ok(Vec::new());
        };
        if is_protocol_zero_id(&current_head) {
            return Ok(Vec::new());
        }
        let git_db = self.storage.git_db_storage();
        let kind = self.object_hash_kind()?;
        let commit = crate::jupiter::utils::converter::commit_from_git_model_with_kind(
            git_db
                .get_commit_by_hash(self.repo.repo_id, &current_head)
                .await?
                .ok_or_else(|| MegaError::NotFound(format!("commit {current_head}")))?,
            kind,
        )?;
        let root_tree = crate::jupiter::utils::converter::tree_from_git_model_with_kind(
            git_db
                .get_tree_by_hash(self.repo.repo_id, &commit.tree_id.to_string())
                .await?
                .ok_or_else(|| MegaError::NotFound(format!("tree {}", commit.tree_id)))?,
            kind,
        )?;
        collect_git_blob_filepaths(
            git_db,
            self.repo.repo_id,
            root_tree,
            PathBuf::new(),
            self.object_hash_kind()?,
        )
        .await
    }

    /// `IMPORT_REPO_REMOVED` when the repository is gone (the sweep took the
    /// objects), else `error`.
    async fn removed_or(&self, error: MegaError) -> MegaError {
        match import_repo_is_live(&self.storage, self.repo.repo_id, &self.repo.repo_path).await {
            Ok(false) => ImportRepoError::Removed {
                path: self.repo.repo_path.clone(),
            }
            .into(),
            _ => error,
        }
    }

    /// Whether this push's branch commands are already in effect: every
    /// Create / Update ref points at its `new_id` and every Delete ref is gone.
    async fn attach_refs_applied(&self, payload: &AttachPayload) -> Result<bool, MegaError> {
        let names: Vec<String> = payload
            .commands
            .iter()
            .map(|cmd| cmd.ref_name.clone())
            .collect();
        let refs = self
            .storage
            .git_db_storage()
            .get_refs_by_names(self.repo.repo_id, &names)
            .await?;
        Ok(payload.commands.iter().all(|cmd| {
            let current = refs
                .iter()
                .find(|r| r.ref_name == cmd.ref_name)
                .map(|r| r.ref_git_id.as_str());
            match cmd.command_type.as_str() {
                "Delete" => current.is_none(),
                _ => current == Some(cmd.new_id.as_str()),
            }
        }))
    }

    // attach import repo to monorepo parent tree via MonoWriteQueue (TP-08).
    pub(crate) async fn attach_to_monorepo_parent(&self) -> Result<(), MegaError> {
        // Snapshot commands without holding the mutex across await (Send + avoids deadlocks).
        let commands_snapshot: Vec<RefCommand> = self
            .command_list
            .lock()
            .expect("command_list lock poisoned")
            .clone();
        let commit_id = commands_snapshot
            .iter()
            .find(|c| {
                c.status == "ok"
                    && c.ref_type == RefTypeEnum::Branch
                    && !is_protocol_zero_id(&c.new_id)
            })
            .map(|c| c.new_id.clone())
            // A delete-only batch has no tip; it still goes through B3 so the
            // branch writes stay inside the attach transaction (GC-FU-03).
            .unwrap_or_else(|| ZERO_ID.to_owned());

        let path = crate::common::utils::canonicalize_mono_ref_path(&self.repo.repo_path)?;
        // Materialization precheck permits P=/ (main@/ does not participate), but
        // ImportRepo attach mounts a named leaf via search_and_create_tree and
        // cannot target the monorepo root itself — fail before enqueue.
        if path == "/" {
            return Err(MegaError::Other(
                "attach to monorepo path '/' is not supported (no leaf name for tree mount)".into(),
            ));
        }
        let mono = self.storage.mono_storage();
        // Materialization precheck runs under B3 lock only so identical retries
        // can adopt/replay Done without being blocked by post-success lazy
        // materialization of the target path.

        let attach_cmds: Vec<AttachCommand> = commands_snapshot
            .iter()
            .filter(|c| c.status == "ok" && c.ref_type == RefTypeEnum::Branch)
            .map(|c| AttachCommand {
                ref_name: c.ref_name.clone(),
                old_id: c.old_id.clone(),
                new_id: c.new_id.clone(),
                command_type: match c.command_type {
                    CommandType::Create => "Create".into(),
                    CommandType::Update => "Update".into(),
                    CommandType::Delete => "Delete".into(),
                },
                ref_type: "branch".into(),
                default_branch: c.default_branch,
            })
            .collect();
        let payload = AttachPayload {
            op: AttachOp::Attach,
            repo_id: self.repo.repo_id,
            repo_path: path.clone(),
            commands: attach_cmds.clone(),
        };
        let fingerprint_rows: Vec<_> = attach_cmds
            .iter()
            .map(|c| {
                (
                    c.ref_name.clone(),
                    c.command_type.clone(),
                    c.old_id.clone(),
                    c.new_id.clone(),
                )
            })
            .collect();
        let fingerprint = normalize_attach_commands(&fingerprint_rows);
        let mut operation_id = attach_operation_id(&self.repo.repo_id.to_string(), &fingerprint);
        let payload_json = serde_json::to_value(&payload)
            .map_err(|e| MegaError::Other(format!("attach payload encode: {e}")))?;

        // A Done row is a permanent replay key for its operation id, and once
        // pushes may update, force and delete, the same command set can come
        // round again after the refs moved away. A replay therefore only
        // counts when this push's refs are already in place; otherwise the
        // push is enqueued once more under a fresh id and B3's CAS decides.
        let mut replayed_stale = false;
        let wait = loop {
            let old_id = mono
                .get_main_ref("/")
                .await?
                .map(|r| r.ref_commit_hash)
                .unwrap_or_else(|| ZERO_ID.to_owned());
            let wait = self
                .storage
                .push_queue_service
                .enqueue_and_wait(EnqueueRequest {
                    kind: crate::callisto::sea_orm_active_enums::PushQueueKindEnum::Attach,
                    operation_id: operation_id.clone(),
                    path: path.clone(),
                    old_id,
                    new_id: commit_id.clone(),
                    requester: None,
                    payload: payload_json.clone(),
                    ref_name: None,
                    is_delete: false,
                })
                .await?;
            match wait {
                QueueWaitResult::Replayed { id, .. }
                    if !self.attach_refs_applied(&payload).await? =>
                {
                    if replayed_stale {
                        return Err(MegaError::Other(format!(
                            "ImportRepo attach replayed push_queue id {id} but the refs did not move; retry the push"
                        )));
                    }
                    replayed_stale = true;
                    operation_id = attach_operation_id(
                        &format!("{}#{}", self.repo.repo_id, uuid::Uuid::new_v4()),
                        &fingerprint,
                    );
                }
                wait => break wait,
            }
        };

        match wait {
            // Refs already in effect, but a delete-only round replayed after a
            // detach also reads as applied: the repository must still be live.
            QueueWaitResult::Replayed { .. } => {
                if import_repo_is_live(&self.storage, self.repo.repo_id, &self.repo.repo_path)
                    .await?
                {
                    Ok(())
                } else {
                    Err(ImportRepoError::Removed {
                        path: self.repo.repo_path.clone(),
                    }
                    .into())
                }
            }
            QueueWaitResult::Abandoned { id } => Err(MegaError::Other(format!(
                "attach wait abandoned for push_queue id {id}"
            ))),
            QueueWaitResult::Rejected { id, message } => {
                Err(attach_refusal(&payload, id, &message))
            }
            QueueWaitResult::Ready { id } => {
                let ctx = AttachExecContext {
                    storage: self.storage.clone(),
                    git_object_cache: self.git_object_cache.clone(),
                };
                match self
                    .storage
                    .push_queue_service
                    .execute_b3(
                        ExecuteRequest {
                            id,
                            ..Default::default()
                        },
                        Some(&ctx),
                        None,
                        None,
                    )
                    .await?
                {
                    ExecuteOutcome::Done { .. } => Ok(()),
                    ExecuteOutcome::Failed { id, message, .. } => {
                        Err(attach_refusal(&payload, id, &message))
                    }
                    _ => Err(MegaError::Other(format!(
                        "ImportRepo attach for push_queue id {id} did not complete; retry the push"
                    ))),
                }
            }
        }
    }
}

/// Detach ImportRepo `repo_id` from `repo_path` through the write queue
/// (plan-20260923 ADR-FU-09 items 1 and 2) and return its cleanup id: the id
/// of the ledger row the detach wrote, or of the one an earlier detach of the
/// same repository wrote. `None` means there was nothing to detach and no
/// cleanup is pending. A repeat of a finished detach replays its row. Product
/// entries reach it only through `remove_import_repo`.
pub(crate) async fn detach_import_repo(
    storage: &Storage,
    git_object_cache: Arc<GitObjectCache>,
    repo_id: i64,
    repo_path: &str,
    requester: Option<String>,
) -> Result<Option<i64>, MegaError> {
    let path = crate::common::utils::canonicalize_mono_ref_path(repo_path)?;
    let payload = AttachPayload {
        repo_id,
        repo_path: path.clone(),
        commands: Vec::new(),
        op: AttachOp::Detach,
    };
    let old_id = storage
        .mono_storage()
        .get_main_ref("/")
        .await?
        .map(|r| r.ref_commit_hash)
        .unwrap_or_else(|| ZERO_ID.to_owned());
    let payload_json = serde_json::to_value(&payload)
        .map_err(|e| MegaError::Other(format!("detach payload encode: {e}")))?;
    // A `Done` row is a permanent replay key for its operation id, and a row
    // that never detached can carry it (a pre-FU-16 binary runs a detach row
    // as a delete-only attach). A replay therefore only counts once the
    // repository is gone; otherwise the detach is enqueued once more under a
    // salted id, as attach does for its replays.
    let mut operation_id = detach_operation_id(repo_id, &path);
    let mut replayed_live = false;
    let wait = loop {
        let wait = storage
            .push_queue_service
            .enqueue_and_wait(EnqueueRequest {
                kind: crate::callisto::sea_orm_active_enums::PushQueueKindEnum::Attach,
                operation_id: operation_id.clone(),
                path: path.clone(),
                old_id: old_id.clone(),
                new_id: ZERO_ID.to_owned(),
                requester: requester.clone(),
                payload: payload_json.clone(),
                ref_name: None,
                is_delete: false,
            })
            .await?;
        match wait {
            QueueWaitResult::Replayed { id, .. }
                if import_repo_is_live(storage, repo_id, &path).await? =>
            {
                if replayed_live {
                    return Err(MegaError::Other(format!(
                        "ImportRepo detach replayed push_queue id {id} but the repository is still registered; retry"
                    )));
                }
                replayed_live = true;
                operation_id =
                    detach_operation_id(repo_id, &format!("{path}#{}", uuid::Uuid::new_v4()));
            }
            wait => break wait,
        }
    };
    let id = match wait {
        QueueWaitResult::Replayed { id, .. } => {
            return resolve_cleanup_id(storage, id, repo_id, &path).await;
        }
        QueueWaitResult::Abandoned { id } => {
            return Err(MegaError::Other(format!(
                "ImportRepo detach wait abandoned for push_queue id {id}"
            )));
        }
        QueueWaitResult::Rejected { id, message } => {
            return Err(detach_refusal(&path, id, &message));
        }
        QueueWaitResult::Ready { id } => id,
    };
    let ctx = AttachExecContext {
        storage: storage.clone(),
        git_object_cache,
    };
    match storage
        .push_queue_service
        .execute_b3(
            ExecuteRequest {
                id,
                ..Default::default()
            },
            Some(&ctx),
            None,
            None,
        )
        .await?
    {
        ExecuteOutcome::Done { id, .. } => resolve_cleanup_id(storage, id, repo_id, &path).await,
        ExecuteOutcome::Failed { id, message, .. } => Err(detach_refusal(&path, id, &message)),
        _ => Err(MegaError::Other(format!(
            "ImportRepo detach for push_queue id {id} did not complete; retry"
        ))),
    }
}

/// Outcome of one cleanup request (plan-20260923 ADR-FU-10 item 5).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RemoveOutcome {
    /// The ledger row is `swept`, by this request or an earlier one.
    Removed { repo_id: i64, cleanup_id: i64 },
    /// Detached, but the sweep ran out of this request's budget: resend with
    /// `cleanup_id`. Without a live repository it names the lowest row still
    /// `detached` on the path.
    Pending { repo_id: i64, cleanup_id: i64 },
    /// New operation only: no live repository at the path and nothing pending.
    Absent,
}

/// ImportRepo cleanup entry (plan-20260923 ADR-FU-09 items 4, 6, 7; ADR-FU-10
/// items 3, 5). One request handles at most `CLEANUP_RESUME_BATCH` ledger
/// rows and runs at most `SWEEP_STATEMENT_BUDGET` delete statements. A
/// `continuation` names one ledger row to finish and never detaches a live
/// repository. Callers validate the path with `strict_import_repo_leaf_input`
/// and authorize the request before calling: this entry runs no leaf check and
/// performs every lookup itself (POST /api/v1/import-repo/remove, FU-20; the
/// operator CLI, FU-21).
pub(crate) async fn remove_import_repo(
    storage: &Storage,
    git_object_cache: Arc<GitObjectCache>,
    canonical_path: &str,
    requester: Option<String>,
    continuation: Option<i64>,
) -> Result<RemoveOutcome, MegaError> {
    let path = crate::common::utils::canonicalize_mono_ref_path(canonical_path)?;
    let actor = requester.clone().unwrap_or_else(|| "anonymous".to_owned());
    let git_db = storage.git_db_storage();
    let conn = git_db.get_connection();
    let mut budget = SWEEP_STATEMENT_BUDGET;

    if let Some(cleanup_id) = continuation {
        // Only the ledger is consulted: a re-import at the same path has a
        // new repo_id and is never touched.
        let row = match git_db.cleanup_by_id(cleanup_id, conn).await? {
            Some(row) if row.path == path => row,
            _ => {
                return Err(ImportRepoError::CleanupNotFound {
                    path,
                    cleanup_id: cleanup_id.to_string(),
                }
                .into());
            }
        };
        return Ok(
            match sweep_ledger_row(&git_db, &row, &actor, &mut budget).await? {
                RowSweep::Swept => RemoveOutcome::Removed {
                    repo_id: row.repo_id,
                    cleanup_id: row.id,
                },
                RowSweep::OverBudget => RemoveOutcome::Pending {
                    repo_id: row.repo_id,
                    cleanup_id: row.id,
                },
            },
        );
    }

    if let Some(live) = git_db.find_git_repo_exact_match(&path).await? {
        // Write-free pre-check: nothing is enqueued for a parent with
        // children. B3 re-checks under its own lock and stays the authority.
        if git_db
            .import_repo_has_children(live.id, &path, conn)
            .await?
        {
            return Err(ImportRepoError::HasChildren { path }.into());
        }
        if let Some(cleanup_id) =
            detach_import_repo(storage, git_object_cache, live.id, &path, requester).await?
        {
            let row = git_db
                .cleanup_by_id(cleanup_id, conn)
                .await?
                .ok_or_else(|| {
                    MegaError::Other(format!(
                        "cleanup ledger row {cleanup_id} missing after detach"
                    ))
                })?;
            let mut handled = 0;
            if row.state == CleanupState::Detached {
                handled = 1;
                if sweep_ledger_row(&git_db, &row, &actor, &mut budget).await?
                    == RowSweep::OverBudget
                {
                    return Ok(RemoveOutcome::Pending {
                        repo_id: row.repo_id,
                        cleanup_id: row.id,
                    });
                }
            }
            // The request's own row is swept; what is left of the budget goes
            // to older rows of the path, whose fate does not change the answer.
            if let Resume::Remaining(next) =
                resume_pending_for_path(&git_db, &path, &actor, &mut budget, handled).await?
            {
                tracing::info!(
                    path = %path,
                    cleanup_id = next.id,
                    "older ImportRepo cleanups remain; the next request resumes them"
                );
            }
            return Ok(RemoveOutcome::Removed {
                repo_id: row.repo_id,
                cleanup_id: row.id,
            });
        }
        // Nothing was detached (the repository was gone when B3 locked its
        // row, or the round replayed one that detached nothing): the ledger
        // decides below.
    }

    Ok(
        match resume_pending_for_path(&git_db, &path, &actor, &mut budget, 0).await? {
            Resume::AllSwept => RemoveOutcome::Absent,
            Resume::Remaining(row) => RemoveOutcome::Pending {
                repo_id: row.repo_id,
                cleanup_id: row.id,
            },
        },
    )
}

#[derive(Debug, PartialEq, Eq)]
enum RowSweep {
    Swept,
    OverBudget,
}

/// Sweep one ledger row within what is left of `budget`; on completion the
/// row turns `swept` together with its `phase: "swept"` audit row, in one
/// short transaction outside the write lock. The row counts are evidence
/// only: two requests sweeping the same row, or a crash between the deletes
/// and the progress write, can leave them under- or over-counted; the state
/// transition never depends on them.
async fn sweep_ledger_row(
    git_db: &GitDbStorage,
    row: &import_repo_cleanups::Model,
    actor: &str,
    budget: &mut u32,
) -> Result<RowSweep, MegaError> {
    if row.state == CleanupState::Swept {
        return Ok(RowSweep::Swept);
    }
    let conn = git_db.get_connection();
    let report = git_db
        .sweep_import_repo_objects(row.repo_id, *budget, conn)
        .await?;
    *budget = budget.saturating_sub(report.statements);
    let total = SweepCounts::from_json(row.rows_deleted.as_ref()).saturating_add(report.deleted);
    if !report.complete {
        // Another request may have finished this row meanwhile; a `pending`
        // answer must never name a swept row.
        if git_db
            .cleanup_by_id(row.id, conn)
            .await?
            .is_some_and(|now| now.state == CleanupState::Swept)
        {
            return Ok(RowSweep::Swept);
        }
        if report.statements > 0 {
            git_db
                .record_cleanup_progress(row.id, total.to_json(), conn)
                .await?;
        }
        return Ok(RowSweep::OverBudget);
    }
    let txn = conn.begin().await?;
    if git_db
        .mark_cleanup_swept(row.id, total.to_json(), &txn)
        .await?
    {
        AuditStorage::log_audit_in_txn(
            &txn,
            // Reserved actor: storage-only has no numeric user id.
            0,
            ActorTypeEnum::Human,
            AuditActionEnum::Delete,
            TargetTypeEnum::Repository,
            row.repo_id,
            Some(serde_json::json!({
                "kind": IMPORT_REPO_REMOVE_KIND,
                "cleanup_id": row.id,
                "path": row.path,
                "requester": actor,
                "phase": "swept",
                "rows_deleted": total.to_json(),
            })),
        )
        .await?;
    } else {
        tracing::debug!(
            cleanup_id = row.id,
            "cleanup already marked swept by another request"
        );
    }
    txn.commit().await?;
    Ok(RowSweep::Swept)
}

enum Resume {
    AllSwept,
    Remaining(import_repo_cleanups::Model),
}

/// Sweep the oldest `detached` ledger rows of `path`, at most
/// `CLEANUP_RESUME_BATCH - handled` of them, in index order. `Remaining`
/// names the lowest row still `detached` afterwards.
async fn resume_pending_for_path(
    git_db: &GitDbStorage,
    path: &str,
    actor: &str,
    budget: &mut u32,
    handled: usize,
) -> Result<Resume, MegaError> {
    let conn = git_db.get_connection();
    let room = (CLEANUP_RESUME_BATCH as usize).saturating_sub(handled);
    let page = git_db.pending_cleanups_by_path(path, conn).await?;
    for row in page.iter().take(room) {
        if sweep_ledger_row(git_db, row, actor, budget).await? == RowSweep::OverBudget {
            return Ok(Resume::Remaining(row.clone()));
        }
    }
    if page.len() > room {
        return Ok(Resume::Remaining(page[room].clone()));
    }
    if page.len() == CLEANUP_RESUME_BATCH as usize {
        // A full page proves nothing about the rest: one more bounded read.
        return Ok(
            match git_db
                .pending_cleanups_by_path(path, conn)
                .await?
                .into_iter()
                .next()
            {
                Some(next) => Resume::Remaining(next),
                None => Resume::AllSwept,
            },
        );
    }
    Ok(Resume::AllSwept)
}

/// The cleanup id behind a finished detach round `id`: its own ledger row, or
/// else the latest ledger row an earlier detach of `repo_id` at `path` wrote
/// (a `Done` row without a ledger row detached nothing: the repository was
/// already gone, or the row predates FU-16).
async fn resolve_cleanup_id(
    storage: &Storage,
    id: i64,
    repo_id: i64,
    path: &str,
) -> Result<Option<i64>, MegaError> {
    let git_db = storage.git_db_storage();
    let conn = git_db.get_connection();
    if git_db.cleanup_by_id(id, conn).await?.is_some() {
        return Ok(Some(id));
    }
    Ok(git_db
        .latest_cleanup_for(repo_id, path, conn)
        .await?
        .map(|row| row.id))
}

/// Whether `repo_id` is still registered at `path` (exact canonical lookup).
async fn import_repo_is_live(
    storage: &Storage,
    repo_id: i64,
    path: &str,
) -> Result<bool, MegaError> {
    Ok(storage
        .git_db_storage()
        .find_git_repo_exact_match(path)
        .await?
        .is_some_and(|row| row.id == repo_id))
}

/// Client text for a refused detach round: the typed `HAS_CHILDREN` error,
/// or a fixed sentence (the reason stays in the queue row).
fn detach_refusal(path: &str, id: i64, message: &str) -> MegaError {
    let children = ImportRepoError::HasChildren {
        path: path.to_owned(),
    };
    if children.to_string() == message {
        return children.into();
    }
    MegaError::Other(format!(
        "ImportRepo detach failed (push_queue id {id}); retry"
    ))
}

/// Integration-test hook (plan-20260923 FU-16): detach the ImportRepo at
/// `repo_path` through the write queue from a process other than the service,
/// using `config` for the service's database, Redis and object store. No
/// product entry calls it.
#[doc(hidden)]
pub async fn detach_for_integration_test(
    config: crate::config::Config,
    repo_path: &str,
) -> Result<Option<i64>, MegaError> {
    let config = Arc::new(config);
    let connection = crate::jupiter::redis::init_connection(&config.redis).await?;
    let db = crate::jupiter::storage::init::database_connection(&config.database).await?;
    let object_store =
        crate::jupiter::storage::object_storage::build_object_storage(&config.object_storage)
            .await?;
    let storage = Storage::new_with_connection(config, Arc::new(db), object_store).await?;
    let path = crate::common::utils::canonicalize_mono_ref_path(repo_path)?;
    let repo = storage
        .git_db_storage()
        .find_git_repo_exact_match(&path)
        .await?
        .ok_or_else(|| MegaError::Other(format!("no ImportRepo at {path:?}")))?;
    let cache = Arc::new(GitObjectCache {
        connection,
        prefix: "git-object-rkyv:v1".to_owned(),
    });
    detach_import_repo(&storage, cache, repo.id, &path, None).await
}

/// Client text for a refused attach round (plan-20260923 ADR-FU-08 item 5).
/// The queue carries the refusal as text, so return the typed
/// `ImportRepoError` whose text it is (the leaf path or one of this push's
/// branch commands). The materialization precheck keeps its I3 detail (it
/// names monorepo paths only). Anything else can carry storage internals, so
/// the client gets a fixed sentence; the reason stays in the queue row.
fn attach_refusal(payload: &AttachPayload, id: i64, message: &str) -> MegaError {
    let occupied = ImportRepoError::PathOccupied {
        path: payload.repo_path.clone(),
    };
    let removed = ImportRepoError::Removed {
        path: payload.repo_path.clone(),
    };
    let stale = payload.commands.iter().map(|c| ImportRepoError::StaleRef {
        ref_name: c.ref_name.clone(),
        expected: c.old_id.clone(),
    });
    if let Some(typed) = [occupied, removed]
        .into_iter()
        .chain(stale)
        .find(|candidate| candidate.to_string() == message)
    {
        return typed.into();
    }
    if let Some(detail) = message
        .strip_prefix("Other error: ")
        .filter(|detail| detail.starts_with("attach refused: ") && detail.ends_with(" (I3)"))
    {
        return MegaError::Other(format!("ImportRepo attach failed: {detail}"));
    }
    // The reason stays in `push_queue.error_message` and is not part of the
    // client-facing message, so log it: without it an operator (and the
    // acceptance run) has no way to see why the attach was refused.
    tracing::warn!(
        id,
        reason = message,
        "ImportRepo attach refused without a client-facing reason"
    );
    MegaError::Other(format!(
        "ImportRepo attach failed (push_queue id {id}); retry the push"
    ))
}

#[cfg(test)]
mod tests {
    use std::{
        path::PathBuf,
        sync::{Arc, Mutex},
    };

    use git_internal::internal::{
        metadata::{EntryMeta, MetaAttached},
        object::{
            ObjectTrait,
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use sea_orm::{
        ColumnTrait, EntityTrait, IntoActiveModel, PaginatorTrait, QueryFilter, TransactionTrait,
    };

    // --- FIX-MTR-17: ImportRepo conversion is kind-explicit ---

    /// A `git_tree::Model` row whose body carries one blob entry of `kind`'s
    /// width, plus the id the configured algorithm must produce.
    fn tree_row(
        kind: git_internal::hash::HashKind,
        name: &str,
    ) -> (
        crate::callisto::git_tree::Model,
        git_internal::hash::ObjectHash,
    ) {
        let blob = Blob::from_content_with_kind(kind, "import payload").expect("blob");
        let item = TreeItem::new(TreeItemMode::Blob, blob.id, name.to_string());
        let tree = Tree::from_tree_items_with_kind(kind, vec![item]).expect("tree");
        let row = crate::callisto::git_tree::Model {
            id: 0,
            repo_id: 0,
            tree_id: tree.id.to_string(),
            sub_trees: tree.to_data().expect("tree body"),
            size: 0,
            created_at: chrono::Utc::now().naive_utc(),
            pack_id: String::new(),
            pack_offset: 0,
        };
        (row, tree.id)
    }

    #[test]
    fn import_hash_tree_conversion_matches_each_algorithm() {
        use git_internal::hash::{HashKind, get_hash_kind, set_hash_kind_for_test};

        let _tls = set_hash_kind_for_test(HashKind::Sha1);
        for kind in [HashKind::Sha1, HashKind::Sha256, HashKind::Blake3] {
            let (row, expected) = tree_row(kind, "lib");
            let tree =
                crate::jupiter::utils::converter::tree_from_git_model_with_kind(row.clone(), kind)
                    .expect("kind-explicit tree conversion");
            assert_eq!(tree.id, expected, "FIX17_AC1 tree id for {kind:?}");
            assert_eq!(tree.id.kind(), kind);
            assert_eq!(get_hash_kind(), HashKind::Sha1, "FIX17_AC7 tls unchanged");
        }
    }

    #[test]
    fn import_hash_tree_conversion_recomputes_the_canonical_digest() {
        use git_internal::{
            hash::{HashKind, ObjectHash},
            internal::object::types::ObjectType,
        };

        for kind in [HashKind::Sha1, HashKind::Sha256, HashKind::Blake3] {
            let (row, _) = tree_row(kind, "lib");
            let body = row.sub_trees.clone();
            let tree =
                crate::jupiter::utils::converter::tree_from_git_model_with_kind(row.clone(), kind)
                    .expect("kind-explicit tree conversion");
            // The converted id must be the configured algorithm's digest of the
            // canonical body, not merely the id the fixture stored.
            let independent =
                ObjectHash::from_type_and_data_for_kind(kind, ObjectType::Tree, &body)
                    .expect("independent tree digest");
            assert_eq!(tree.id, independent, "FIX17_AC1_RECOMPUTE {kind:?}");
        }
    }

    #[test]
    fn import_hash_invalid_commit_and_tag_metadata_are_rejected() {
        use git_internal::hash::HashKind;

        // A SHA-1 width commit id cannot parse as SHA-256.
        let commit_row = crate::callisto::git_commit::Model {
            id: 0,
            repo_id: 0,
            commit_id: "0".repeat(40),
            tree: "0".repeat(64),
            parents_id: serde_json::json!([]),
            author: Some("author a <a@example.invalid> 1 +0000".into()),
            committer: Some("committer c <c@example.invalid> 1 +0000".into()),
            content: Some("msg".into()),
            created_at: chrono::Utc::now().naive_utc(),
            pack_id: String::new(),
            pack_offset: 0,
        };
        assert!(
            crate::jupiter::utils::converter::commit_from_git_model_with_kind(
                commit_row,
                HashKind::Sha256
            )
            .is_err(),
            "FIX17_AC2 commit metadata must be rejected"
        );

        let tag_row = crate::callisto::git_tag::Model {
            id: 0,
            repo_id: 0,
            tag_id: "0".repeat(40),
            object_id: "0".repeat(64),
            object_type: "commit".into(),
            tag_name: "v1".into(),
            tagger: "tagger t <t@example.invalid> 1 +0000".into(),
            message: "tag".into(),
            created_at: chrono::Utc::now().naive_utc(),
            pack_id: String::new(),
            pack_offset: 0,
        };
        assert!(
            crate::jupiter::utils::converter::tag_from_git_model_with_kind(
                tag_row,
                HashKind::Sha256
            )
            .is_err(),
            "FIX17_AC2 tag metadata must be rejected"
        );
    }

    #[test]
    fn import_hash_invalid_tree_metadata_is_rejected() {
        use git_internal::hash::HashKind;

        let (mut row, _) = tree_row(HashKind::Sha256, "lib");
        // A SHA-1 width body cannot parse as a SHA-256 tree.
        let mut body = b"100644 lib\x00".to_vec();
        body.extend(std::iter::repeat_n(0u8, 20));
        row.sub_trees = body;
        assert!(
            crate::jupiter::utils::converter::tree_from_git_model_with_kind(row, HashKind::Sha256)
                .is_err(),
            "FIX17_AC2 invalid tree metadata must be rejected"
        );
    }

    use super::{
        ImportRepo, RemoveOutcome, RowSweep, SWEEP_STATEMENT_BUDGET, collect_git_blob_filepaths,
        detach_import_repo, remove_import_repo, sweep_ledger_row,
    };
    use crate::{
        callisto::{
            git_blob, git_tree, import_refs, push_queue, queue_control,
            sea_orm_active_enums::{PushQueueKindEnum, RefTypeEnum},
        },
        ceres::{
            api_service::cache::GitObjectCache,
            pack::RepoHandler,
            protocol::{
                import_refs::{CommandType, RefCommand, Refs},
                repo::Repo,
            },
        },
        common::{
            errors::{ImportRepoError, MegaError},
            utils::{ZERO_ID, generate_id},
        },
        config::{MonoObjectFormat, RedisConfig, testing::isolated_config},
        jupiter::{
            migration::apply_migrations,
            redis::init_connection,
            service::{
                git_service::GitService,
                import_service::ImportService,
                mono_service::MonoService,
                push_queue_service::{
                    AttachCommand, AttachExecContext, AttachOp, AttachPayload, EnqueueRequest,
                    ExecuteOutcome, ExecuteRequest, QueueWaitResult, attach_operation_id,
                    normalize_attach_commands,
                },
            },
            storage::{
                Storage,
                base_storage::{BaseStorage, StorageConnector},
                git_db_storage::GitDbStorage,
                object_storage::mock_object_storage,
                push_queue_storage::EnqueueOutcome,
            },
            tests::{test_db_connection, test_storage, test_storage_with_config},
            utils::converter::{FromGitModel, FromMegaModel},
        },
    };

    #[test]
    fn legacy_view_db_error_has_stable_public_reason() {
        let private = MegaError::Db(sea_orm::DbErr::Custom("private-db-canary".to_owned()));
        let public = ImportRepo::legacy_view_error(private);
        assert!(matches!(
            &public,
            MegaError::Traces(crate::common::errors::TracesError::QueryTimeout)
        ));
        assert_eq!(public.to_string(), "query_timeout");
    }

    #[tokio::test]
    async fn native_empty_ref_advertise_import_hash_kinds_and_legacy_fallback() {
        for (format, width) in [
            (MonoObjectFormat::Sha1, 40),
            (MonoObjectFormat::Sha256, 64),
            (MonoObjectFormat::Blake3, 64),
        ] {
            let temp = tempfile::tempdir().expect("fixture directory");
            let mut config = isolated_config(temp.path().join("config"));
            config.monorepo.object_format = format;
            let storage = test_storage_with_config(temp.path(), config).await;
            let repo = ImportRepo {
                storage,
                repo: Repo::new(PathBuf::from("/third-party/fix24.git"), false)
                    .expect("import repository"),
                command_list: Mutex::new(Vec::new()),
                git_object_cache: disabled_cache().await,
                receive_pack_extra_timings_ms: Mutex::new(Vec::new()),
            };
            let (head, refs) = repo.code_head(Vec::new(), false).expect("empty code HEAD");
            assert_eq!(head, "0".repeat(width));
            assert!(refs.is_empty());

            let main = Refs {
                id: 1,
                ref_name: "refs/heads/main".to_owned(),
                ref_hash: "a".repeat(width),
                default_branch: false,
            };
            let topic = Refs {
                id: 2,
                ref_name: "refs/heads/topic".to_owned(),
                ref_hash: "b".repeat(width),
                default_branch: false,
            };
            let (head, refs) = repo
                .code_head(vec![topic.clone(), main.clone()], true)
                .expect("legacy branch fallback");
            assert_eq!(head, main.ref_hash);
            assert_eq!(refs.len(), 2);
            assert_eq!(refs[0].ref_name, topic.ref_name);
            assert_eq!(refs[0].ref_hash, topic.ref_hash);
            assert_eq!(refs[1].ref_name, main.ref_name);
            assert_eq!(refs[1].ref_hash, main.ref_hash);
        }
    }

    async fn wired_storage_with_monorepo(temp: &tempfile::TempDir) -> Storage {
        let mut storage = test_storage(temp.path()).await;
        let git_service = GitService {
            obj_storage: mock_object_storage(),
        };
        storage.git_service = git_service.clone();
        storage.mono_service = MonoService {
            mono_storage: storage.mono_storage(),
            git_service: git_service.clone(),
        };
        storage.import_service = ImportService {
            git_db_storage: storage.git_db_storage(),
            git_service,
        };
        storage
            .mono_service
            .init_monorepo(&storage.config().monorepo)
            .await
            .unwrap();
        storage
    }

    async fn seed_import_repo_with_main_tip(
        storage: &Storage,
        path: &str,
    ) -> (Repo, Commit, RefCommand) {
        seed_import_repo_with_tip_message(storage, path, "\nimport commit").await
    }

    async fn seed_import_repo_with_tip_message(
        storage: &Storage,
        path: &str,
        message: &str,
    ) -> (Repo, Commit, RefCommand) {
        let repo = Repo::new(PathBuf::from(path), false).unwrap();
        let repo_id = repo.repo_id;
        let readme = Blob::from_content("hello from import repo");
        let tree = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Blob,
            id: readme.id,
            name: "README.md".to_string(),
        }])
        .unwrap();
        let commit = Commit::from_tree_id(tree.id, vec![], message);
        storage
            .git_db_storage()
            .register_import_repo(repo.clone().into())
            .await
            .unwrap();
        storage
            .import_service
            .save_entry(
                repo_id,
                &repo.repo_path,
                vec![
                    MetaAttached {
                        inner: readme.into(),
                        meta: EntryMeta::new(),
                    },
                    MetaAttached {
                        inner: tree.into(),
                        meta: EntryMeta::new(),
                    },
                    MetaAttached {
                        inner: commit.clone().into(),
                        meta: EntryMeta::new(),
                    },
                ],
            )
            .await
            .unwrap();
        let mut command = RefCommand::new(
            ZERO_ID.to_string(),
            commit.id.to_string(),
            "refs/heads/main".to_string(),
        );
        // Mirror receive-pack: first branch becomes the default (smart.rs).
        command.default_branch = true;
        (repo, commit, command)
    }

    async fn disabled_cache() -> Arc<GitObjectCache> {
        let redis_url = std::env::var("MEGA_REDIS__URL")
            .unwrap_or_else(|_| "redis://127.0.0.1:16379".to_string());
        let connection = init_connection(&RedisConfig { url: redis_url })
            .await
            .expect("redis connection");
        Arc::new(GitObjectCache {
            connection,
            prefix: "disabled".to_string(),
        })
    }

    #[test]
    pub fn test_recurse_tree() {
        let path = PathBuf::from("/third-party/crates/tokio/tokio-console");
        let ancestors: Vec<_> = path.ancestors().collect();
        for path in ancestors.into_iter() {
            println!("{path:?}");
        }
    }

    #[tokio::test]
    async fn collect_and_batch_update_nested_crate_tree() {
        let dir = tempfile::TempDir::new().unwrap();
        let storage = test_storage(dir.path()).await;
        let stg = storage.git_db_storage();
        let repo_id = 11i64;

        let cargo = Blob::from_content("[package]\nname = \"demo\"\n");
        let lib = Blob::from_content("pub fn f() {}\n");
        let src_tree = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Blob,
            id: lib.id,
            name: "lib.rs".into(),
        }])
        .unwrap();
        let root_tree = Tree::from_tree_items(vec![
            TreeItem {
                mode: TreeItemMode::Blob,
                id: cargo.id,
                name: "Cargo.toml".into(),
            },
            TreeItem {
                mode: TreeItemMode::Tree,
                id: src_tree.id,
                name: "src".into(),
            },
        ])
        .unwrap();

        let now = chrono::Utc::now().naive_utc();
        git_blob::Entity::insert_many([
            git_blob::Model {
                id: generate_id(),
                repo_id,
                blob_id: cargo.id.to_string(),
                name: None,
                size: 0,
                created_at: now,
                pack_id: String::new(),
                file_path: String::new(),
                pack_offset: 0,
                is_delta_in_pack: false,
            }
            .into_active_model(),
            git_blob::Model {
                id: generate_id(),
                repo_id,
                blob_id: lib.id.to_string(),
                name: None,
                size: 0,
                created_at: now,
                pack_id: String::new(),
                file_path: String::new(),
                pack_offset: 0,
                is_delta_in_pack: false,
            }
            .into_active_model(),
        ])
        .exec(stg.get_connection())
        .await
        .unwrap();

        git_tree::Entity::insert_many([
            git_tree::Model {
                id: generate_id(),
                repo_id,
                tree_id: src_tree.id.to_string(),
                sub_trees: src_tree.to_data().unwrap(),
                size: 0,
                created_at: now,
                pack_id: String::new(),
                pack_offset: 0,
            }
            .into_active_model(),
            git_tree::Model {
                id: generate_id(),
                repo_id,
                tree_id: root_tree.id.to_string(),
                sub_trees: root_tree.to_data().unwrap(),
                size: 0,
                created_at: now,
                pack_id: String::new(),
                pack_offset: 0,
            }
            .into_active_model(),
        ])
        .exec(stg.get_connection())
        .await
        .unwrap();

        let loaded_root = Tree::from_git_model(
            stg.get_tree_by_hash(repo_id, &root_tree.id.to_string())
                .await
                .unwrap()
                .unwrap(),
        );
        let mut pairs = collect_git_blob_filepaths(
            stg.clone(),
            repo_id,
            loaded_root,
            PathBuf::new(),
            git_internal::hash::HashKind::Sha1,
        )
        .await
        .unwrap();
        pairs.sort_by(|a, b| a.1.cmp(&b.1));
        assert_eq!(
            pairs,
            vec![
                (cargo.id.to_string(), "Cargo.toml".into()),
                (lib.id.to_string(), "src/lib.rs".into()),
            ]
        );

        stg.update_git_blob_filepaths(repo_id, pairs).await.unwrap();

        let cargo_row = git_blob::Entity::find()
            .filter(git_blob::Column::RepoId.eq(repo_id))
            .filter(git_blob::Column::BlobId.eq(cargo.id.to_string()))
            .one(stg.get_connection())
            .await
            .unwrap()
            .unwrap();
        let lib_row = git_blob::Entity::find()
            .filter(git_blob::Column::RepoId.eq(repo_id))
            .filter(git_blob::Column::BlobId.eq(lib.id.to_string()))
            .one(stg.get_connection())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(cargo_row.file_path, "Cargo.toml");
        assert_eq!(lib_row.file_path, "src/lib.rs");
    }

    #[tokio::test]
    pub async fn delete_only_branch_ref_persistence_removes_ref_row() {
        let dir = tempfile::TempDir::new().unwrap();
        let db = test_db_connection(dir.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let db = Arc::new(db);
        let base = BaseStorage::new(db.clone());
        let git_db = GitDbStorage { base: base.clone() };
        let repo_id = 1i64;

        let seed = import_refs::Model {
            id: 1,
            repo_id,
            ref_name: String::from("refs/heads/main"),
            ref_git_id: String::from("27dd8d4cf39f3868c6eee38b601bc9e9939304f5"),
            ref_type: RefTypeEnum::Branch,
            default_branch: true,
            created_at: chrono::Utc::now().naive_utc(),
            updated_at: chrono::Utc::now().naive_utc(),
        };
        git_db.save_ref(repo_id, seed).await.unwrap();
        assert_eq!(git_db.get_ref(repo_id).await.unwrap().len(), 1);

        let txn = db.begin().await.unwrap();
        git_db
            .remove_ref_in_txn(repo_id, "refs/heads/main", &txn)
            .await
            .unwrap();
        txn.commit().await.unwrap();

        assert!(git_db.get_ref(repo_id).await.unwrap().is_empty());
    }

    /// A delete-only batch goes through MonoWriteQueue like any other branch
    /// batch (GC-FU-03) and never moves the monorepo root.
    #[tokio::test]
    async fn fu13_delete_only_applies_through_queue() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, _commit, create_cmd) =
            seed_import_repo_with_main_tip(&storage, "/third-party/delonly").await;
        let repo_id = repo.repo_id;
        storage
            .git_db_storage()
            .save_ref(repo_id, create_cmd.clone().into())
            .await
            .unwrap();

        let mut delete_cmd = create_cmd.clone();
        delete_cmd.command_type = CommandType::Delete;
        delete_cmd.old_id = create_cmd.new_id.clone();
        delete_cmd.new_id = ZERO_ID.to_string();

        let root_before = storage
            .mono_storage()
            .get_main_ref("/")
            .await
            .unwrap()
            .unwrap();
        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo,
            command_list: Mutex::new(vec![delete_cmd]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };
        import_repo.attach_to_monorepo_parent().await.unwrap();

        assert!(
            storage
                .git_db_storage()
                .get_ref(repo_id)
                .await
                .unwrap()
                .is_empty(),
            "delete-only attach must remove the import ref"
        );
        let rows = push_queue::Entity::find()
            .all(storage.git_db_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(rows.len(), 1, "delete-only attach is one queue round");
        assert_eq!(
            rows[0].status,
            crate::callisto::sea_orm_active_enums::PushQueueStatusEnum::Done
        );
        let root_after = storage
            .mono_storage()
            .get_main_ref("/")
            .await
            .unwrap()
            .unwrap();
        assert_eq!(root_after.ref_commit_hash, root_before.ref_commit_hash);
        assert_eq!(root_after.ref_tree_hash, root_before.ref_tree_hash);
    }

    /// Read-timeout behaviour. `code_refs` is wrapped in `LEGACY_VIEW_TIMEOUT`; a
    /// read that cannot complete must surface as the typed `QueryTimeout` (HTTP
    /// 503) rather than hanging or returning a partial view. The block is created
    /// by taking an exclusive lock on `import_refs` from a second connection to the
    /// same test database.
    #[tokio::test]
    async fn blocked_ref_read_times_out_with_a_typed_error() {
        use sea_orm::{ConnectionTrait, TransactionTrait};

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, _commit, _create) =
            seed_import_repo_with_main_tip(&storage, "/proj/timeout").await;
        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo,
            command_list: Mutex::new(vec![]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };

        // Take the lock from the fixture's own pool: opening a second pool in a
        // test contends with the per-test connection budget.
        let blocker = storage.git_db_storage().get_connection().clone();
        let txn = blocker.begin().await.expect("blocker transaction");
        txn.execute_unprepared("LOCK TABLE import_refs IN ACCESS EXCLUSIVE MODE")
            .await
            .expect("exclusive lock");

        let started = std::time::Instant::now();
        // `refs_with_head_hash` is the path that maps storage errors to the typed
        // traces error; calling `code_refs` directly would surface a raw Db error.
        let error = match import_repo.refs_with_head_hash().await {
            Ok(_) => panic!("a blocked read must not produce a view"),
            Err(error) => error,
        };
        let waited = started.elapsed();
        txn.rollback().await.expect("release lock");

        assert!(
            matches!(
                error,
                MegaError::Traces(crate::common::errors::TracesError::QueryTimeout)
            ),
            "a blocked ref read must surface as QueryTimeout (HTTP 503), got: {error}"
        );
        assert!(
            waited >= std::time::Duration::from_secs(4),
            "the timeout must actually be waited out, measured {waited:?}"
        );
    }

    /// The ref fingerprint is what the planner compares before and after it reads.
    /// It must ignore ordering, stay stable while refs do not move, and change on
    /// any retarget, addition or deletion - otherwise the race guard could not
    /// fire at all.
    #[tokio::test]
    async fn ref_fingerprint_tracks_every_ref_change() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, _commit, _create) =
            seed_import_repo_with_main_tip(&storage, "/proj/fingerprint").await;
        let repo_id = repo.repo_id;
        let git_db = storage.git_db_storage();

        let first = ImportRepo::ref_fingerprint(&git_db, repo_id)
            .await
            .expect("fingerprint");
        let second = ImportRepo::ref_fingerprint(&git_db, repo_id)
            .await
            .expect("fingerprint");
        assert_eq!(
            first, second,
            "an unchanged ref view must fingerprint equally"
        );

        let added = RefCommand::new(
            ZERO_ID.to_string(),
            "c".repeat(40),
            "refs/heads/fingerprint-probe".to_owned(),
        );
        git_db
            .save_ref(repo_id, added.into())
            .await
            .expect("add ref");
        let after_add = ImportRepo::ref_fingerprint(&git_db, repo_id)
            .await
            .expect("fingerprint");
        assert_ne!(first, after_add, "adding a ref must change the fingerprint");

        git_db
            .update_ref(repo_id, "refs/heads/fingerprint-probe", &"d".repeat(40))
            .await
            .expect("retarget ref");
        let after_move = ImportRepo::ref_fingerprint(&git_db, repo_id)
            .await
            .expect("fingerprint");
        assert_ne!(
            after_add, after_move,
            "retargeting a ref must change the fingerprint"
        );
    }

    /// Capacity boundary. `code_refs` only enforces the ref budget on the legacy
    /// view: without a legacy traces ref it returns the code refs directly, so an
    /// over-budget repository still serves. With the legacy ref present the view
    /// must fail with a typed `ResponseBudget` (HTTP 413) rather than truncate.
    #[tokio::test]
    async fn ref_capacity_budget_applies_to_the_legacy_view() {
        async fn over_budget_repo(path: &str, legacy: bool) -> (tempfile::TempDir, ImportRepo) {
            let temp = tempfile::tempdir().unwrap();
            let storage = wired_storage_with_monorepo(&temp).await;
            let (repo, _commit, _create) = seed_import_repo_with_main_tip(&storage, path).await;
            let git_db = storage.git_db_storage();
            if legacy {
                let command = RefCommand::new(
                    ZERO_ID.to_string(),
                    "b".repeat(40),
                    super::LEGACY_TRACES_REF.to_owned(),
                );
                git_db
                    .save_ref(repo.repo_id, command.into())
                    .await
                    .expect("legacy ref insert");
            }
            for index in 0..(super::LEGACY_VIEW_MAX_REFS + 2) {
                let command = RefCommand::new(
                    ZERO_ID.to_string(),
                    "a".repeat(40),
                    format!("refs/heads/bulk{index}"),
                );
                git_db
                    .save_ref(repo.repo_id, command.into())
                    .await
                    .expect("bulk ref insert");
            }
            let import_repo = ImportRepo {
                storage: storage.clone(),
                repo,
                command_list: Mutex::new(vec![]),
                git_object_cache: disabled_cache().await,
                receive_pack_extra_timings_ms: Mutex::new(vec![]),
            };
            (temp, import_repo)
        }

        let (_temp, legacy) = over_budget_repo("/proj/capacity-legacy", true).await;
        let error = match legacy.code_refs().await {
            Ok(_) => panic!("the legacy view must fail once over budget"),
            Err(error) => error,
        };
        assert!(
            matches!(
                error,
                MegaError::Traces(crate::common::errors::TracesError::ResponseBudget)
            ),
            "over-budget legacy view must surface as ResponseBudget (HTTP 413)"
        );

        // Control: without the legacy ref the code view still serves, which is the
        // behaviour the card requires for a no-legacy repository.
        let (_temp, plain) = over_budget_repo("/proj/capacity-plain", false).await;
        let view = plain
            .code_refs()
            .await
            .expect("a no-legacy repository must still serve the code view");
        assert!(view.refs.len() > super::LEGACY_VIEW_MAX_REFS);
    }

    #[test]
    fn empty_code_pack_uses_the_configured_hash_and_is_accepted_by_git() {
        use git_internal::hash::HashKind;

        for (kind, format) in [(HashKind::Sha1, "sha1"), (HashKind::Sha256, "sha256")] {
            let temp = tempfile::tempdir().unwrap();
            let initialized = std::process::Command::new("git")
                .args(["init", "--bare", &format!("--object-format={format}")])
                .arg(temp.path())
                .output()
                .unwrap();
            assert!(initialized.status.success());
            let pack = ImportRepo::empty_code_pack(kind);
            assert_eq!(&pack[..12], b"PACK\0\0\0\x02\0\0\0\0");
            assert_eq!(pack.len(), 12 + kind.size());
            let path = temp.path().join("objects/pack/empty.pack");
            std::fs::write(&path, pack).unwrap();
            let indexed = std::process::Command::new("git")
                .arg("--git-dir")
                .arg(temp.path())
                .arg("index-pack")
                .arg(&path)
                .output()
                .unwrap();
            assert!(
                indexed.status.success(),
                "Git rejected {format} empty PACK: {}",
                String::from_utf8_lossy(&indexed.stderr)
            );
        }
        let pack = ImportRepo::empty_code_pack(HashKind::Blake3);
        assert_eq!(pack.len(), 44);
        assert_eq!(&pack[12..], blake3::hash(&pack[..12]).as_bytes());
    }

    #[tokio::test]
    async fn incremental_pack_with_no_missing_objects_emits_empty_pack() {
        use futures::StreamExt;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, commit, create_cmd) =
            seed_import_repo_with_main_tip(&storage, "/third-party/mtr13-empty-pack").await;
        storage
            .git_db_storage()
            .save_ref(repo.repo_id, create_cmd.into())
            .await
            .unwrap();
        let import_repo = ImportRepo {
            storage,
            repo,
            command_list: Mutex::new(vec![]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };
        let tip = commit.id.to_string();
        let stream = import_repo
            .incremental_pack(vec![tip.clone()], vec![tip])
            .await
            .expect("an authorized, already-present tip must produce a pack");
        let pack: Vec<u8> = stream
            .collect::<Vec<_>>()
            .await
            .into_iter()
            .flatten()
            .collect();
        assert!(
            pack.starts_with(b"PACK"),
            "the empty object set still needs a PACK"
        );
        assert_eq!(&pack[4..12], &[0, 0, 0, 2, 0, 0, 0, 0]);
        assert_eq!(pack.len(), 32, "empty SHA-1 pack includes its checksum");
        let bare = temp.path().join("empty-pack.git");
        assert!(
            std::process::Command::new("git")
                .args(["init", "--bare", "--object-format=sha1"])
                .arg(&bare)
                .output()
                .unwrap()
                .status
                .success()
        );
        let pack_path = bare.join("objects/pack/empty.pack");
        std::fs::write(&pack_path, pack).unwrap();
        let indexed = std::process::Command::new("git")
            .arg("--git-dir")
            .arg(&bare)
            .arg("index-pack")
            .arg(&pack_path)
            .output()
            .unwrap();
        assert!(
            indexed.status.success(),
            "Git rejected the empty pack: {}",
            String::from_utf8_lossy(&indexed.stderr)
        );
    }

    /// Same-barrier race and non-scan unit control for `build_code_pack`.
    ///
    /// Both the positive control (refs unchanged while parked at `git_tree`) and
    /// the negative race control (refs mutated while parked at the exact same
    /// `LOCK TABLE git_tree IN ACCESS EXCLUSIVE MODE` barrier) are exercised,
    /// along with a no-legacy >4,096 unreferenced `git_tag` non-scan control.
    #[tokio::test]
    async fn ref_change_between_authorization_and_pack_is_rejected_and_unchanged_succeeds() {
        use futures::StreamExt;
        use sea_orm::{ConnectionTrait, TransactionTrait};

        use crate::{
            ceres::pack::FetchPackOptions,
            jupiter::storage::git_db_storage::import_fence_support::blocked_by_me,
        };

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, commit, create_cmd) =
            seed_import_repo_with_main_tip(&storage, "/third-party/mtr13-race-unit").await;
        let repo_id = repo.repo_id;
        let tip = commit.id.to_string();
        let git_db = storage.git_db_storage();
        git_db.save_ref(repo_id, create_cmd.into()).await.unwrap();

        // Seed >4,096 unreferenced git_tag rows in this no-legacy repository to
        // verify `build_code_pack` resolves tags by hash (`get_tags_by_hashes`)
        // instead of scanning all repository tags.
        let conn = git_db.get_connection().clone();
        let tag_base = generate_id();
        conn.execute_unprepared(&format!(
            "INSERT INTO git_tag (id, repo_id, tag_id, object_id, object_type, tag_name, tagger, message, created_at, pack_id, pack_offset) \
             SELECT {tag_base} + g, {repo_id}, 'e' || lpad(g::text, 39, '0'), '{tip}', 'commit', 'orphan-' || g::text, \
                    'tagger t <t@example.invalid> 1 +0000', 'orphan tag', now(), '', 0 \
             FROM generate_series(1, 4100) g"
        ))
        .await
        .unwrap();

        let import_repo = Arc::new(ImportRepo {
            storage: storage.clone(),
            repo: repo.clone(),
            command_list: Mutex::new(vec![]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        });

        // 1. Positive control: park `build_code_pack` at `LOCK TABLE git_tree`
        // after initial ref snapshot + authorization, leave `import_refs`
        // untouched, release the barrier, and verify a valid PACK is returned.
        let holder = conn.begin().await.unwrap();
        holder
            .execute_unprepared("LOCK TABLE git_tree IN ACCESS EXCLUSIVE MODE")
            .await
            .unwrap();
        let ok_repo = import_repo.clone();
        let ok_tip = tip.clone();
        let ok_task = tokio::spawn(async move {
            ok_repo
                .build_code_pack(vec![ok_tip], Vec::new(), FetchPackOptions::default())
                .await
        });
        assert!(
            blocked_by_me(&holder, false).await,
            "positive control must park at the git_tree read barrier"
        );
        holder.rollback().await.unwrap();
        let (stream, shallow) = ok_task
            .await
            .unwrap()
            .expect("unchanged ref view at the same barrier must succeed");
        assert!(shallow.is_empty());
        let chunks: Vec<Vec<u8>> = stream.collect().await;
        let pack_bytes: Vec<u8> = chunks.into_iter().flatten().collect();
        assert!(
            pack_bytes.starts_with(b"PACK"),
            "positive control must emit a valid PACK header"
        );

        // 2. Negative control: park `build_code_pack` at the exact same
        // `LOCK TABLE git_tree` barrier, mutate `import_refs` while parked,
        // release the barrier, and verify the pack is rejected.
        let holder = conn.begin().await.unwrap();
        holder
            .execute_unprepared("LOCK TABLE git_tree IN ACCESS EXCLUSIVE MODE")
            .await
            .unwrap();
        let race_repo = import_repo.clone();
        let race_tip = tip.clone();
        let race_task = tokio::spawn(async move {
            race_repo
                .build_code_pack(vec![race_tip], Vec::new(), FetchPackOptions::default())
                .await
        });
        assert!(
            blocked_by_me(&holder, false).await,
            "race control must park at the exact same git_tree read barrier"
        );
        let concurrent_ref = RefCommand::new(
            ZERO_ID.to_string(),
            tip.clone(),
            "refs/heads/concurrent-move".to_owned(),
        );
        git_db
            .save_ref(repo_id, concurrent_ref.into())
            .await
            .unwrap();
        holder.rollback().await.unwrap();
        let race_err = match race_task.await.unwrap() {
            Ok(_) => panic!("ref mutation between authorization and pack must be rejected"),
            Err(err) => err,
        };
        assert!(
            race_err
                .to_string()
                .contains("refs changed while building the pack"),
            "unexpected race error: {race_err}"
        );
    }

    /// FU-12: an ImportRepo whose tag `refs/tags/v1` points at `"1" * 40`.
    async fn fu12_tag_repo(path: &str) -> (tempfile::TempDir, Storage, ImportRepo) {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, _commit, _create) = seed_import_repo_with_main_tip(&storage, path).await;
        let mut tag = RefCommand::new(ZERO_ID.to_string(), "1".repeat(40), "refs/tags/v1".into());
        tag.ref_type = RefTypeEnum::Tag;
        storage
            .git_db_storage()
            .save_ref(repo.repo_id, tag.into())
            .await
            .unwrap();
        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo,
            command_list: Mutex::new(vec![]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };
        (temp, storage, import_repo)
    }

    fn fu12_tag_cmd(
        name: &str,
        command_type: CommandType,
        old_id: &str,
        new_id: &str,
    ) -> RefCommand {
        let mut cmd = RefCommand::new(old_id.to_owned(), new_id.to_owned(), name.to_owned());
        cmd.ref_type = RefTypeEnum::Tag;
        cmd.command_type = command_type;
        cmd
    }

    async fn fu12_tag_id(storage: &Storage, repo_id: i64, name: &str) -> Option<String> {
        storage
            .git_db_storage()
            .get_ref(repo_id)
            .await
            .unwrap()
            .into_iter()
            .find(|r| r.ref_name == name)
            .map(|r| r.ref_git_id)
    }

    #[tokio::test]
    async fn fu12_tag_update_stale() {
        let (_temp, storage, repo) = fu12_tag_repo("/third-party/fu12-tag-update").await;
        let stale = fu12_tag_cmd(
            "refs/tags/v1",
            CommandType::Update,
            &"2".repeat(40),
            &"3".repeat(40),
        );
        let err = repo
            .update_refs(&stale)
            .await
            .expect_err("stale tag update");
        assert!(
            err.to_string().starts_with(
                "IMPORT_REPO_STALE_REF: \"refs/tags/v1\" changed since it was advertised"
            ),
            "{err}"
        );
        let id = repo.repo.repo_id;
        assert_eq!(
            fu12_tag_id(&storage, id, "refs/tags/v1").await,
            Some("1".repeat(40))
        );
        // The matching update applies.
        let ok = fu12_tag_cmd(
            "refs/tags/v1",
            CommandType::Update,
            &"1".repeat(40),
            &"3".repeat(40),
        );
        repo.update_refs(&ok).await.expect("matching tag update");
        assert_eq!(
            fu12_tag_id(&storage, id, "refs/tags/v1").await,
            Some("3".repeat(40))
        );
    }

    #[tokio::test]
    async fn fu12_tag_create_existing() {
        let (_temp, storage, repo) = fu12_tag_repo("/third-party/fu12-tag-create").await;
        let existing = fu12_tag_cmd(
            "refs/tags/v1",
            CommandType::Create,
            ZERO_ID,
            &"3".repeat(40),
        );
        let err = repo
            .update_refs(&existing)
            .await
            .expect_err("tag already exists");
        assert!(
            err.to_string()
                .starts_with("IMPORT_REPO_STALE_REF: \"refs/tags/v1\" already exists"),
            "{err}"
        );
        let id = repo.repo.repo_id;
        assert_eq!(
            fu12_tag_id(&storage, id, "refs/tags/v1").await,
            Some("1".repeat(40))
        );
        // A new tag name is created.
        let fresh = fu12_tag_cmd(
            "refs/tags/v2",
            CommandType::Create,
            ZERO_ID,
            &"3".repeat(40),
        );
        repo.update_refs(&fresh).await.expect("new tag");
        assert_eq!(
            fu12_tag_id(&storage, id, "refs/tags/v2").await,
            Some("3".repeat(40))
        );
    }

    #[tokio::test]
    async fn fu12_tag_delete_stale() {
        let (_temp, storage, repo) = fu12_tag_repo("/third-party/fu12-tag-delete").await;
        let stale = fu12_tag_cmd(
            "refs/tags/v1",
            CommandType::Delete,
            &"2".repeat(40),
            ZERO_ID,
        );
        let err = repo
            .update_refs(&stale)
            .await
            .expect_err("stale tag delete");
        assert!(
            err.to_string().starts_with("IMPORT_REPO_STALE_REF: "),
            "{err}"
        );
        let id = repo.repo.repo_id;
        assert_eq!(
            fu12_tag_id(&storage, id, "refs/tags/v1").await,
            Some("1".repeat(40))
        );
        // The matching delete applies.
        let ok = fu12_tag_cmd(
            "refs/tags/v1",
            CommandType::Delete,
            &"1".repeat(40),
            ZERO_ID,
        );
        repo.update_refs(&ok).await.expect("matching tag delete");
        assert_eq!(fu12_tag_id(&storage, id, "refs/tags/v1").await, None);
    }

    #[tokio::test]
    async fn fu12_delete_only_keeps_a_default_branch() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, commit, main) =
            seed_import_repo_with_main_tip(&storage, "/third-party/fu12-del-default").await;
        let repo_id = repo.repo_id;
        let git_db = storage.git_db_storage();
        git_db.save_ref(repo_id, main.clone().into()).await.unwrap();
        let mut dev = RefCommand::new(
            ZERO_ID.to_string(),
            commit.id.to_string(),
            "refs/heads/dev".into(),
        );
        dev.default_branch = false;
        git_db.save_ref(repo_id, dev.into()).await.unwrap();

        let mut delete_main = main.clone();
        delete_main.command_type = CommandType::Delete;
        delete_main.old_id = main.new_id.clone();
        delete_main.new_id = ZERO_ID.to_string();
        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo,
            command_list: Mutex::new(vec![delete_main]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };
        import_repo.attach_to_monorepo_parent().await.unwrap();

        let refs = git_db.get_ref(repo_id).await.unwrap();
        assert_eq!(refs.len(), 1, "{refs:?}");
        assert_eq!(refs[0].ref_name, "refs/heads/dev");
        assert!(
            refs[0].default_branch,
            "the remaining branch becomes the default"
        );
    }

    /// FU-13: push `commands` to `repo` through the real attach path.
    async fn fu13_push(
        storage: &Storage,
        repo: &Repo,
        commands: Vec<RefCommand>,
    ) -> Result<(), String> {
        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo: repo.clone(),
            command_list: Mutex::new(commands),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };
        import_repo
            .attach_to_monorepo_parent()
            .await
            .map_err(|e| e.to_string())
    }

    #[tokio::test]
    async fn fu13_replayed_attach_rechecks_refs() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, c1, create) =
            seed_import_repo_with_main_tip(&storage, "/third-party/fu13-replay").await;
        let c2 = Commit::from_tree_id(c1.tree_id, vec![c1.id], "fu13 replay second");
        storage
            .import_service
            .save_entry(
                repo.repo_id,
                &repo.repo_path,
                vec![MetaAttached {
                    inner: c2.clone().into(),
                    meta: EntryMeta::new(),
                }],
            )
            .await
            .unwrap();
        let (c1_id, c2_id) = (c1.id.to_string(), c2.id.to_string());
        let main = |old: &str, new: &str| {
            let mut cmd = RefCommand::new(old.to_owned(), new.to_owned(), "refs/heads/main".into());
            cmd.command_type = CommandType::Update;
            cmd
        };
        fu13_push(&storage, &repo, vec![create])
            .await
            .expect("first push");
        fu13_push(&storage, &repo, vec![main(&c1_id, &c2_id)])
            .await
            .expect("c1 → c2");
        fu13_push(&storage, &repo, vec![main(&c2_id, &c1_id)])
            .await
            .expect("force back to c1");
        // Same commands as the second push: its Done row is replayed, but the
        // ref is not at c2 any more, so the push must be applied again.
        fu13_push(&storage, &repo, vec![main(&c1_id, &c2_id)])
            .await
            .expect("c1 → c2 again");
        let refs = storage
            .git_db_storage()
            .get_ref(repo.repo_id)
            .await
            .unwrap();
        let tip = refs
            .iter()
            .find(|r| r.ref_name == "refs/heads/main")
            .map(|r| r.ref_git_id.clone());
        assert_eq!(tip, Some(c2_id.clone()));
        // A genuine retry (refs already in place) is still an idempotent replay.
        fu13_push(&storage, &repo, vec![main(&c1_id, &c2_id)])
            .await
            .expect("idempotent retry");
        let queued = push_queue::Entity::find()
            .filter(push_queue::Column::Path.eq(repo.repo_path.clone()))
            .count(storage.git_db_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(queued, 4, "the idempotent retry adds no row");
    }

    #[test]
    fn fu13_attach_refusal_rebuilds_typed_errors() {
        use crate::common::errors::{ImportRepoError, MegaError};
        let payload = AttachPayload {
            op: AttachOp::Attach,
            repo_id: 1,
            repo_path: "/third-party/x".to_owned(),
            commands: vec![AttachCommand {
                ref_name: "refs/heads/dev".to_owned(),
                old_id: "3".repeat(40),
                new_id: "4".repeat(40),
                command_type: "Update".to_owned(),
                ref_type: "branch".to_owned(),
                default_branch: false,
            }],
        };
        let occupied = ImportRepoError::PathOccupied {
            path: "/third-party/x".to_owned(),
        };
        let err = super::attach_refusal(&payload, 9, &occupied.to_string());
        assert!(
            matches!(
                err,
                MegaError::ImportRepo(ImportRepoError::PathOccupied { .. })
            ),
            "{err}"
        );
        let stale = ImportRepoError::StaleRef {
            ref_name: "refs/heads/dev".to_owned(),
            expected: "3".repeat(40),
        };
        let err = super::attach_refusal(&payload, 9, &stale.to_string());
        assert_eq!(err.to_string(), stale.to_string());
        // The materialization precheck keeps its I3 detail.
        let precheck = "Other error: attach refused: ancestor '/third-party' already has a materialized main ref (I3)";
        let err = super::attach_refusal(&payload, 9, precheck);
        assert_eq!(
            err.to_string(),
            "Other error: ImportRepo attach failed: attach refused: ancestor '/third-party' already has a materialized main ref (I3)"
        );
        // Anything else never reaches the client verbatim.
        let internal =
            "Database error: connection to postgres://mega2:s3cret@10.0.0.5/mega2 failed";
        let err = super::attach_refusal(&payload, 9, internal).to_string();
        assert_eq!(
            err,
            "Other error: ImportRepo attach failed (push_queue id 9); retry the push"
        );
        assert!(
            !err.contains("s3cret") && !err.contains("postgres://"),
            "{err}"
        );
    }

    #[tokio::test]
    async fn attach_delete_stale_old_id_does_not_remove_moved_ref() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, _commit, create_cmd) =
            seed_import_repo_with_main_tip(&storage, "/third-party/cas-del").await;
        let repo_id = repo.repo_id;
        let git_db = storage.git_db_storage();
        git_db
            .save_ref(repo_id, create_cmd.clone().into())
            .await
            .unwrap();
        let moved = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
        git_db
            .update_ref(repo_id, &create_cmd.ref_name, moved)
            .await
            .unwrap();

        let mut delete_cmd = create_cmd.clone();
        delete_cmd.command_type = CommandType::Delete;
        delete_cmd.old_id = create_cmd.new_id.clone();
        delete_cmd.new_id = ZERO_ID.to_string();

        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo,
            command_list: Mutex::new(vec![delete_cmd]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };
        let err = import_repo
            .attach_to_monorepo_parent()
            .await
            .expect_err("stale advertised old id must conflict");
        assert!(
            matches!(
                &err,
                crate::common::errors::MegaError::ImportRepo(
                    crate::common::errors::ImportRepoError::StaleRef { .. }
                )
            ),
            "got {err}"
        );
        assert!(
            err.to_string().starts_with("IMPORT_REPO_STALE_REF: "),
            "got {err}"
        );
        let refs = git_db.get_ref(repo_id).await.unwrap();
        assert_eq!(refs.len(), 1);
        assert_eq!(refs[0].ref_git_id, moved);
    }

    #[tokio::test]
    async fn attach_materialization_precheck_rejects_target_ancestor_descendant() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let mono = storage.mono_storage();

        // Root attach is allowed (no descendants).
        mono.attach_materialization_precheck("/").await.unwrap();

        let ancestor = crate::callisto::mega_refs::Model::new(
            "/third-party",
            crate::common::utils::MEGA_BRANCH_NAME.to_owned(),
            "a".repeat(40),
            "b".repeat(40),
            false,
        );
        mono.save_refs(ancestor, None).await.unwrap();
        let err = mono
            .attach_materialization_precheck("/third-party/newrepo")
            .await
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("ancestor") && err.contains("I3"),
            "expected ancestor refusal, got {err}"
        );

        mono.save_refs(
            crate::callisto::mega_refs::Model::new(
                "/leaf",
                crate::common::utils::MEGA_BRANCH_NAME.to_owned(),
                "c".repeat(40),
                "d".repeat(40),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        let err = mono
            .attach_materialization_precheck("/leaf")
            .await
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("already has a materialized main ref") && err.contains("I3"),
            "expected target refusal, got {err}"
        );

        mono.save_refs(
            crate::callisto::mega_refs::Model::new(
                "/parent/child",
                crate::common::utils::MEGA_BRANCH_NAME.to_owned(),
                "e".repeat(40),
                "f".repeat(40),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        let err = mono
            .attach_materialization_precheck("/parent")
            .await
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("descendant") && err.contains("I3"),
            "expected descendant refusal, got {err}"
        );
    }

    /// Regression for mega@f5d22b9 (#2152): attach must persist the placeholder
    /// `.gitkeep` blob into object storage before the txn commits, so the new
    /// leaf tree never references an object that clone/fetch would 404 on.
    #[tokio::test]
    async fn attach_to_monorepo_parent_persists_gitkeep_blob_in_object_storage() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, commit, command) =
            seed_import_repo_with_main_tip(&storage, "/third-party/newrepo").await;
        let repo_id = repo.repo_id;

        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo,
            command_list: Mutex::new(vec![command]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };

        import_repo.attach_to_monorepo_parent().await.unwrap();

        // Default-branch marker must survive queue attach (import API get_default_ref).
        let refs = storage.git_db_storage().get_ref(repo_id).await.unwrap();
        assert!(
            refs.iter().any(|r| r.default_branch),
            "attach must persist default_branch on at least one import ref, got {refs:?}"
        );

        // Walk the attached monorepo tree down to the new leaf.
        let mono = storage.mono_storage();
        let root_ref = mono.get_main_ref("/").await.unwrap().unwrap();
        let root_tree = Tree::from_mega_model(
            mono.get_tree_by_hash(&root_ref.ref_tree_hash)
                .await
                .unwrap()
                .unwrap(),
        );
        let third_party = root_tree
            .tree_items
            .iter()
            .find(|item| item.name == "third-party")
            .expect("root tree must contain third-party");
        let third_party_tree = Tree::from_mega_model(
            mono.get_tree_by_hash(&third_party.id.to_string())
                .await
                .unwrap()
                .unwrap(),
        );
        let newrepo = third_party_tree
            .tree_items
            .iter()
            .find(|item| item.name == "newrepo")
            .expect("third-party tree must contain newrepo after attach");
        let leaf_tree = Tree::from_mega_model(
            mono.get_tree_by_hash(&newrepo.id.to_string())
                .await
                .unwrap()
                .unwrap(),
        );
        let gitkeep = leaf_tree
            .tree_items
            .iter()
            .find(|item| item.name == ".gitkeep")
            .expect("leaf tree must reference a .gitkeep blob");

        // The regression: before the fix the blob was referenced by the tree but
        // never written to object storage, so reads 404'd on it.
        let bytes = storage
            .git_service
            .get_object_as_bytes(&gitkeep.id.to_string())
            .await
            .expect(".gitkeep blob must be readable from object storage");
        assert!(!bytes.is_empty());

        let blob_rows = mono
            .get_mega_blobs_by_hashes(vec![gitkeep.id.to_string()])
            .await
            .unwrap();
        assert_eq!(blob_rows.len(), 1);

        // Fingerprint + landed_commit_id (TP-08 AC).
        let rows = push_queue::Entity::find()
            .all(storage.git_db_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(rows.len(), 1);
        let row = &rows[0];
        assert_eq!(row.kind, PushQueueKindEnum::Attach);
        let expected_op = attach_operation_id(
            &repo_id.to_string(),
            &normalize_attach_commands(&[(
                "refs/heads/main".into(),
                "Create".into(),
                ZERO_ID.to_string(),
                commit.id.to_string(),
            )]),
        );
        assert_eq!(row.operation_id, expected_op);
        assert_eq!(
            row.landed_commit_id.as_deref(),
            Some(root_ref.ref_commit_hash.as_str())
        );
    }

    /// FU-02 (#28): the attach root commit takes the imported tip's subject
    /// from its body for any signature kind, framed with the blank line.
    #[tokio::test]
    async fn fu02_attach_root_commit_uses_signed_tip_subject() {
        use git_internal::internal::object::ObjectTrait;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, _commit, command) = seed_import_repo_with_tip_message(
            &storage,
            "/third-party/fu02-signed",
            "gpgsig -----BEGIN SSH SIGNATURE-----\n U1NIU0lHAAAAAQFU02\n -----END SSH SIGNATURE-----\n\nimport: ssh signed subject\n\nimport body line\n",
        )
        .await;
        let import_repo = ImportRepo {
            storage: storage.clone(),
            repo,
            command_list: Mutex::new(vec![command]),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        };
        import_repo.attach_to_monorepo_parent().await.unwrap();

        let mono = storage.mono_storage();
        let root_ref = mono.get_main_ref("/").await.unwrap().unwrap();
        let root_commit = Commit::from_mega_model(
            mono.get_commit_by_hash(&root_ref.ref_commit_hash)
                .await
                .unwrap()
                .expect("attach root commit row"),
        );
        assert_eq!(root_commit.message, "\nimport: ssh signed subject");
        let raw = String::from_utf8(root_commit.to_data().unwrap()).unwrap();
        let (header, body) = raw.split_once("\n\n").expect("header/body blank line");
        assert!(!header.contains("gpgsig"));
        assert!(!raw.contains("SSH SIGNATURE"));
        assert_eq!(body, "import: ssh signed subject");
    }

    /// Prior queue round advances the root while attach is waiting; lock-held
    /// redo must land without stale CAS.
    #[tokio::test]
    async fn attach_succeeds_after_intervening_root_advance() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo_a, commit_a, cmd_a) =
            seed_import_repo_with_main_tip(&storage, "/third-party/first").await;
        let (repo_b, commit_b, cmd_b) =
            seed_import_repo_with_main_tip(&storage, "/third-party/second").await;
        let mono = storage.mono_storage();
        let root_before = mono.get_main_ref("/").await.unwrap().unwrap();

        async fn enqueue_attach(
            storage: &Storage,
            repo: &Repo,
            commit: &Commit,
            command: &RefCommand,
        ) -> i64 {
            let path = repo.repo_path.clone();
            let attach_cmds = vec![AttachCommand {
                ref_name: command.ref_name.clone(),
                old_id: command.old_id.clone(),
                new_id: command.new_id.clone(),
                command_type: "Create".into(),
                ref_type: "branch".into(),
                default_branch: command.default_branch,
            }];
            let payload = AttachPayload {
                op: AttachOp::Attach,
                repo_id: repo.repo_id,
                repo_path: path.clone(),
                commands: attach_cmds.clone(),
            };
            let fingerprint_rows: Vec<_> = attach_cmds
                .iter()
                .map(|c| {
                    (
                        c.ref_name.clone(),
                        c.command_type.clone(),
                        c.old_id.clone(),
                        c.new_id.clone(),
                    )
                })
                .collect();
            let operation_id = attach_operation_id(
                &repo.repo_id.to_string(),
                &normalize_attach_commands(&fingerprint_rows),
            );
            let root = storage
                .mono_storage()
                .get_main_ref("/")
                .await
                .unwrap()
                .unwrap();
            let EnqueueOutcome::Inserted { id } = storage
                .push_queue_service
                .enqueue(EnqueueRequest {
                    kind: PushQueueKindEnum::Attach,
                    operation_id,
                    path,
                    old_id: root.ref_commit_hash,
                    new_id: commit.id.to_string(),
                    requester: None,
                    payload: serde_json::to_value(&payload).unwrap(),
                    ref_name: None,
                    is_delete: false,
                })
                .await
                .unwrap()
            else {
                panic!("attach insert");
            };
            id
        }

        let first_id = enqueue_attach(&storage, &repo_a, &commit_a, &cmd_a).await;
        let second_id = enqueue_attach(&storage, &repo_b, &commit_b, &cmd_b).await;
        // Both captured the same diagnostic old_id at enqueue time.
        let row_a = storage
            .push_queue_service
            .storage()
            .get_by_id(first_id)
            .await
            .unwrap()
            .unwrap();
        let row_b = storage
            .push_queue_service
            .storage()
            .get_by_id(second_id)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(row_a.old_id, root_before.ref_commit_hash);
        assert_eq!(row_b.old_id, root_before.ref_commit_hash);

        assert_eq!(
            storage
                .push_queue_service
                .wait_and_claim(first_id)
                .await
                .unwrap(),
            QueueWaitResult::Ready { id: first_id }
        );
        let ctx = AttachExecContext {
            storage: storage.clone(),
            git_object_cache: disabled_cache().await,
        };
        let first_outcome = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id: first_id,
                    ..Default::default()
                },
                Some(&ctx),
                None,
                None,
            )
            .await
            .unwrap();
        let ExecuteOutcome::Done {
            landed_commit_id: tip_after_first,
            ..
        } = first_outcome
        else {
            panic!("first attach must Done, got {first_outcome:?}");
        };

        let root_mid = mono.get_main_ref("/").await.unwrap().unwrap();
        assert_eq!(root_mid.ref_commit_hash, tip_after_first);

        assert_eq!(
            storage
                .push_queue_service
                .wait_and_claim(second_id)
                .await
                .unwrap(),
            QueueWaitResult::Ready { id: second_id }
        );
        let second_outcome = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id: second_id,
                    ..Default::default()
                },
                Some(&ctx),
                None,
                None,
            )
            .await
            .unwrap();
        let ExecuteOutcome::Done {
            landed_commit_id, ..
        } = second_outcome
        else {
            panic!("second attach must Done after intervening advance, got {second_outcome:?}");
        };

        let root_after = mono.get_main_ref("/").await.unwrap().unwrap();
        assert_eq!(root_after.ref_commit_hash, landed_commit_id);
        assert_ne!(landed_commit_id, tip_after_first);
        let landed = storage
            .mono_storage()
            .get_commit_by_hash(&landed_commit_id)
            .await
            .unwrap()
            .expect("landed commit row");
        let parents: Vec<String> = serde_json::from_value(landed.parents_id.clone()).unwrap();
        assert!(
            parents.contains(&tip_after_first),
            "second attach parents {parents:?} must include intervening tip {tip_after_first}"
        );
    }

    /// AttachFailure must not freeze the queue (hard_stopped stays false).
    #[tokio::test]
    async fn attach_failure_does_not_hard_stop() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let (repo, commit, command) =
            seed_import_repo_with_main_tip(&storage, "/third-party/fail-attach").await;
        let path = repo.repo_path.clone();
        let mono = storage.mono_storage();
        let root = mono.get_main_ref("/").await.unwrap().unwrap();

        let payload = AttachPayload {
            op: AttachOp::Attach,
            repo_id: repo.repo_id,
            repo_path: path.clone(),
            commands: vec![AttachCommand {
                ref_name: command.ref_name.clone(),
                old_id: command.old_id.clone(),
                new_id: command.new_id.clone(),
                command_type: "Create".into(),
                ref_type: "branch".into(),
                default_branch: command.default_branch,
            }],
        };
        let EnqueueOutcome::Inserted { id } = storage
            .push_queue_service
            .enqueue(EnqueueRequest {
                kind: PushQueueKindEnum::Attach,
                operation_id: attach_operation_id(
                    &repo.repo_id.to_string(),
                    &normalize_attach_commands(&[(
                        command.ref_name.clone(),
                        "Create".into(),
                        command.old_id.clone(),
                        commit.id.to_string(),
                    )]),
                ),
                path: path.clone(),
                old_id: root.ref_commit_hash,
                new_id: commit.id.to_string(),
                requester: None,
                payload: serde_json::to_value(&payload).unwrap(),
                ref_name: None,
                is_delete: false,
            })
            .await
            .unwrap()
        else {
            panic!("insert");
        };

        // Materialize the target path after enqueue so B3 lock-held precheck fails.
        mono.save_refs(
            crate::callisto::mega_refs::Model::new(
                &path,
                crate::common::utils::MEGA_BRANCH_NAME.to_owned(),
                "1".repeat(40),
                "2".repeat(40),
                false,
            ),
            None,
        )
        .await
        .unwrap();

        assert_eq!(
            storage.push_queue_service.wait_and_claim(id).await.unwrap(),
            QueueWaitResult::Ready { id }
        );
        let ctx = AttachExecContext {
            storage: storage.clone(),
            git_object_cache: disabled_cache().await,
        };
        let outcome = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id,
                    ..Default::default()
                },
                Some(&ctx),
                None,
                None,
            )
            .await
            .unwrap();
        match &outcome {
            ExecuteOutcome::Failed { failure, .. } if failure == "AttachFailure" => {}
            other => panic!("expected AttachFailure, got {other:?}"),
        }

        let ctrl = queue_control::Entity::find_by_id(1)
            .one(storage.git_db_storage().get_connection())
            .await
            .unwrap()
            .unwrap();
        assert!(
            !ctrl.hard_stopped,
            "AttachFailure must not freeze the queue"
        );
    }

    /// Non-canonical path aliases must hit the same I3 precheck as the canonical path.
    #[tokio::test]
    async fn attach_precheck_rejects_repeated_slash_alias() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let mono = storage.mono_storage();
        mono.save_refs(
            crate::callisto::mega_refs::Model::new(
                "/third-party/aliased",
                crate::common::utils::MEGA_BRANCH_NAME.to_owned(),
                "a".repeat(40),
                "b".repeat(40),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        let err = mono
            .attach_materialization_precheck("/third-party//aliased")
            .await
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("/third-party/aliased") && err.contains("I3"),
            "alias must canonicalize then refuse, got {err}"
        );
    }

    /// Corrupt attach payload must terminalize AttachFailure, not leave Running.
    #[tokio::test]
    async fn attach_corrupt_payload_terminalizes_not_running() {
        use crate::callisto::sea_orm_active_enums::PushQueueStatusEnum;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let root = storage
            .mono_storage()
            .get_main_ref("/")
            .await
            .unwrap()
            .unwrap();
        let EnqueueOutcome::Inserted { id } = storage
            .push_queue_service
            .enqueue(EnqueueRequest {
                kind: PushQueueKindEnum::Attach,
                operation_id: "corrupt-payload-op".into(),
                path: "/third-party/corrupt".into(),
                old_id: root.ref_commit_hash,
                new_id: "c".repeat(40),
                requester: None,
                payload: serde_json::json!({"not": "an AttachPayload"}),
                ref_name: None,
                is_delete: false,
            })
            .await
            .unwrap()
        else {
            panic!("insert");
        };
        assert_eq!(
            storage.push_queue_service.wait_and_claim(id).await.unwrap(),
            QueueWaitResult::Ready { id }
        );
        let ctx = AttachExecContext {
            storage: storage.clone(),
            git_object_cache: disabled_cache().await,
        };
        let outcome = storage
            .push_queue_service
            .execute_b3(
                ExecuteRequest {
                    id,
                    ..Default::default()
                },
                Some(&ctx),
                None,
                None,
            )
            .await
            .unwrap();
        match &outcome {
            ExecuteOutcome::Failed { failure, .. } if failure == "AttachFailure" => {}
            other => panic!("expected AttachFailure, got {other:?}"),
        }
        let row = storage
            .push_queue_service
            .storage()
            .get_by_id(id)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(row.status, PushQueueStatusEnum::Failed);
    }

    #[test]
    fn attach_payload_default_op() {
        // Rows written before FU-16 carry no `op` and are all attaches.
        let legacy = serde_json::json!({
            "repo_id": 7,
            "repo_path": "/third-party/x",
            "commands": [],
        });
        let payload: AttachPayload = serde_json::from_value(legacy.clone()).unwrap();
        assert_eq!(payload.op, AttachOp::Attach);
        // An attach still serializes without the field.
        assert_eq!(serde_json::to_value(&payload).unwrap(), legacy);
        let detach = AttachPayload {
            op: AttachOp::Detach,
            ..payload
        };
        assert_eq!(serde_json::to_value(&detach).unwrap()["op"], "detach");
    }

    // ---------------------------------------------------------------------
    // plan-20260923 FU-17: sweep, resume and the cleanup entry.
    // ---------------------------------------------------------------------

    async fn fu17_mount(storage: &Storage, path: &str) -> Repo {
        let (repo, _commit, create) = seed_import_repo_with_main_tip(storage, path).await;
        fu13_push(storage, &repo, vec![create]).await.unwrap();
        repo
    }

    async fn fu17_remove(
        storage: &Storage,
        path: &str,
        requester: Option<&str>,
        continuation: Option<i64>,
    ) -> Result<RemoveOutcome, crate::common::errors::MegaError> {
        remove_import_repo(
            storage,
            disabled_cache().await,
            path,
            requester.map(str::to_owned),
            continuation,
        )
        .await
    }

    async fn fu17_audit(
        storage: &Storage,
        repo_id: i64,
        phase: &str,
    ) -> Vec<crate::callisto::audit_logs::Model> {
        use crate::callisto::{audit_logs, sea_orm_active_enums::AuditActionEnum};
        audit_logs::Entity::find()
            .filter(audit_logs::Column::TargetId.eq(repo_id))
            .filter(audit_logs::Column::Action.eq(AuditActionEnum::Delete))
            .all(storage.git_db_storage().get_connection())
            .await
            .unwrap()
            .into_iter()
            .filter(|row| {
                row.metadata
                    .as_ref()
                    .and_then(|m| m.get("phase"))
                    .and_then(|p| p.as_str())
                    == Some(phase)
            })
            .collect()
    }

    async fn fu17_ledger(
        storage: &Storage,
        id: i64,
    ) -> crate::callisto::import_repo_cleanups::Model {
        let git_db = storage.git_db_storage();
        git_db
            .cleanup_by_id(id, git_db.get_connection())
            .await
            .unwrap()
            .expect("ledger row")
    }

    async fn fu17_objects(storage: &Storage, repo_id: i64) -> usize {
        storage
            .git_db_storage()
            .get_obj_count_by_repo_id(repo_id)
            .await
    }

    async fn fu17_count(storage: &Storage, sql: &str) -> i64 {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        storage
            .git_db_storage()
            .get_connection()
            .query_one_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .unwrap()
            .unwrap()
            .try_get("", "n")
            .unwrap()
    }

    async fn fu17_exec(storage: &Storage, sql: &str) {
        use sea_orm::ConnectionTrait;
        storage
            .git_db_storage()
            .get_connection()
            .execute_unprepared(sql)
            .await
            .unwrap();
    }

    async fn fu17_root(storage: &Storage) -> String {
        storage
            .mono_storage()
            .get_main_ref("/")
            .await
            .unwrap()
            .unwrap()
            .ref_commit_hash
    }

    fn fu17_counts(commit: u64, tree: u64, blob: u64, tag: u64) -> serde_json::Value {
        serde_json::json!({ "git_commit": commit, "git_tree": tree, "git_blob": blob, "git_tag": tag })
    }

    #[tokio::test]
    async fn fu17_swept_ledger_and_audit() {
        use crate::callisto::{
            import_repo_cleanups::CleanupState, sea_orm_active_enums::ActorTypeEnum,
        };

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-audit";
        let repo = fu17_mount(&storage, path).await;
        let RemoveOutcome::Removed {
            repo_id,
            cleanup_id,
        } = fu17_remove(&storage, path, Some("ci-token"), None)
            .await
            .unwrap()
        else {
            panic!("expected Removed");
        };
        assert_eq!(repo_id, repo.repo_id);

        let ledger = fu17_ledger(&storage, cleanup_id).await;
        assert_eq!(ledger.state, CleanupState::Swept);
        assert_eq!(ledger.rows_deleted, Some(fu17_counts(1, 1, 1, 0)));
        assert!(ledger.swept_at.is_some());
        assert_eq!(ledger.requester, "ci-token");
        assert_eq!(fu17_objects(&storage, repo_id).await, 0);
        assert!(
            storage
                .git_db_storage()
                .find_git_repo_exact_match(path)
                .await
                .unwrap()
                .is_none()
        );
        assert!(
            storage
                .git_db_storage()
                .get_ref(repo_id)
                .await
                .unwrap()
                .is_empty()
        );

        let detached = fu17_audit(&storage, repo_id, "detached").await;
        assert_eq!(detached.len(), 1, "{detached:?}");
        assert_eq!(
            detached[0].metadata,
            Some(serde_json::json!({
                "kind": "import_repo.remove",
                "cleanup_id": cleanup_id,
                "path": path,
                "requester": "ci-token",
                "phase": "detached",
            }))
        );
        let swept = fu17_audit(&storage, repo_id, "swept").await;
        assert_eq!(swept.len(), 1, "{swept:?}");
        assert_eq!(swept[0].actor_id, 0);
        assert_eq!(swept[0].actor_type, ActorTypeEnum::Human);
        assert_eq!(
            swept[0].metadata,
            Some(serde_json::json!({
                "kind": "import_repo.remove",
                "cleanup_id": cleanup_id,
                "path": path,
                "requester": "ci-token",
                "phase": "swept",
                "rows_deleted": fu17_counts(1, 1, 1, 0),
            }))
        );

        // Idempotent: nothing left to do, and a continuation of a swept row
        // answers without writing.
        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(
            fu17_remove(&storage, path, None, Some(cleanup_id))
                .await
                .unwrap(),
            RemoveOutcome::Removed {
                repo_id,
                cleanup_id
            }
        );
        assert_eq!(fu17_audit(&storage, repo_id, "swept").await.len(), 1);
        assert_eq!(
            fu17_ledger(&storage, cleanup_id).await.swept_at,
            ledger.swept_at
        );
    }

    #[tokio::test]
    async fn fu17_remove_resumes_after_crash() {
        use crate::callisto::{audit_logs, import_repo_cleanups::CleanupState};

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-crash";
        let repo = fu17_mount(&storage, path).await;
        // Detach committed, sweep never ran (a crash between the two).
        let cleanup_id =
            detach_import_repo(&storage, disabled_cache().await, repo.repo_id, path, None)
                .await
                .unwrap()
                .expect("cleanup id");
        let ledger = fu17_ledger(&storage, cleanup_id).await;
        assert_eq!(ledger.state, CleanupState::Detached);
        assert_eq!(ledger.requester, "anonymous");
        assert_eq!(fu17_objects(&storage, repo.repo_id).await, 3);
        assert!(
            storage
                .git_db_storage()
                .find_git_repo_exact_match(path)
                .await
                .unwrap()
                .is_none()
        );
        let queue_rows = fu17_count(&storage, "SELECT count(*) AS n FROM push_queue").await;
        // The resume reads the ledger only: audit rows are not consulted.
        audit_logs::Entity::delete_many()
            .filter(audit_logs::Column::TargetId.eq(repo.repo_id))
            .exec(storage.git_db_storage().get_connection())
            .await
            .unwrap();

        assert_eq!(
            fu17_remove(&storage, path, Some("operator-cli"), None)
                .await
                .unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(fu17_objects(&storage, repo.repo_id).await, 0);
        let ledger = fu17_ledger(&storage, cleanup_id).await;
        assert_eq!(ledger.state, CleanupState::Swept);
        assert_eq!(ledger.rows_deleted, Some(fu17_counts(1, 1, 1, 0)));
        assert_eq!(
            ledger.requester, "anonymous",
            "the ledger keeps the detacher"
        );
        let swept = fu17_audit(&storage, repo.repo_id, "swept").await;
        assert_eq!(swept.len(), 1);
        assert_eq!(
            swept[0].metadata.as_ref().and_then(|m| m.get("requester")),
            Some(&serde_json::json!("operator-cli")),
            "the audit row names who swept"
        );
        assert_eq!(
            fu17_count(&storage, "SELECT count(*) AS n FROM push_queue").await,
            queue_rows,
            "a resume never enqueues"
        );
        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(fu17_audit(&storage, repo.repo_id, "swept").await.len(), 1);
    }

    #[tokio::test]
    async fn fu17_continuation_never_touches_reimport() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-reimport";
        let r1 = fu17_mount(&storage, path).await;
        let c1 = detach_import_repo(&storage, disabled_cache().await, r1.repo_id, path, None)
            .await
            .unwrap()
            .expect("cleanup id");
        // An older pending cleanup of the same path: a continuation of c1
        // handles c1 alone.
        let c0 = c1 - 1;
        let repo0 = fu17_pending_row(&storage, c0, path).await;
        // A re-import at the same path while R1's sweep is pending.
        let r2 = fu17_mount(&storage, path).await;
        assert_ne!(r2.repo_id, r1.repo_id);
        let root = fu17_root(&storage).await;
        let r2_refs = storage.git_db_storage().get_ref(r2.repo_id).await.unwrap();
        assert!(!r2_refs.is_empty());
        let queue_rows = fu17_count(&storage, "SELECT count(*) AS n FROM push_queue").await;

        assert_eq!(
            fu17_remove(&storage, path, Some("operator-cli"), Some(c1))
                .await
                .unwrap(),
            RemoveOutcome::Removed {
                repo_id: r1.repo_id,
                cleanup_id: c1
            }
        );
        assert_eq!(fu17_objects(&storage, r1.repo_id).await, 0);
        assert_eq!(
            fu17_ledger(&storage, c0).await.state,
            CleanupState::Detached
        );
        assert_eq!(fu17_objects(&storage, repo0).await, 1);
        assert!(fu17_audit(&storage, repo0, "swept").await.is_empty());
        assert_eq!(
            fu17_objects(&storage, r2.repo_id).await,
            3,
            "the re-import keeps its rows, including the shared readme blob"
        );
        assert_eq!(
            storage
                .git_db_storage()
                .find_git_repo_exact_match(path)
                .await
                .unwrap()
                .map(|row| row.id),
            Some(r2.repo_id)
        );
        assert_eq!(
            storage.git_db_storage().get_ref(r2.repo_id).await.unwrap(),
            r2_refs
        );
        assert_eq!(fu17_root(&storage).await, root);
        assert_eq!(
            fu17_count(&storage, "SELECT count(*) AS n FROM push_queue").await,
            queue_rows,
            "a continuation never detaches or enqueues"
        );

        // Unknown or foreign cleanup ids are refused without writes.
        let err = fu17_remove(&storage, path, None, Some(999_999))
            .await
            .unwrap_err()
            .to_string();
        assert!(err.starts_with("IMPORT_REPO_CLEANUP_NOT_FOUND"), "{err}");
        let foreign = generate_id();
        storage
            .git_db_storage()
            .insert_cleanup_in_txn(
                foreign,
                "/third-party/elsewhere",
                1,
                "anonymous",
                storage.git_db_storage().get_connection(),
            )
            .await
            .unwrap();
        let err = fu17_remove(&storage, path, None, Some(foreign))
            .await
            .unwrap_err()
            .to_string();
        assert!(err.starts_with("IMPORT_REPO_CLEANUP_NOT_FOUND"), "{err}");
        assert_eq!(fu17_objects(&storage, r2.repo_id).await, 3);

        let swept_rows = fu17_audit(&storage, r1.repo_id, "swept").await.len();
        assert_eq!(
            fu17_remove(&storage, path, None, Some(c1)).await.unwrap(),
            RemoveOutcome::Removed {
                repo_id: r1.repo_id,
                cleanup_id: c1
            }
        );
        assert_eq!(
            fu17_audit(&storage, r1.repo_id, "swept").await.len(),
            swept_rows
        );
        assert_eq!(
            fu17_ledger(&storage, c0).await.state,
            CleanupState::Detached
        );
        // A path-only request now removes the re-import under a new id, and
        // resumes c0 as an older row of the path.
        let RemoveOutcome::Removed {
            repo_id,
            cleanup_id,
        } = fu17_remove(&storage, path, None, None).await.unwrap()
        else {
            panic!("expected Removed");
        };
        assert_eq!(repo_id, r2.repo_id);
        assert_ne!(cleanup_id, c1);
        assert_eq!(fu17_ledger(&storage, c0).await.state, CleanupState::Swept);
        assert_eq!(fu17_objects(&storage, repo0).await, 0);
    }

    async fn fu17_write_snapshot(
        storage: &Storage,
        repo_id: i64,
    ) -> (i64, i64, i64, i64, usize, String, usize) {
        (
            fu17_count(storage, "SELECT count(*) AS n FROM push_queue").await,
            fu17_count(storage, "SELECT count(*) AS n FROM audit_logs").await,
            fu17_count(storage, "SELECT count(*) AS n FROM import_repo_cleanups").await,
            fu17_count(storage, "SELECT count(*) AS n FROM git_repo").await,
            storage
                .git_db_storage()
                .get_ref(repo_id)
                .await
                .unwrap()
                .len(),
            fu17_root(storage).await,
            fu17_objects(storage, repo_id).await,
        )
    }

    #[tokio::test]
    async fn fu17_remove_has_children_no_writes() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-parent";
        let parent = fu17_mount(&storage, path).await;
        // A registered child (no attach yet) and an alias row of the parent.
        let (child, _, _) =
            seed_import_repo_with_main_tip(&storage, "/third-party/fu17-parent/child").await;
        storage
            .git_db_storage()
            .save_git_repo(crate::callisto::git_repo::Model {
                id: generate_id(),
                repo_path: "/third-party/fu17-parent/".to_owned(),
                repo_name: "alias".to_owned(),
                created_at: chrono::Utc::now().naive_utc(),
                updated_at: chrono::Utc::now().naive_utc(),
            })
            .await
            .unwrap();
        let before = fu17_write_snapshot(&storage, parent.repo_id).await;
        let err = fu17_remove(&storage, path, None, None)
            .await
            .unwrap_err()
            .to_string();
        assert!(err.starts_with("IMPORT_REPO_HAS_CHILDREN"), "{err}");
        assert_eq!(
            fu17_write_snapshot(&storage, parent.repo_id).await,
            before,
            "no write of any kind"
        );

        fu17_exec(
            &storage,
            &format!("DELETE FROM git_repo WHERE id = {}", child.repo_id),
        )
        .await;
        assert!(matches!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Removed { repo_id, .. } if repo_id == parent.repo_id
        ));
        assert_eq!(
            fu17_count(
                &storage,
                "SELECT count(*) AS n FROM git_repo WHERE repo_path = '/third-party/fu17-parent/'"
            )
            .await,
            1,
            "the alias row is not a child and is left alone"
        );
    }

    #[tokio::test]
    async fn fu17_remove_keeps_shared_blob_and_sibling() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        use futures::StreamExt;

        let a = fu17_mount(&storage, "/third-party/fu17-a").await;
        let b = fu17_mount(&storage, "/third-party/fu17-ab").await;
        // The Monorepo's own placeholder blob, also registered under A: the
        // sweep drops A's row, the Monorepo keeps its row and the bytes.
        let gitkeep_id = Blob::from_content("Placeholder file for /third-party directory")
            .id
            .to_string();
        assert_eq!(
            storage
                .mono_storage()
                .get_mega_blobs_by_hashes(vec![gitkeep_id.clone()])
                .await
                .unwrap()
                .len(),
            1,
            "init_monorepo wrote the placeholder"
        );
        let readme_id = Blob::from_content("hello from import repo").id.to_string();
        storage
            .git_db_storage()
            .batch_save_model::<git_blob::Entity, git_blob::ActiveModel>(vec![
                git_blob::Model {
                    id: generate_id(),
                    repo_id: a.repo_id,
                    blob_id: gitkeep_id.clone(),
                    name: None,
                    size: 0,
                    created_at: chrono::Utc::now().naive_utc(),
                    pack_id: String::new(),
                    file_path: String::new(),
                    pack_offset: 0,
                    is_delta_in_pack: false,
                }
                .into_active_model(),
            ])
            .await
            .unwrap();
        let mega_blobs = fu17_count(&storage, "SELECT count(*) AS n FROM mega_blob").await;
        let root_before = fu17_root(&storage).await;
        let b_refs = storage.git_db_storage().get_ref(b.repo_id).await.unwrap();

        let RemoveOutcome::Removed {
            repo_id: a_removed,
            cleanup_id: a_cleanup,
        } = fu17_remove(&storage, "/third-party/fu17-a", None, None)
            .await
            .unwrap()
        else {
            panic!("expected Removed");
        };
        assert_eq!(a_removed, a.repo_id);
        // The Monorepo side is untouched: its blob rows (and the object
        // store) keep every shared byte; the sibling that shares the readme
        // content and the path prefix keeps its rows, refs and registration.
        assert_eq!(
            fu17_count(&storage, "SELECT count(*) AS n FROM mega_blob").await,
            mega_blobs
        );
        assert_ne!(
            fu17_root(&storage).await,
            root_before,
            "the mount was removed"
        );
        assert_eq!(fu17_objects(&storage, a.repo_id).await, 0);
        assert_eq!(fu17_objects(&storage, b.repo_id).await, 3);
        assert_eq!(
            fu17_ledger(&storage, a_cleanup).await.rows_deleted,
            Some(fu17_counts(1, 1, 2, 0)),
            "A's two blob rows (readme and placeholder) were the ones deleted"
        );
        // Shared bytes stay readable through the Monorepo and the object store.
        assert_eq!(
            storage
                .mono_storage()
                .get_mega_blobs_by_hashes(vec![gitkeep_id.clone()])
                .await
                .unwrap()
                .len(),
            1
        );
        assert!(
            storage
                .git_service
                .get_object_as_bytes(&gitkeep_id)
                .await
                .is_ok()
        );
        assert!(
            storage
                .git_service
                .get_object_as_bytes(&readme_id)
                .await
                .is_ok()
        );
        // The sibling still serves a clone: its commit and its blob rows,
        // including the readme it shares with the removed repository, are
        // what upload-pack streams.
        let b_commits: Vec<_> = storage
            .git_db_storage()
            .get_commits_by_repo_id(b.repo_id)
            .await
            .unwrap()
            .collect()
            .await;
        assert_eq!(b_commits.len(), 1);
        let b_blobs: Vec<String> = storage
            .git_db_storage()
            .get_blobs_by_repo_id(b.repo_id)
            .await
            .unwrap()
            .filter_map(|row| async move { row.ok().map(|m| m.blob_id) })
            .collect()
            .await;
        assert!(b_blobs.contains(&readme_id), "{b_blobs:?}");
        let a_blobs: Vec<_> = storage
            .git_db_storage()
            .get_blobs_by_repo_id(a.repo_id)
            .await
            .unwrap()
            .collect()
            .await;
        assert!(a_blobs.is_empty());
        assert_eq!(
            storage.git_db_storage().get_ref(b.repo_id).await.unwrap(),
            b_refs
        );
        assert!(
            storage
                .git_db_storage()
                .find_git_repo_exact_match("/third-party/fu17-ab")
                .await
                .unwrap()
                .is_some()
        );
        assert_eq!(
            fu17_count(
                &storage,
                &format!(
                    "SELECT count(*) AS n FROM import_repo_cleanups WHERE repo_id = {}",
                    b.repo_id
                )
            )
            .await,
            0
        );
        assert!(matches!(
            fu17_remove(&storage, "/third-party/fu17-ab", None, None)
                .await
                .unwrap(),
            RemoveOutcome::Removed { repo_id, .. } if repo_id == b.repo_id
        ));
    }

    #[tokio::test]
    async fn fu17_pending_rechecks_ledger_before_answering() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let git_db = storage.git_db_storage();
        let path = "/third-party/fu17-race";
        let id = generate_id();
        let repo_id = fu17_pending_row(&storage, id, path).await;
        let stale = fu17_ledger(&storage, id).await;
        assert_eq!(stale.state, CleanupState::Detached);
        // Another sweeper finishes the row while this request still holds
        // the snapshot it read; this request has no budget left.
        assert!(
            git_db
                .mark_cleanup_swept(id, fu17_counts(0, 0, 1, 0), git_db.get_connection())
                .await
                .unwrap()
        );
        let mut budget = 0u32;
        assert_eq!(
            sweep_ledger_row(&git_db, &stale, "late", &mut budget)
                .await
                .unwrap(),
            RowSweep::Swept,
            "a pending answer never names a swept row"
        );
        assert_eq!(
            fu17_objects(&storage, repo_id).await,
            1,
            "no budget, no delete"
        );
        assert_eq!(
            fu17_ledger(&storage, id).await.rows_deleted,
            Some(fu17_counts(0, 0, 1, 0)),
            "the other sweeper's counts stand"
        );
        assert!(fu17_audit(&storage, repo_id, "swept").await.is_empty());
    }

    async fn fu17_pending_row(storage: &Storage, id: i64, path: &str) -> i64 {
        let repo_id = generate_id();
        let git_db = storage.git_db_storage();
        git_db
            .insert_cleanup_in_txn(id, path, repo_id, "anonymous", git_db.get_connection())
            .await
            .unwrap();
        git_db
            .batch_save_model::<git_blob::Entity, git_blob::ActiveModel>(vec![
                git_blob::Model {
                    id: generate_id(),
                    repo_id,
                    blob_id: format!("{id:040x}"),
                    name: None,
                    size: 0,
                    created_at: chrono::Utc::now().naive_utc(),
                    pack_id: String::new(),
                    file_path: String::new(),
                    pack_offset: 0,
                    is_delta_in_pack: false,
                }
                .into_active_model(),
            ])
            .await
            .unwrap();
        repo_id
    }

    #[tokio::test]
    async fn fu17_resume_budget_paginates() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let git_db = storage.git_db_storage();
        let path = "/third-party/fu17-page";
        let base = generate_id();
        let mut repos = Vec::new();
        for i in 1..=17 {
            repos.push(fu17_pending_row(&storage, base + i, path).await);
        }
        // Decoys: swept rows on the path, pending rows elsewhere.
        for i in 18..=20 {
            fu17_pending_row(&storage, base + i, path).await;
            assert!(
                git_db
                    .mark_cleanup_swept(base + i, fu17_counts(0, 0, 1, 0), git_db.get_connection())
                    .await
                    .unwrap()
            );
        }
        for i in 21..=22 {
            fu17_pending_row(&storage, base + i, "/third-party/fu17-other").await;
        }
        let detached_on = |path: &'static str| {
            format!(
                "SELECT count(*) AS n FROM import_repo_cleanups WHERE path = '{path}' AND state = 'detached'"
            )
        };

        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Pending {
                repo_id: repos[16],
                cleanup_id: base + 17
            }
        );
        for i in 1..=16 {
            assert_eq!(
                fu17_ledger(&storage, base + i).await.state,
                CleanupState::Swept,
                "{i}"
            );
        }
        assert_eq!(
            fu17_ledger(&storage, base + 17).await.state,
            CleanupState::Detached
        );
        assert_eq!(fu17_objects(&storage, repos[16]).await, 1);
        assert_eq!(fu17_count(&storage, &detached_on(path)).await, 1);
        assert_eq!(
            fu17_count(&storage, &detached_on("/third-party/fu17-other")).await,
            2
        );

        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(
            fu17_ledger(&storage, base + 17).await.state,
            CleanupState::Swept
        );
        assert_eq!(fu17_objects(&storage, repos[16]).await, 0);
        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );

        // Exactly one full page: no spurious Pending.
        let path2 = "/third-party/fu17-page2";
        let base2 = generate_id();
        for i in 1..=16 {
            fu17_pending_row(&storage, base2 + i, path2).await;
        }
        assert_eq!(
            fu17_remove(&storage, path2, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(fu17_count(&storage, &detached_on(path2)).await, 0);
    }

    #[tokio::test]
    async fn fu17_sweep_budget_pending() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-budget";
        let repo = fu17_mount(&storage, path).await;
        // 100 500 more blobs: more than the 100 statements of one request.
        let base = generate_id();
        fu17_exec(
            &storage,
            &format!(
                "INSERT INTO git_blob (id, repo_id, blob_id, name, size, created_at, pack_id, file_path, pack_offset, is_delta_in_pack) \
                 SELECT {base} + g, {}, 'f' || lpad(g::text, 39, '0'), NULL, 0, now(), '', '', 0, false \
                 FROM generate_series(1, 100500) g",
                repo.repo_id
            ),
        )
        .await;
        fu17_exec(&storage, "ANALYZE git_blob").await;
        let queue_rows = fu17_count(&storage, "SELECT count(*) AS n FROM push_queue").await;

        let RemoveOutcome::Pending {
            repo_id,
            cleanup_id,
        } = fu17_remove(&storage, path, Some("operator-cli"), None)
            .await
            .unwrap()
        else {
            panic!("expected Pending");
        };
        assert_eq!(repo_id, repo.repo_id);
        // 1 (commit) + 1 (tree) + 98 (blob batches) statements.
        assert_eq!(fu17_objects(&storage, repo_id).await, 2501);
        let ledger = fu17_ledger(&storage, cleanup_id).await;
        assert_eq!(ledger.state, CleanupState::Detached);
        assert_eq!(ledger.rows_deleted, Some(fu17_counts(1, 1, 98_000, 0)));
        assert!(fu17_audit(&storage, repo_id, "swept").await.is_empty());
        assert!(
            storage
                .git_db_storage()
                .find_git_repo_exact_match(path)
                .await
                .unwrap()
                .is_none()
        );
        assert_eq!(
            fu17_count(&storage, "SELECT count(*) AS n FROM push_queue").await,
            queue_rows + 1
        );

        assert_eq!(
            fu17_remove(&storage, path, Some("operator-cli"), Some(cleanup_id))
                .await
                .unwrap(),
            RemoveOutcome::Removed {
                repo_id,
                cleanup_id
            }
        );
        let ledger = fu17_ledger(&storage, cleanup_id).await;
        assert_eq!(ledger.state, CleanupState::Swept);
        assert_eq!(ledger.rows_deleted, Some(fu17_counts(1, 1, 100_501, 0)));
        assert!(ledger.swept_at.is_some());
        let swept = fu17_audit(&storage, repo_id, "swept").await;
        assert_eq!(swept.len(), 1);
        assert_eq!(
            swept[0]
                .metadata
                .as_ref()
                .and_then(|m| m.get("rows_deleted")),
            Some(&fu17_counts(1, 1, 100_501, 0))
        );
        assert_eq!(fu17_objects(&storage, repo_id).await, 0);
        assert_eq!(
            fu17_count(&storage, "SELECT count(*) AS n FROM push_queue").await,
            queue_rows + 1,
            "a continuation never enqueues"
        );
        assert_eq!(
            fu17_remove(&storage, path, None, Some(cleanup_id))
                .await
                .unwrap(),
            RemoveOutcome::Removed {
                repo_id,
                cleanup_id
            }
        );
        assert_eq!(fu17_audit(&storage, repo_id, "swept").await.len(), 1);
        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
    }

    #[tokio::test]
    async fn fu17_fresh_detach_resumes_older_rows() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        // (a) A pending cleanup of an earlier import at the path: the request
        // that removes the re-import sweeps its own row and then the older one.
        let path = "/third-party/fu17-older";
        let r1 = fu17_mount(&storage, path).await;
        let c1 = detach_import_repo(&storage, disabled_cache().await, r1.repo_id, path, None)
            .await
            .unwrap()
            .expect("cleanup id");
        let r2 = fu17_mount(&storage, path).await;
        let RemoveOutcome::Removed {
            repo_id,
            cleanup_id,
        } = fu17_remove(&storage, path, None, None).await.unwrap()
        else {
            panic!("expected Removed");
        };
        assert_eq!(repo_id, r2.repo_id);
        assert_ne!(cleanup_id, c1);
        assert_eq!(fu17_ledger(&storage, c1).await.state, CleanupState::Swept);
        assert_eq!(fu17_objects(&storage, r1.repo_id).await, 0);
        assert_eq!(fu17_objects(&storage, r2.repo_id).await, 0);

        // (b) The 16-row cap counts the fresh detach: 16 older rows leave one.
        let path2 = "/third-party/fu17-older16";
        let fresh = fu17_mount(&storage, path2).await;
        let base = generate_id();
        let mut repos = Vec::new();
        for i in 1..=16 {
            repos.push(fu17_pending_row(&storage, base + i, path2).await);
        }
        let RemoveOutcome::Removed {
            repo_id,
            cleanup_id,
        } = fu17_remove(&storage, path2, None, None).await.unwrap()
        else {
            panic!("expected Removed");
        };
        assert_eq!(repo_id, fresh.repo_id);
        assert_eq!(
            fu17_ledger(&storage, cleanup_id).await.state,
            CleanupState::Swept
        );
        for i in 1..=15 {
            assert_eq!(
                fu17_ledger(&storage, base + i).await.state,
                CleanupState::Swept,
                "{i}"
            );
        }
        assert_eq!(
            fu17_ledger(&storage, base + 16).await.state,
            CleanupState::Detached
        );
        assert_eq!(fu17_objects(&storage, repos[15]).await, 1);
        assert_eq!(
            fu17_remove(&storage, path2, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(
            fu17_ledger(&storage, base + 16).await.state,
            CleanupState::Swept
        );
        assert_eq!(fu17_objects(&storage, repos[15]).await, 0);
    }

    #[tokio::test]
    async fn fu17_swept_by_another_request_writes_no_second_audit() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let git_db = storage.git_db_storage();
        let path = "/third-party/fu17-loser";
        let id = generate_id();
        let repo_id = fu17_pending_row(&storage, id, path).await;
        let stale = fu17_ledger(&storage, id).await;
        assert_eq!(stale.state, CleanupState::Detached);
        // Another request marks the row swept while this one still sweeps
        // from its snapshot: this one loses the mark and writes no audit row.
        assert!(
            git_db
                .mark_cleanup_swept(id, fu17_counts(0, 0, 9, 0), git_db.get_connection())
                .await
                .unwrap()
        );
        let mut budget = SWEEP_STATEMENT_BUDGET;
        assert_eq!(
            sweep_ledger_row(&git_db, &stale, "loser", &mut budget)
                .await
                .unwrap(),
            RowSweep::Swept
        );
        assert_eq!(
            fu17_objects(&storage, repo_id).await,
            0,
            "the sweep itself ran"
        );
        assert!(fu17_audit(&storage, repo_id, "swept").await.is_empty());
        assert_eq!(
            fu17_ledger(&storage, id).await.rows_deleted,
            Some(fu17_counts(0, 0, 9, 0)),
            "the winner's counts stand"
        );
    }

    #[tokio::test]
    async fn fu17_budget_exhausted_between_rows() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let git_db = storage.git_db_storage();
        let path = "/third-party/fu17-between";
        // Row 1 needs exactly the whole budget; row 2 is next in line.
        let (id1, repo1) = (generate_id(), generate_id());
        git_db
            .insert_cleanup_in_txn(id1, path, repo1, "anonymous", git_db.get_connection())
            .await
            .unwrap();
        let base = generate_id();
        fu17_exec(
            &storage,
            &format!(
                "INSERT INTO git_blob (id, repo_id, blob_id, name, size, created_at, pack_id, file_path, pack_offset, is_delta_in_pack) \
                 SELECT {base} + g, {repo1}, 'e' || lpad(g::text, 39, '0'), NULL, 0, now(), '', '', 0, false \
                 FROM generate_series(1, 100000) g"
            ),
        )
        .await;
        fu17_exec(&storage, "ANALYZE git_blob").await;
        let id2 = id1 + 1;
        let repo2 = fu17_pending_row(&storage, id2, path).await;

        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Pending {
                repo_id: repo2,
                cleanup_id: id2
            }
        );
        let row1 = fu17_ledger(&storage, id1).await;
        assert_eq!(
            row1.state,
            CleanupState::Swept,
            "exactly 100 statements finish row 1"
        );
        assert_eq!(row1.rows_deleted, Some(fu17_counts(0, 0, 100_000, 0)));
        assert_eq!(fu17_objects(&storage, repo1).await, 0);
        let row2 = fu17_ledger(&storage, id2).await;
        assert_eq!(row2.state, CleanupState::Detached);
        assert_eq!(row2.rows_deleted, None, "no budget left: no progress write");
        assert_eq!(fu17_objects(&storage, repo2).await, 1);

        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(fu17_ledger(&storage, id2).await.state, CleanupState::Swept);
        assert_eq!(fu17_objects(&storage, repo2).await, 0);
    }

    #[tokio::test]
    async fn fu17_b3_refusal_surfaces_typed_error() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-b3";
        let parent = fu17_mount(&storage, path).await;
        seed_import_repo_with_main_tip(&storage, "/third-party/fu17-b3/child").await;
        // Past the entry's pre-check (a child registered in between): B3's
        // own re-check refuses and the refusal reaches the caller typed.
        let err = detach_import_repo(&storage, disabled_cache().await, parent.repo_id, path, None)
            .await
            .unwrap_err()
            .to_string();
        assert!(err.starts_with("IMPORT_REPO_HAS_CHILDREN"), "{err}");
        assert!(
            storage
                .git_db_storage()
                .find_git_repo_exact_match(path)
                .await
                .unwrap()
                .is_some_and(|row| row.id == parent.repo_id)
        );
        assert_eq!(
            fu17_count(
                &storage,
                &format!(
                    "SELECT count(*) AS n FROM import_repo_cleanups WHERE repo_id = {}",
                    parent.repo_id
                )
            )
            .await,
            0
        );
        assert_eq!(
            fu17_count(
                &storage,
                "SELECT count(*) AS n FROM push_queue WHERE status = 'Failed'"
            )
            .await,
            1,
            "the refused round is a Failed queue row"
        );
    }

    /// One budget of 100 statements per request, shared by the request's own
    /// detach and the older rows of the path it resumes.
    #[tokio::test]
    async fn fu17_budget_shared_with_older_rows() {
        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-shared";
        // The fresh repository costs exactly 90 statements (one commit batch,
        // one tree batch, 88 blob batches for 87 501 blobs); 11 older rows of
        // one blob each follow: 10 fit the request, the 11th does not.
        let fresh = fu17_mount(&storage, path).await;
        let base = generate_id();
        fu17_exec(
            &storage,
            &format!(
                "INSERT INTO git_blob (id, repo_id, blob_id, name, size, created_at, pack_id, file_path, pack_offset, is_delta_in_pack) \
                 SELECT {base} + g, {}, 'd' || lpad(g::text, 39, '0'), NULL, 0, now(), '', '', 0, false \
                 FROM generate_series(1, 87500) g",
                fresh.repo_id
            ),
        )
        .await;
        fu17_exec(&storage, "ANALYZE git_blob").await;
        let ledger_base = generate_id();
        let mut older = Vec::new();
        for i in 1..=11 {
            older.push(fu17_pending_row(&storage, ledger_base + i, path).await);
        }

        let RemoveOutcome::Removed {
            repo_id,
            cleanup_id,
        } = fu17_remove(&storage, path, None, None).await.unwrap()
        else {
            panic!("expected Removed");
        };
        assert_eq!(repo_id, fresh.repo_id);
        let own = fu17_ledger(&storage, cleanup_id).await;
        assert_eq!(own.state, CleanupState::Swept);
        assert_eq!(own.rows_deleted, Some(fu17_counts(1, 1, 87_501, 0)));
        for i in 1..=10 {
            assert_eq!(
                fu17_ledger(&storage, ledger_base + i).await.state,
                CleanupState::Swept,
                "{i}"
            );
        }
        assert_eq!(
            fu17_ledger(&storage, ledger_base + 11).await.state,
            CleanupState::Detached,
            "the 100th statement went to the 10th older row"
        );
        assert_eq!(fu17_objects(&storage, older[10]).await, 1);
        assert_eq!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Absent
        );
        assert_eq!(
            fu17_ledger(&storage, ledger_base + 11).await.state,
            CleanupState::Swept
        );
        assert_eq!(fu17_objects(&storage, older[10]).await, 0);
    }

    /// The repository disappears between the entry's write-free pre-check and
    /// B3 (here: a concurrent delete of its row, which B3's row lock waits
    /// for): the detach round is `Done` without a ledger row, and the entry
    /// answers from the path's ledger.
    #[tokio::test]
    async fn fu17_detach_lost_race_falls_back_to_ledger() {
        use sea_orm::{ConnectionTrait, DbBackend, Statement, TransactionTrait};

        use crate::callisto::import_repo_cleanups::CleanupState;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu17-lost-race";
        let live = fu17_mount(&storage, path).await;
        let older = generate_id();
        let older_repo = fu17_pending_row(&storage, older, path).await;
        let rounds = format!("SELECT count(*) AS n FROM push_queue WHERE path = '{path}'");
        let before = fu17_count(&storage, &rounds).await;

        let conn = storage.git_db_storage().get_connection().clone();
        let deleting = conn.begin().await.unwrap();
        deleting
            .execute_unprepared(&format!("DELETE FROM git_repo WHERE id = {}", live.repo_id))
            .await
            .unwrap();
        let entry_storage = storage.clone();
        let removing =
            tokio::spawn(async move { fu17_remove(&entry_storage, path, None, None).await });
        let mut waited = false;
        for _ in 0..200 {
            // Inside a transaction `pg_stat_activity` is a snapshot taken at
            // its first read: discard it before every poll.
            deleting
                .execute_unprepared("SELECT pg_stat_clear_snapshot()")
                .await
                .unwrap();
            let row = deleting
                .query_one_raw(Statement::from_string(
                    DbBackend::Postgres,
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity \
                     WHERE datname = current_database() AND wait_event_type = 'Lock' \
                     AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) AS v",
                ))
                .await
                .unwrap()
                .unwrap();
            if row.try_get::<bool>("", "v").unwrap() {
                waited = true;
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        assert!(waited, "B3 waits on the row being deleted");
        deleting.commit().await.unwrap();

        assert_eq!(
            removing.await.unwrap().unwrap(),
            RemoveOutcome::Absent,
            "nothing detached: the ledger answers"
        );
        assert_eq!(
            fu17_count(
                &storage,
                &format!(
                    "SELECT count(*) AS n FROM import_repo_cleanups WHERE repo_id = {}",
                    live.repo_id
                )
            )
            .await,
            0
        );
        assert_eq!(fu17_count(&storage, &rounds).await, before + 1);
        assert_eq!(
            fu17_count(
                &storage,
                &format!("{rounds} AND status = 'Done' AND kind = 'attach'")
            )
            .await,
            before + 1,
            "the detach round is Done"
        );
        assert_eq!(
            fu17_ledger(&storage, older).await.state,
            CleanupState::Swept
        );
        assert_eq!(fu17_objects(&storage, older_repo).await, 0);
    }

    // ---------------------------------------------------------------------
    // plan-20260923 FU-18: the receive-pack write fence.
    // ---------------------------------------------------------------------

    async fn fu18_import_repo(
        storage: &Storage,
        repo: &Repo,
        commands: Vec<RefCommand>,
    ) -> ImportRepo {
        ImportRepo {
            storage: storage.clone(),
            repo: repo.clone(),
            command_list: Mutex::new(commands),
            git_object_cache: disabled_cache().await,
            receive_pack_extra_timings_ms: Mutex::new(vec![]),
        }
    }

    /// A registered repository with `main` mounted at `path`; its tip.
    async fn fu18_mount(storage: &Storage, path: &str) -> (Repo, String) {
        let (repo, c1, create) = seed_import_repo_with_main_tip(storage, path).await;
        fu13_push(storage, &repo, vec![create]).await.unwrap();
        (repo, c1.id.to_string())
    }

    fn fu18_removed(path: &str) -> String {
        ImportRepoError::Removed {
            path: path.to_owned(),
        }
        .to_string()
    }

    async fn fu18_file_paths(storage: &Storage, repo_id: i64) -> Vec<(String, String)> {
        use sea_orm::{ConnectionTrait, DbBackend, Statement};
        storage
            .git_db_storage()
            .get_connection()
            .query_all_raw(Statement::from_string(
                DbBackend::Postgres,
                format!(
                    "SELECT blob_id, file_path FROM git_blob WHERE repo_id = {repo_id} ORDER BY blob_id"
                ),
            ))
            .await
            .unwrap()
            .iter()
            .map(|row| {
                (
                    row.try_get("", "blob_id").unwrap(),
                    row.try_get("", "file_path").unwrap(),
                )
            })
            .collect()
    }

    #[tokio::test]
    async fn fu18_receive_pack_writes_fenced() {
        use crate::jupiter::storage::git_db_storage::import_fence_support::import_refs_count;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let git_db = storage.git_db_storage();
        let conn = git_db.get_connection().clone();
        let path = "/third-party/fu18-rp";
        let (repo, c1) = fu18_mount(&storage, path).await;
        let branch = |old: &str, new: &str, name: &str| {
            RefCommand::new(old.to_owned(), new.to_owned(), name.to_owned())
        };
        // While live: a delete-only round (Done, replayable later) and a tag.
        fu13_push(
            &storage,
            &repo,
            vec![branch(ZERO_ID, &c1, "refs/heads/topic")],
        )
        .await
        .unwrap();
        fu13_push(
            &storage,
            &repo,
            vec![branch(&c1, ZERO_ID, "refs/heads/topic")],
        )
        .await
        .unwrap();
        let ir = fu18_import_repo(&storage, &repo, vec![]).await;
        ir.update_refs(&branch(ZERO_ID, &c1, "refs/tags/v1"))
            .await
            .unwrap();

        // Detached, not swept: the objects are still there.
        let cleanup_id =
            detach_import_repo(&storage, disabled_cache().await, repo.repo_id, path, None)
                .await
                .unwrap()
                .expect("cleanup id");
        let root = fu17_root(&storage).await;
        let file_paths = fu18_file_paths(&storage, repo.repo_id).await;
        let audits = format!(
            "SELECT count(*) AS n FROM audit_logs WHERE target_id = {}",
            repo.repo_id
        );
        let audit_rows = fu17_count(&storage, &audits).await;
        let rounds = "SELECT count(*) AS n FROM push_queue";
        let removed = fu18_removed(path);

        // Tag writes, one transaction each.
        for tag in [
            branch(ZERO_ID, &c1, "refs/tags/v2"),
            branch(&c1, &"2".repeat(40), "refs/tags/v1"),
            branch(&c1, ZERO_ID, "refs/tags/v1"),
        ] {
            assert_eq!(ir.update_refs(&tag).await.unwrap_err().to_string(), removed);
        }
        // A fresh delete-only round reaches B3's fence.
        assert_eq!(
            fu13_push(
                &storage,
                &repo,
                vec![branch(&c1, ZERO_ID, "refs/heads/main")]
            )
            .await
            .unwrap_err(),
            removed
        );
        // The replay of the Done delete-only round answers without B3.
        let before = fu17_count(&storage, rounds).await;
        assert_eq!(
            fu13_push(
                &storage,
                &repo,
                vec![branch(&c1, ZERO_ID, "refs/heads/topic")]
            )
            .await
            .unwrap_err(),
            removed
        );
        assert_eq!(fu17_count(&storage, rounds).await, before, "no new round");
        // A stale first mount of another branch.
        assert_eq!(
            fu13_push(
                &storage,
                &repo,
                vec![branch(ZERO_ID, &c1, "refs/heads/topic2")]
            )
            .await
            .unwrap_err(),
            removed
        );
        // The file_path step: pre-check and the fenced chunk writer.
        let finalize =
            fu18_import_repo(&storage, &repo, vec![branch(&c1, &c1, "refs/heads/main")]).await;
        assert_eq!(
            finalize
                .traverses_tree_and_update_filepath()
                .await
                .unwrap_err()
                .to_string(),
            removed
        );
        let readme = Blob::from_content("hello from import repo").id.to_string();
        assert_eq!(
            git_db
                .update_import_blob_filepaths_fenced(repo.repo_id, path, vec![(readme, "x".into())])
                .await
                .unwrap_err()
                .to_string(),
            removed
        );

        assert_eq!(import_refs_count(&conn, repo.repo_id).await, 0);
        assert_eq!(
            fu17_root(&storage).await,
            root,
            "the leaf is not mounted again"
        );
        assert_eq!(fu17_count(&storage, &audits).await, audit_rows);
        assert_eq!(fu18_file_paths(&storage, repo.repo_id).await, file_paths);

        // Swept: the objects are gone, the file_path step still answers
        // REMOVED instead of failing on a missing commit.
        assert!(matches!(
            fu17_remove(&storage, path, None, Some(cleanup_id)).await.unwrap(),
            RemoveOutcome::Removed { repo_id, .. } if repo_id == repo.repo_id
        ));
        assert_eq!(fu17_objects(&storage, repo.repo_id).await, 0);
        assert_eq!(
            finalize
                .traverses_tree_and_update_filepath()
                .await
                .unwrap_err()
                .to_string(),
            removed
        );
    }

    #[tokio::test]
    async fn fu18_tag_lock_serializes_with_detach() {
        use sea_orm::TransactionTrait;

        use crate::jupiter::storage::git_db_storage::import_fence_support::{
            blocked_by_me, import_refs_count, park_detach, single_connection,
        };

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let git_db = storage.git_db_storage();
        let conn = git_db.get_connection().clone();

        // The tag first: the detach waits for it, then deletes the tag with
        // the repository's other refs.
        let path = "/third-party/fu18-tag";
        let (repo, c1) = fu18_mount(&storage, path).await;
        let ir = fu18_import_repo(&storage, &repo, vec![]).await;
        let tag = conn.begin().await.unwrap();
        assert!(
            ir.write_tag_ref_in_txn(
                &RefCommand::new(ZERO_ID.to_owned(), c1.clone(), "refs/tags/held".to_owned()),
                &tag,
            )
            .await
            .unwrap()
        );
        let detach_storage = storage.clone();
        let repo_id = repo.repo_id;
        let detaching = tokio::spawn(async move {
            detach_import_repo(
                &detach_storage,
                disabled_cache().await,
                repo_id,
                "/third-party/fu18-tag",
                None,
            )
            .await
        });
        assert!(
            blocked_by_me(&tag, false).await,
            "the detach waits on the tag"
        );
        tag.commit().await.unwrap();
        assert!(detaching.await.unwrap().unwrap().is_some());
        assert_eq!(import_refs_count(&conn, repo.repo_id).await, 0);
        assert!(
            git_db
                .find_git_repo_exact_match(path)
                .await
                .unwrap()
                .is_none()
        );

        // The detach first (parked at its import_refs delete): the tag waits
        // on it and then lands nothing.
        let path2 = "/third-party/fu18-tag2";
        let (repo2, c2) = fu18_mount(&storage, path2).await;
        let single = single_connection(&conn).await;
        let parked = park_detach(&single, repo2.repo_id).await;
        let detach_storage = storage.clone();
        let repo2_id = repo2.repo_id;
        let detaching = tokio::spawn(async move {
            detach_import_repo(
                &detach_storage,
                disabled_cache().await,
                repo2_id,
                "/third-party/fu18-tag2",
                None,
            )
            .await
        });
        assert!(
            blocked_by_me(&parked, false).await,
            "the detach parks at its import_refs delete"
        );
        let tag_storage = storage.clone();
        let tag_repo = repo2.clone();
        let tagging = tokio::spawn(async move {
            fu18_import_repo(&tag_storage, &tag_repo, vec![])
                .await
                .update_refs(&RefCommand::new(
                    ZERO_ID.to_owned(),
                    c2,
                    "refs/tags/late".to_owned(),
                ))
                .await
                .map_err(|e| e.to_string())
        });
        assert!(
            blocked_by_me(&parked, true).await,
            "the tag waits on the detach"
        );
        parked.commit().await.unwrap();
        assert!(detaching.await.unwrap().unwrap().is_some());
        assert_eq!(tagging.await.unwrap().unwrap_err(), fu18_removed(path2));
        assert_eq!(import_refs_count(&conn, repo2.repo_id).await, 0);
    }

    #[tokio::test]
    async fn fu18_unpack_refusal_keeps_code() {
        use git_internal::hash::ObjectHash;
        use tokio::sync::mpsc::unbounded_channel;

        use crate::jupiter::storage::git_db_storage::import_fence_support::object_counts;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu18-unpack";
        let (repo, _) = fu18_mount(&storage, path).await;
        assert!(matches!(
            fu17_remove(&storage, path, None, None).await.unwrap(),
            RemoveOutcome::Removed { .. }
        ));
        // A stale unpack: the batch is refused with its stable code, not
        // wrapped as a generic save failure.
        let ir = Arc::new(fu18_import_repo(&storage, &repo, vec![]).await);
        let (entries, rx) = unbounded_channel();
        let (_pack_ids, rx_pack) = unbounded_channel::<ObjectHash>();
        entries
            .send(MetaAttached {
                inner: Blob::from_content("fu18 unpack").into(),
                meta: EntryMeta::new(),
            })
            .unwrap();
        drop(entries);
        let refused = ir.receiver_handler(rx, rx_pack).await.unwrap_err();
        assert!(
            matches!(
                refused,
                MegaError::ImportRepo(ImportRepoError::Removed { .. })
            ),
            "{refused:?}"
        );
        assert_eq!(refused.to_string(), fu18_removed(path));
        assert_eq!(
            object_counts(storage.git_db_storage().get_connection(), repo.repo_id).await,
            [0, 0, 0, 0]
        );
    }

    #[tokio::test]
    async fn fu18_filepath_errors_not_panics() {
        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let readme = Blob::from_content("hello from import repo").id.to_string();

        // Live and complete: the step writes as before.
        let (live, c1) = fu18_mount(&storage, "/third-party/fu18-fp-live").await;
        let main = |old: &str, new: &str| {
            RefCommand::new(old.to_owned(), new.to_owned(), "refs/heads/main".to_owned())
        };
        fu18_import_repo(&storage, &live, vec![main(&c1, &c1)])
            .await
            .traverses_tree_and_update_filepath()
            .await
            .unwrap();
        assert!(
            fu18_file_paths(&storage, live.repo_id)
                .await
                .contains(&(readme.clone(), "README.md".to_owned()))
        );

        // Live but the head commit is unknown: an error naming it, no panic.
        let (repo, c1) = fu18_mount(&storage, "/third-party/fu18-fp").await;
        let unknown = "e".repeat(40);
        let missing = fu18_import_repo(&storage, &repo, vec![main(&c1, &unknown)])
            .await
            .traverses_tree_and_update_filepath()
            .await
            .unwrap_err();
        assert!(matches!(missing, MegaError::NotFound(_)), "{missing:?}");
        assert!(missing.to_string().contains(&unknown), "{missing}");

        // Live, the head commit present but a tree missing (the root, then a
        // subtree): errors naming the tree, no panic.
        let (broken, b1) = fu18_mount(&storage, "/third-party/fu18-fp-trees").await;
        let ghost = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Blob,
            id: Blob::from_content("fu18 ghost").id,
            name: "ghost.txt".to_string(),
        }])
        .unwrap();
        let root = Tree::from_tree_items(vec![TreeItem {
            mode: TreeItemMode::Tree,
            id: ghost.id,
            name: "sub".to_string(),
        }])
        .unwrap();
        let with_ghost = Commit::from_tree_id(root.id, vec![], "fu18 ghost subtree");
        storage
            .import_service
            .save_entry(
                broken.repo_id,
                &broken.repo_path,
                vec![
                    MetaAttached {
                        inner: root.into(),
                        meta: EntryMeta::new(),
                    },
                    MetaAttached {
                        inner: with_ghost.clone().into(),
                        meta: EntryMeta::new(),
                    },
                ],
            )
            .await
            .unwrap();
        let subtree = fu18_import_repo(
            &storage,
            &broken,
            vec![main(&b1, &with_ghost.id.to_string())],
        )
        .await
        .traverses_tree_and_update_filepath()
        .await
        .unwrap_err();
        assert!(matches!(subtree, MegaError::NotFound(_)), "{subtree:?}");
        assert!(
            subtree.to_string().contains(&ghost.id.to_string()),
            "{subtree}"
        );
        let b1_tree = Commit::from_git_model(
            storage
                .git_db_storage()
                .get_commit_by_hash(broken.repo_id, &b1)
                .await
                .unwrap()
                .unwrap(),
        )
        .tree_id
        .to_string();
        fu17_exec(
            &storage,
            &format!(
                "DELETE FROM git_tree WHERE repo_id = {} AND tree_id = '{b1_tree}'",
                broken.repo_id
            ),
        )
        .await;
        let root_missing = fu18_import_repo(&storage, &broken, vec![main(&b1, &b1)])
            .await
            .traverses_tree_and_update_filepath()
            .await
            .unwrap_err();
        assert!(
            matches!(root_missing, MegaError::NotFound(_)),
            "{root_missing:?}"
        );
        assert!(
            root_missing.to_string().contains(&b1_tree),
            "{root_missing}"
        );

        // Detached: a missing object reads as REMOVED.
        detach_import_repo(
            &storage,
            disabled_cache().await,
            repo.repo_id,
            &repo.repo_path,
            None,
        )
        .await
        .unwrap()
        .expect("cleanup id");
        let ir = fu18_import_repo(&storage, &repo, vec![]).await;
        assert_eq!(
            ir.removed_or(MegaError::NotFound("tree x".into()))
                .await
                .to_string(),
            fu18_removed(&repo.repo_path)
        );

        // Detached: the step answers before reading any object. With the
        // commit and tree tables locked by another transaction, a read would
        // wait; the liveness check reads only `git_repo`.
        use sea_orm::{ConnectionTrait, TransactionTrait};
        let conn = storage.git_db_storage().get_connection().clone();
        let holder = conn.begin().await.unwrap();
        holder
            .execute_unprepared("LOCK TABLE git_commit, git_tree IN ACCESS EXCLUSIVE MODE")
            .await
            .unwrap();
        let finalize = fu18_import_repo(&storage, &repo, vec![main(&c1, &c1)]).await;
        let answered = tokio::time::timeout(
            std::time::Duration::from_secs(5),
            finalize.traverses_tree_and_update_filepath(),
        )
        .await;
        holder.rollback().await.unwrap();
        assert_eq!(
            answered
                .expect("no object read before the liveness check")
                .unwrap_err()
                .to_string(),
            fu18_removed(&repo.repo_path)
        );
    }

    #[test]
    fn fu18_attach_refusal_rebuilds_removed() {
        let payload = AttachPayload {
            op: AttachOp::Attach,
            repo_id: 1,
            repo_path: "/third-party/x".to_owned(),
            commands: vec![],
        };
        let refused = super::attach_refusal(&payload, 9, &fu18_removed("/third-party/x"));
        assert!(
            matches!(
                refused,
                MegaError::ImportRepo(ImportRepoError::Removed { ref path })
                    if path == "/third-party/x"
            ),
            "{refused:?}"
        );
    }

    /// The repository goes away after the step's liveness check but before
    /// its object reads (here: while they wait on a table lock): the missing
    /// commit reads as REMOVED, not as a missing object.
    #[tokio::test]
    async fn fu18_filepath_removed_between_check_and_reads() {
        use sea_orm::{ConnectionTrait, TransactionTrait};

        use crate::jupiter::storage::git_db_storage::import_fence_support::blocked_by_me;

        let temp = tempfile::tempdir().unwrap();
        let storage = wired_storage_with_monorepo(&temp).await;
        let path = "/third-party/fu18-fp-race";
        let (repo, c1) = fu18_mount(&storage, path).await;
        let conn = storage.git_db_storage().get_connection().clone();
        let holder = conn.begin().await.unwrap();
        holder
            .execute_unprepared("LOCK TABLE git_commit IN ACCESS EXCLUSIVE MODE")
            .await
            .unwrap();
        let step_storage = storage.clone();
        let step_repo = repo.clone();
        let step = tokio::spawn(async move {
            let head = RefCommand::new(c1.clone(), c1, "refs/heads/main".to_owned());
            fu18_import_repo(&step_storage, &step_repo, vec![head])
                .await
                .traverses_tree_and_update_filepath()
                .await
                .map_err(|e| e.to_string())
        });
        assert!(
            blocked_by_me(&holder, false).await,
            "the step passed its liveness check and waits on the commit read"
        );
        // What a detach and a sweep delete, committed while the step waits.
        for sql in [
            format!("DELETE FROM git_repo WHERE id = {}", repo.repo_id),
            format!("DELETE FROM git_commit WHERE repo_id = {}", repo.repo_id),
        ] {
            holder.execute_unprepared(&sql).await.unwrap();
        }
        holder.commit().await.unwrap();
        assert_eq!(step.await.unwrap().unwrap_err(), fu18_removed(path));
    }
}
