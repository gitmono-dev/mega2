use std::{
    collections::{HashMap, HashSet},
    path::PathBuf,
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
    },
};

use async_trait::async_trait;
use futures::{StreamExt, TryStreamExt};
use git_internal::{
    errors::GitError,
    hash::{HashKind, ObjectHash},
    internal::{
        metadata::{EntryMeta, MetaAttached},
        object::{
            ObjectTrait,
            blob::Blob,
            commit::Commit,
            tree::{Tree, TreeItemMode},
            types::ObjectType,
        },
        pack::{encode::PackEncoder, entry::Entry},
    },
};
use sea_orm::{DatabaseTransaction, TransactionTrait};
use tokio::{
    sync::{RwLock, Semaphore, mpsc},
    task::JoinSet,
};
use tokio_stream::wrappers::ReceiverStream;
use tokio_util::sync::CancellationToken;

use crate::{
    callisto::{mega_commit, mega_tree, sea_orm_active_enums::RefTypeEnum},
    ceres::{
        api_service::{cache::GitObjectCache, mono_api_service::MonoApiService},
        code_edit::{model::collect_cl_chain, on_push::OnpushCodeEdit},
        merge_checker::MAX_CL_CHAIN_COMMITS,
        model::change_list::ClDiffFile,
        pack::{
            PackStreamError, RepoHandler, ReportedPackStream,
            api_tip_lander::{land_api_tip_push, trunk_nff_align_message},
            bounded_encoder::{
                BlobBudget, BoundedEncodeCompletion, BoundedPackEncoder, BudgetedEntry,
                EncodeBudgetTracker, PACK_ENTRY_QUEUE_SLOTS, PACK_FOLD_CONCURRENCY,
                PACK_MAX_BLOB_BYTES, PACK_MAX_ENCODE_BYTES, PACK_MAX_INFLIGHT_BLOB_BYTES,
                PACK_OUTPUT_QUEUE_SLOTS,
            },
            encode_commit_pack, encode_commit_trees_pack, path_policy,
            push_chain::{self, PushChain, PushChainResolution},
        },
        protocol::import_refs::{CommandType, RefCommand, Refs},
    },
    common::{
        errors::{MegaError, PathPolicyError},
        utils::{MEGA_BRANCH_NAME, is_protocol_zero_id},
    },
    config::PushPolicy,
    contract::policy::notify::{
        authz_barrier_enabled, authz_blob_id, mark_authz_dirty_and_compensate,
        notify_authz_changed_best_effort,
    },
    jupiter::{
        service::push_queue_service::PushPayload,
        storage::{
            Storage, base_storage::StorageConnector, blob_path_index::BlobPathIndexMode,
            mono_storage::MonoStorage,
        },
        utils::converter::{
            FromMegaModel, commit_from_mega_model_with_kind, tree_from_mega_model_with_kind,
        },
    },
};
#[rustfmt::skip]
use crate::orbit_api::{error::IoOrbitError, object_storage::MultiObjectByteStream};

pub struct Monorepo {
    pub storage: Storage,
    pub git_object_cache: Arc<GitObjectCache>,
    pub path: PathBuf,
    pub base_branch: String,
    /// Object ids of every commit the current unpack delivered (presence).
    /// Drives the ADR-MC-05 no-op split and the "pack carries the ref target"
    /// fail-closed check — presence, not newness, keeps rejections sticky for
    /// a retried push whose objects are already stored. base/tip never derive
    /// from pack arrival order (GC-MC-13); the [`PushChain`](crate::ceres::pack::push_chain::PushChain)
    /// is built from `command_list` plus these sets at finalize.
    pub pack_commit_ids: Mutex<HashSet<String>>,
    /// The subset of `pack_commit_ids` that was absent from storage at unpack
    /// time (Codex R1 P1-1). Bounds the fork-point walk in
    /// [`PushChain::resolve`]: a pack may redundantly carry server-known
    /// ancestors, and only newly introduced commits extend the chain.
    pub new_commit_ids: Mutex<HashSet<String>>,
    /// ADR-MC-05 no-op notice set by `build_push_chain`; read by the protocol
    /// layer via `receive_pack_notice` after a successful finalize.
    pub no_op_notice: Mutex<Option<String>>,
    /// Resolved push chains keyed by `new_id` (MC01-R1 P2-2): each branch
    /// command's chain is built once per receive-pack — a single-commit push
    /// costs exactly one DB read and logs the ADR-MC-05 notice once.
    pub push_chain_cache: Mutex<HashMap<String, Option<PushChain>>>,
    pub cl_link: Arc<RwLock<Option<String>>>,
    pub username: Option<String>,
    /// Ref commands for this push (same role as on [`ImportRepo`](crate::ceres::pack::import_repo::ImportRepo)).
    pub command_list: Mutex<Vec<RefCommand>>,
}

/// ADR-TP-18: after a squash (or any landed tip the client is not based on),
/// refusals tell the client how to align. Real `git push` without fetch+reset
/// either NFF-fails in B3 (`old_id` mismatch) or fails chain validation when
/// the client force-sends a history that does not include the squash.
fn trunk_align_finalize_err(err: MegaError) -> MegaError {
    let raw = err.to_string();
    let aligned = trunk_nff_align_message(&raw);
    if aligned == raw {
        return err;
    }
    let inner = aligned.strip_prefix("Other error: ").unwrap_or(&aligned);
    MegaError::Other(inner.to_owned())
}

#[async_trait]
impl RepoHandler for Monorepo {
    fn is_monorepo(&self) -> bool {
        true
    }

    fn object_hash_kind(&self) -> Result<HashKind, MegaError> {
        self.storage.config().monorepo.object_hash_kind()
    }

    fn save_entry_concurrency(&self) -> usize {
        self.storage.config().pack.save_entry_concurrency
    }

    fn sync_commands_after_unpack(&self, commands: &[RefCommand]) {
        *self
            .command_list
            .lock()
            .expect("command_list lock poisoned") = commands.to_vec();
    }

    fn receive_pack_notice(&self) -> Option<String> {
        self.no_op_notice
            .lock()
            .expect("no_op_notice lock poisoned")
            .clone()
    }

    /// Codex R3 P1: Monorepo binds the accepted chain's newly introduced
    /// commits in its post-push pipeline; the protocol layer must not re-upsert
    /// the tip (an empty-pack idempotent re-push or a known-tip push would
    /// otherwise clobber the existing binding).
    fn bind_tip_after_receive(&self) -> bool {
        false
    }

    async fn refs_with_head_hash(&self) -> Result<(String, Vec<Refs>), MegaError> {
        let path = self
            .path
            .to_str()
            .ok_or_else(|| MegaError::Other("repository path is not valid UTF-8".into()))?;
        let trunk = self.storage.config().monorepo.push_policy == PushPolicy::Trunk;
        let refs: Vec<Refs> = super::materialize::materialize_path_refs(&self.storage, path)
            .await?
            .into_iter()
            .filter(|r| !trunk || !r.is_cl)
            .map(Into::into)
            .collect();
        self.find_head_hash(refs)
    }

    async fn finalize_receive_pack(&self) -> Result<(), MegaError> {
        let trunk = self.storage.config().monorepo.push_policy == PushPolicy::Trunk;
        let result = async {
            self.validate_incoming_push().await?;
            if trunk {
                self.finalize_trunk_push().await
            } else {
                self.persist_mono_branch_cl_mega_refs_transaction().await?;
                self.run_mono_post_push_pipeline().await
            }
        }
        .await;
        if trunk {
            result.map_err(trunk_align_finalize_err)
        } else {
            result
        }
    }

    async fn save_entry(
        &self,
        entry_list: Vec<MetaAttached<Entry, EntryMeta>>,
    ) -> Result<(), MegaError> {
        // ADR-MC-06: object `commit_id` attribution = the push chain tip, i.e.
        // the branch command's `new_id` ("the chain tip of the push that last
        // touched the object on this path") — derived from the ref commands
        // alone, independent of pack arrival order (MC01-R2 P1-2; safety
        // analysis on `push_chain::attribution_commit_id`). Live reader: the
        // file browser's "last commit" column (`item_to_commit_map` →
        // `preview_router::get_tree_commit_info`) — exactly correct under the
        // single-commit-per-push constraint, an approximate value once MC-06
        // opens multi-commit pushes (recorded in ADR-MC-06 / DEFER-MC-03).
        //
        // Codex R1 P1-2: no commit binding here — unpack runs before chain
        // validation, so binding here would let a rejected push upsert
        // `commit_auths` (overwriting existing bindings' usernames). Bindings
        // are written post-finalize for the accepted chain only (see
        // `run_mono_post_push_pipeline`).
        let commit_id = push_chain::attribution_commit_id(
            &self
                .command_list
                .lock()
                .expect("command_list lock poisoned"),
        );
        self.storage
            .mono_service
            .save_entry(&commit_id, entry_list)
            .await?;
        Ok(())
    }

    async fn update_pack_id(&self, temp_pack_id: &str, pack_id: &str) -> Result<(), MegaError> {
        let storage = self.storage.mono_storage();
        storage.update_pack_id(temp_pack_id, pack_id).await
    }

    async fn check_entry(&self, entry: &Entry) -> Result<(), GitError> {
        // MC-06: multi-commit packs are admitted. Commit entries are only
        // recorded here; consistency with the ref update is enforced at
        // finalize — `PushChain::resolve` fail-closes when the pack does not
        // carry the ref update target, and `PushChain::validate` (MC-03) gates
        // the chain before any ref/CL mutation. Objects of a rejected push
        // stay harmless: `batch_save_model` is insert-only (on-conflict
        // do-nothing), so pre-existing rows are untouched and new rows are
        // unreachable garbage (MC01-R2 P2-B accepted limitation: early-flushed
        // batches of a failed push may keep tip attribution until DEFER-MC-03).
        if entry.obj_type == ObjectType::Commit {
            let hash = entry.hash.to_string();
            self.pack_commit_ids
                .lock()
                .expect("pack_commit_ids lock poisoned")
                .insert(hash.clone());
            // Codex R1 P1-1: only commits absent from storage count as newly
            // introduced — packs may redundantly carry server-known ancestors,
            // and the fork-point walk must not extend the chain past the true
            // fork point. Fail closed on a storage error (newness is
            // undecidable then).
            let known = self
                .storage
                .mono_storage()
                .get_commit_by_hash(&hash)
                .await
                .map_err(|e| {
                    GitError::CustomError(format!("commit existence check failed for {hash}: {e}"))
                })?
                .is_some();
            if !known {
                self.new_commit_ids
                    .lock()
                    .expect("new_commit_ids lock poisoned")
                    .insert(hash);
            }
        }
        Ok(())
    }

    async fn full_pack(&self, want: Vec<String>) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        self.incremental_pack(want, Vec::new()).await
    }

    fn supports_shallow_fetch(&self) -> bool {
        true
    }

    async fn shallow_pack(
        &self,
        want: Vec<String>,
        depth: u32,
        _deepen_relative: bool,
    ) -> Result<(ReceiverStream<Vec<u8>>, Vec<String>), GitError> {
        let hash_kind = self.object_hash_kind()?;
        let channel_message_size = self.storage.config().pack.channel_message_size;
        let storage = self.storage.mono_storage();

        let want_commits: Vec<Commit> = storage
            .get_commits_by_hashes(&want)
            .await?
            .into_iter()
            .map(|model| commit_from_mega_model_with_kind(model, hash_kind))
            .collect::<Result<Vec<_>, _>>()?;

        let mut shallow_commits: Vec<String> = Vec::new();
        let mut visited: HashSet<String> = want.iter().cloned().collect();
        let mut current_level: Vec<Commit> = want_commits.clone();
        let mut all_commits: Vec<Commit> = want_commits.clone();

        for level in 0..depth {
            let mut next_level: Vec<Commit> = Vec::new();
            for commit in &current_level {
                // Depth counts the wanted commit. Cut its parent edges at
                // the last included level, without packing the next level.
                if level + 1 == depth {
                    if !commit.parent_commit_ids.is_empty() {
                        shallow_commits.push(commit.id.to_string());
                    }
                    continue;
                }
                for p_commit_id in &commit.parent_commit_ids {
                    let p_id = p_commit_id.to_string();
                    if visited.insert(p_id.clone())
                        && let Some(model) = storage.get_commit_by_hash(&p_id).await?
                    {
                        let parent = commit_from_mega_model_with_kind(model, hash_kind)?;
                        next_level.push(parent.clone());
                        all_commits.push(parent);
                    }
                }
            }
            current_level = next_level;
        }

        let stream = encode_commit_pack(
            self,
            channel_message_size,
            hash_kind,
            all_commits,
            Vec::new(),
        )
        .await?;
        Ok((stream, shallow_commits))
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
        let hash_kind = self.object_hash_kind()?;
        if filter_spec != "blob:none" {
            return Err(GitError::CustomError(format!(
                "unsupported filter spec: {filter_spec}"
            )));
        }

        let mut want_clone = want.clone();
        let channel_message_size = self.storage.config().pack.channel_message_size;
        let storage = self.storage.mono_storage();

        let mut want_commits: Vec<Commit> = storage
            .get_commits_by_hashes(&want_clone)
            .await?
            .into_iter()
            .map(|model| commit_from_mega_model_with_kind(model, hash_kind))
            .collect::<Result<Vec<_>, _>>()?;
        if want_commits.is_empty() {
            return self.direct_object_pack(want).await;
        }
        let mut traversal_list: Vec<Commit> = want_commits.clone();

        while let Some(temp) = traversal_list.pop() {
            for p_commit_id in temp.parent_commit_ids {
                let p_commit_id = p_commit_id.to_string();

                if !have.contains(&p_commit_id) && !want_clone.contains(&p_commit_id) {
                    let parent: Commit = commit_from_mega_model_with_kind(
                        storage
                            .get_commit_by_hash(&p_commit_id)
                            .await?
                            .ok_or_else(|| {
                                MegaError::Other("native parent commit missing".into())
                            })?,
                        hash_kind,
                    )?;
                    want_commits.push(parent.clone());
                    want_clone.push(p_commit_id);
                    traversal_list.push(parent);
                }
            }
        }

        let have_commits = storage.get_commits_by_hashes(&have).await?;
        let have_tree_ids = have_commits.into_iter().map(|x| x.tree).collect::<Vec<_>>();
        let have_trees = if have_tree_ids.is_empty() {
            Vec::new()
        } else {
            self.get_trees_by_hashes(have_tree_ids).await?
        };

        encode_commit_trees_pack(
            self,
            channel_message_size,
            hash_kind,
            want_commits,
            have_trees,
        )
        .await
    }

    async fn incremental_pack(
        &self,
        want: Vec<String>,
        have: Vec<String>,
    ) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        let hash_kind = self.object_hash_kind()?;
        let mut want_clone = want.clone();
        let channel_message_size = self.storage.config().pack.channel_message_size;
        let storage = self.storage.mono_storage();

        let mut want_commits: Vec<Commit> = storage
            .get_commits_by_hashes(&want_clone)
            .await?
            .into_iter()
            .map(|model| commit_from_mega_model_with_kind(model, hash_kind))
            .collect::<Result<Vec<_>, _>>()?;
        if want_commits.is_empty() {
            return self.direct_object_pack(want).await;
        }
        let mut traversal_list: Vec<Commit> = want_commits.clone();

        // traverse commit's all parents to find the commit that client does not have
        while let Some(temp) = traversal_list.pop() {
            for p_commit_id in temp.parent_commit_ids {
                let p_commit_id = p_commit_id.to_string();

                if !have.contains(&p_commit_id) && !want_clone.contains(&p_commit_id) {
                    let parent: Commit = commit_from_mega_model_with_kind(
                        storage
                            .get_commit_by_hash(&p_commit_id)
                            .await?
                            .ok_or_else(|| {
                                MegaError::Other("native parent commit missing".into())
                            })?,
                        hash_kind,
                    )?;
                    want_commits.push(parent.clone());
                    want_clone.push(p_commit_id);
                    traversal_list.push(parent);
                }
            }
        }

        let have_commits = storage.get_commits_by_hashes(&have).await?;
        let have_tree_ids = have_commits.into_iter().map(|x| x.tree).collect::<Vec<_>>();
        let have_trees = if have_tree_ids.is_empty() {
            Vec::new()
        } else {
            self.get_trees_by_hashes(have_tree_ids).await?
        };

        encode_commit_pack(
            self,
            channel_message_size,
            hash_kind,
            want_commits,
            have_trees,
        )
        .await
    }

    async fn incremental_pack_reported(
        &self,
        want: Vec<String>,
        have: Vec<String>,
    ) -> Result<ReportedPackStream, GitError> {
        let hash_kind = self.object_hash_kind()?;
        validate_reported_pack_oids(hash_kind, &want, &have)?;
        let backend = Arc::new(MonorepoReportedBackend {
            storage: self.storage.clone(),
        });
        Ok(spawn_reported_pack_stream(
            backend,
            hash_kind,
            want,
            have,
            ReportedPackLimits::default_q6b(),
            #[cfg(test)]
            ReportedPackHooks::default(),
        ))
    }

    async fn get_trees_by_hashes(&self, hashes: Vec<String>) -> Result<Vec<Tree>, MegaError> {
        let hash_kind = self.object_hash_kind()?;
        self.storage
            .mono_storage()
            .get_trees_by_hashes(hashes)
            .await?
            .into_iter()
            .map(|model| tree_from_mega_model_with_kind(model, hash_kind))
            .collect()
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
            .mono_storage()
            .get_mega_blobs_by_hashes(hashes)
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
                        // TODO: Populate `crc32` once mono blob metadata exposes it.
                        // For now we set it to `None` because `get_mega_blobs_by_hashes` does
                        // not provide CRC32 information for monorepo-backed packs.
                        crc32: None,
                    },
                )
            })
            .collect::<HashMap<String, EntryMeta>>();

        Ok(map)
    }

    async fn update_refs(&self, refs: &RefCommand) -> Result<(), GitError> {
        if refs.ref_type == RefTypeEnum::Tag {
            // Monorepo product rule: tags are Web/API-only (docs/monorepo.md §2).
            // ImportRepo keeps client tag push; never silently write refs/tags/* here.
            Err(GitError::CustomError(
                "Monorepo rejects Git-client tag create/update/delete; use Web UI or /tags API"
                    .to_string(),
            ))
        } else {
            self.apply_cl_mega_ref_for_push_command(refs, None)
                .await
                .map_err(GitError::from)
        }
    }

    async fn check_commit_exist(&self, hash: &str) -> bool {
        self.storage
            .mono_storage()
            .get_commit_by_hash(hash)
            .await
            .ok()
            .flatten()
            .is_some()
    }

    async fn check_object_exist(&self, hash: &str) -> bool {
        self.storage
            .mono_storage()
            .object_exists(hash)
            .await
            .unwrap_or(false)
    }

    async fn check_default_branch(&self) -> bool {
        true
    }

    async fn traverses_tree_and_update_filepath(&self) -> Result<(), MegaError> {
        // Review morphology: sync C-segment with isolation (`indexed_push_id IS NULL`).
        let Some(cmd) = self.primary_branch_command() else {
            tracing::info!("Skipping file path update: no branch update in this push.");
            return Ok(());
        };
        let Some(chain) = self.build_push_chain(&cmd).await? else {
            // ADR-MC-05 no-op: nothing new to index.
            return Ok(());
        };
        let tip = chain.tip;
        let prefix = self.path.to_str().unwrap_or("/");

        tracing::info!(
            "Starting file path update for commit {} with root tree {}",
            tip.id,
            tip.tree_id
        );

        self.storage
            .mono_storage()
            .index_tree_blob_paths(&tip.tree_id.to_string(), prefix, BlobPathIndexMode::Review)
            .await
            .map_err(|e| {
                MegaError::Other(format!(
                    "Failed to update file paths for commit {}: {}",
                    tip.id, e
                ))
            })?;

        tracing::info!(
            "Successfully completed file path update for commit {}",
            tip.id
        );

        Ok(())
    }
}

impl Monorepo {
    async fn direct_object_pack(
        &self,
        want: Vec<String>,
    ) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        let hash_kind = self.object_hash_kind()?;
        let channel_message_size = self.storage.config().pack.channel_message_size;
        let storage = self.storage.mono_storage();

        let tree_models = storage
            .get_trees_by_hashes(want.clone())
            .await
            .map_err(|e| GitError::CustomError(format!("tree lookup failed: {e}")))?;
        let blob_models = storage
            .get_mega_blobs_by_hashes(want)
            .await
            .map_err(|e| GitError::CustomError(format!("blob lookup failed: {e}")))?;

        let obj_num = tree_models.len() + blob_models.len();
        if obj_num == 0 {
            return Err(GitError::CustomError(
                "requested objects were not found".to_owned(),
            ));
        }

        let trees = tree_models
            .into_iter()
            .map(|model| tree_from_mega_model_with_kind(model, hash_kind))
            .collect::<Result<Vec<_>, _>>()?;
        let blob_hashes = blob_models
            .iter()
            .map(|blob| blob.blob_id.clone())
            .collect::<Vec<_>>();
        let blob_meta = blob_models
            .into_iter()
            .map(|blob| {
                (
                    blob.blob_id.clone(),
                    EntryMeta {
                        pack_id: Some(blob.pack_id.clone()),
                        pack_offset: Some(blob.pack_offset as usize),
                        file_path: Some(blob.file_path.clone()),
                        is_delta: Some(blob.is_delta_in_pack),
                        crc32: None,
                    },
                )
            })
            .collect::<HashMap<_, _>>();

        let (entry_tx, entry_rx) = mpsc::channel(channel_message_size);
        let (stream_tx, stream_rx) = mpsc::channel(channel_message_size);
        let encoder = PackEncoder::new_with_hash_kind(hash_kind, obj_num, 0, stream_tx);
        let encoder_handle = encoder
            .encode_async(entry_rx)
            .await
            .map_err(|e| GitError::CustomError(format!("pack encode failed: {e}")))?;
        let sent_objects = AtomicUsize::new(0);

        for tree in trees {
            if let Err(e) = entry_tx
                .send(MetaAttached {
                    inner: tree.into(),
                    meta: EntryMeta::new(),
                })
                .await
            {
                encoder_handle.abort();
                return Err(GitError::CustomError(format!(
                    "pack tree entry send failed: {e}"
                )));
            }
            sent_objects.fetch_add(1, Ordering::SeqCst);
        }

        let default_meta = EntryMeta::default();
        let blobs = self.storage.git_service.get_objects_stream(blob_hashes);
        let blob_result = blobs
            .try_for_each_concurrent(16, |(_, stream, _)| {
                let entry_tx = entry_tx.clone();
                let blob_meta = &blob_meta;
                let default_meta = &default_meta;
                let sent_objects = &sent_objects;
                async move {
                    let data = stream
                        .try_fold(Vec::new(), |mut acc, bytes| async move {
                            acc.extend_from_slice(&bytes);
                            Ok(acc)
                        })
                        .await?;
                    let blob = Blob::from_content_bytes_with_kind(hash_kind, data)
                        .map_err(|_| IoOrbitError::Other("native blob hashing failed".into()))?;
                    let meta = blob_meta
                        .get(&blob.id.to_string())
                        .unwrap_or(default_meta)
                        .to_owned();
                    entry_tx
                        .send(MetaAttached {
                            inner: blob.into(),
                            meta,
                        })
                        .await
                        .map_err(|e| IoOrbitError::Other(format!("pack entry send failed: {e}")))?;
                    sent_objects.fetch_add(1, Ordering::SeqCst);

                    Ok(())
                }
            })
            .await;
        if let Err(e) = blob_result {
            encoder_handle.abort();
            return Err(GitError::CustomError(format!("blob stream failed: {e}")));
        }

        let sent = sent_objects.load(Ordering::SeqCst);
        if sent != obj_num {
            encoder_handle.abort();
            return Err(GitError::CustomError(format!(
                "pack object count mismatch: expected {obj_num}, sent {sent}"
            )));
        }

        drop(entry_tx);
        Ok(ReceiverStream::new(stream_rx))
    }

    /// All branch commands update CL `mega_refs` in **one** DB transaction (same idea as import’s single-txn metadata commit).
    async fn persist_mono_branch_cl_mega_refs_transaction(&self) -> Result<(), MegaError> {
        let cmds = self
            .command_list
            .lock()
            .expect("command_list lock poisoned")
            .clone();
        let txn = self.storage.begin_db_transaction().await?;
        for cmd in &cmds {
            if cmd.status != "ok" || cmd.ref_type != RefTypeEnum::Branch {
                continue;
            }
            self.apply_cl_mega_ref_for_push_command(cmd, Some(&txn))
                .await?;
        }
        txn.commit().await.map_err(MegaError::Db)?;
        // UN-16 / TP-22: receive-pack Delete cannot touch main. When the
        // authz barrier is on, this queue-external hook dirty-marks and
        // compensates without a `published_version` compare. `off` keeps the
        // original equal-blob notify (a no-op unless a future path removes
        // main's `/.mega_cedar.json`).
        if cmds.iter().any(|cmd| {
            cmd.status == "ok"
                && cmd.ref_type == RefTypeEnum::Branch
                && (cmd.command_type == CommandType::Delete || is_protocol_zero_id(&cmd.new_id))
        }) {
            if authz_barrier_enabled(&self.storage) {
                mark_authz_dirty_and_compensate(&self.storage).await;
            } else {
                let storage = self.storage.mono_storage();
                // The ref deletions are already committed, so a failure while
                // reading main's tree leaves the snapshot stale: mark dirty
                // (fail-closed) before propagating.
                let blob_id = match async {
                    let root = storage.get_main_ref("/").await?;
                    let tree = match root {
                        Some(r) => storage.get_tree_by_hash(&r.ref_tree_hash).await?,
                        None => None,
                    };
                    Ok::<_, MegaError>(tree.and_then(|t| authz_blob_id(&Tree::from_mega_model(t))))
                }
                .await
                {
                    Ok(blob_id) => blob_id,
                    Err(e) => {
                        self.storage.entity_store().mark_dirty();
                        return Err(e);
                    }
                };
                notify_authz_changed_best_effort(
                    &self.storage,
                    blob_id.as_deref(),
                    blob_id.as_deref(),
                )
                .await;
            }
        }
        Ok(())
    }

    async fn apply_cl_mega_ref_for_push_command(
        &self,
        cmd: &RefCommand,
        txn: Option<&DatabaseTransaction>,
    ) -> Result<(), MegaError> {
        let storage = self.storage.mono_storage();
        if cmd.command_type == CommandType::Delete || is_protocol_zero_id(&cmd.new_id) {
            // UN-16: reject deleting the main branch ref. The shared authz
            // snapshot is keyed on main's `/.mega_cedar.json`; deleting main
            // would leave the snapshot without a source of truth. This is a
            // deliberate safety closure (not an enforcement gate), surfaced to
            // git clients as an actionable error.
            if cmd.ref_name == MEGA_BRANCH_NAME {
                return Err(MegaError::Other(format!(
                    "refusing to delete the main branch ref `{MEGA_BRANCH_NAME}`: \
                     the authorization snapshot is keyed on main's `/.mega_cedar.json`; \
                     use the Web UI / API to manage the default branch"
                )));
            }
            let deleted = match txn {
                Some(t) => {
                    storage
                        .remove_ref_if_unchanged(&cmd.ref_name, &cmd.old_id, t)
                        .await?
                }
                None => {
                    storage
                        .remove_ref_if_unchanged(
                            &cmd.ref_name,
                            &cmd.old_id,
                            storage.get_connection(),
                        )
                        .await?
                }
            };
            if !deleted {
                return Err(MegaError::Other(format!(
                    "ref {} moved since advertisement (expected {})",
                    cmd.ref_name, cmd.old_id
                )));
            }
            return Ok(());
        }

        // ADR-MC-05: empty pack / already-known `new_id` is an explicit no-op
        // — CL ref and CL stay untouched.
        let Some(chain) = self.build_push_chain(cmd).await? else {
            return Ok(());
        };
        let path_str = self
            .path
            .to_str()
            .ok_or_else(|| MegaError::Other("repository path is not valid UTF-8".into()))?;
        if is_protocol_zero_id(&chain.base)
            && self
                .storage
                .cl_storage()
                .get_open_cl_by_path(path_str, &self.username())
                .await?
                .is_none()
        {
            return Err(MegaError::Other(
                "Can not init directory under monorepo directory!".to_string(),
            ));
        }
        // Non-delete CL refs (`refs/cl/<link>`) are persisted atomically with
        // `mega_cl`, `cl_commits`, and `cl_webhook_outbox` inside
        // `OnpushCodeEdit::update_or_create_cl` during
        // `run_mono_post_push_pipeline`. Deferring the ref upsert avoids
        // pre-writing a mismatched or orphaned `refs/cl/*` if the CL
        // transaction rolls back or races with a closed CL.
        Ok(())
    }

    /// CL / conversations / build / code-review hooks after branch `mega_refs` are committed.
    async fn run_mono_post_push_pipeline(&self) -> Result<(), MegaError> {
        let Some(cmd) = self.primary_branch_command() else {
            return Ok(());
        };
        // ADR-MC-05 no-op: CL / build / reanchor hooks stay untouched.
        let Some(chain) = self.build_push_chain(&cmd).await? else {
            return Ok(());
        };
        let from_hash = chain.base.clone();
        let to_hash = chain.tip.id.to_string();
        let username = self.username();
        let mono_api_service = self.into();
        let editor = OnpushCodeEdit::from(
            self.path.to_str().unwrap(),
            &self.base_branch,
            &from_hash,
            &mono_api_service,
            self.storage.mono_storage(),
        );
        let cl = editor
            .update_or_create_cl(&self.storage, &from_hash, &to_hash, &username)
            .await?;
        *self.cl_link.write().await = Some(cl.link.clone());
        // MC-04: the commit listing is rebuilt in the CL update's own
        // transaction (code_edit/model.rs). A CL whose listing is missing or
        // does not cover its current `to_hash` — legacy CLs, or intermediate
        // states from before this invariant — gets the listing rebuilt
        // idempotently here, without touching the CL body (ADR-MC-05 R2: this
        // is not "creating or changing a CL"). The rebuild is conditional on
        // the CL still sitting at the probed `(from_hash, to_hash)` — a
        // concurrent newer push abandons it rather than being overwritten by a
        // stale listing (Codex MC-04 R1 P1-2).
        let cl_stg = self.storage.cl_storage();
        if !cl_stg.cl_commits_contain(&cl.link, &cl.to_hash).await? {
            let chain = collect_cl_chain(&self.storage, &cl.from_hash, &cl.to_hash).await?;
            cl_stg
                .rebuild_cl_commits_if_current(&cl.link, &cl.from_hash, &cl.to_hash, &chain)
                .await?;
        }
        self.traverses_tree_and_update_filepath().await?;
        editor
            .trigger_check(self.storage.clone(), &username, &cl)
            .await?;
        // Codex R1 P1-2 / R2 P1-2: commit bindings are written only now — the
        // push has been accepted (chain validated, CL updated) — and cover
        // exactly the accepted chain's *newly introduced* commits: a rejected
        // push leaves `commit_auths` untouched, and a no-new-content push
        // re-binds nothing (the commits keep their original binding).
        let new_ids = self
            .new_commit_ids
            .lock()
            .expect("new_commit_ids lock poisoned")
            .clone();
        let bindings: Vec<(String, String)> = chain
            .ordered_commits
            .iter()
            .filter(|c| new_ids.contains(&c.id.to_string()))
            .map(|c| (c.id.to_string(), c.author.email.clone()))
            .collect();
        if !bindings.is_empty() {
            self.storage
                .mono_storage()
                .process_commit_bindings(&bindings, self.username.clone().as_deref())
                .await?;
        }
        Ok(())
    }

    /// The semantics-defining command of this push: the first surviving
    /// (`ok`) non-delete branch command. Extra branch updates are `ng`'d in
    /// the protocol layer (FC-08); delete commands never build a chain.
    fn primary_branch_command(&self) -> Option<RefCommand> {
        push_chain::primary_branch_command(
            &self
                .command_list
                .lock()
                .expect("command_list lock poisoned"),
        )
    }

    /// Receive-pack admission gate (MC-06), run before any ref/CL mutation:
    ///
    /// 1. Surviving (status `ok`) non-delete branch commands: more than one is
    ///    already `ng`'d in the protocol layer (FC-08 / Mega mixed report-status).
    ///    This gate remains a fail-closed safety net if two `ok` branch updates
    ///    still reach finalize. Delete commands do not count.
    /// 2. Trunk path creation (plan-20260923 ADR-FU-04 item 3), before the
    ///    chain is resolved: a new-branch push to a path with no `main` row,
    ///    no tombstone and no tree in the root is classified (`NotAllowed` /
    ///    `Invalid` reject whatever the history), and an orphan chain on an
    ///    allowed path becomes `MONO_PATH_UNINITIALIZED`. A fork-type creation
    ///    keeps the B3 create semantics.
    /// 3. MC-03 chain validation — the primary branch command's resolved
    ///    [`PushChain`] is validated against storage, with the path's existing
    ///    open CL (queried on the same path as `update_or_create_cl`) supplying
    ///    the ADR-MC-07 cumulative boundary.
    ///
    /// A failure aborts `finalize_receive_pack`; the protocol layer marks every
    /// still-`ok` branch command `ng` with this message. The ADR-MC-05 no-op
    /// path and delete-only pushes pass through.
    async fn validate_incoming_push(&self) -> Result<(), MegaError> {
        let cmds = self
            .command_list
            .lock()
            .expect("command_list lock poisoned")
            .clone();
        let branch_updates = cmds
            .iter()
            .filter(|c| {
                c.status == "ok"
                    && c.ref_type == RefTypeEnum::Branch
                    && c.command_type != CommandType::Delete
                    && !is_protocol_zero_id(&c.new_id)
            })
            .count();
        if branch_updates > 1 {
            return Err(MegaError::Other(format!(
                "monorepo receive-pack accepts at most one branch update per push \
                 (got {branch_updates}); push one branch at a time \
                 (delete commands are unaffected)"
            )));
        }
        if self.storage.config().monorepo.push_policy == PushPolicy::Trunk {
            for cmd in cmds.iter().filter(|c| c.ref_type == RefTypeEnum::Branch) {
                if cmd.ref_name != MEGA_BRANCH_NAME {
                    return Err(MegaError::Other(format!(
                        "trunk push rejects ref '{}'; the only public branch is {MEGA_BRANCH_NAME}",
                        cmd.ref_name
                    )));
                }
            }
        }
        let Some(cmd) = push_chain::primary_branch_command(&cmds) else {
            return Ok(());
        };
        let creation = self.trunk_creation_path(&cmd).await?;
        if let Some(path) = creation.as_deref() {
            path_policy::classify_creation_path(&self.storage.config().monorepo, path)?;
        }
        let chain = match self.build_push_chain(&cmd).await {
            Err(err) if push_chain::is_orphan_chain_error(&err) => {
                return Err(match creation {
                    Some(path) => PathPolicyError::Uninitialized { path }.into(),
                    None => err,
                });
            }
            chain => chain?,
        };
        // ADR-MC-05 no-op: nothing to validate.
        let Some(chain) = chain else {
            return Ok(());
        };
        let open_cl = self
            .storage
            .cl_storage()
            .get_open_cl_by_path(self.path.to_str().unwrap(), &self.username())
            .await?;
        chain
            .validate(
                &cmd,
                &self.storage.mono_storage(),
                open_cl.as_ref(),
                self.chain_commit_limit(),
            )
            .await
    }

    /// The path a trunk new-branch push would create (ADR-FU-04 item 3):
    /// `old_id` is zero, `P` has no `main` row and no tombstone (tombstones
    /// keep their own rejection), and `P` does not resolve to a tree in the
    /// root. `None` in review morphology or when any of these fails.
    async fn trunk_creation_path(&self, cmd: &RefCommand) -> Result<Option<String>, MegaError> {
        if self.storage.config().monorepo.push_policy != PushPolicy::Trunk
            || !is_protocol_zero_id(&cmd.old_id)
        {
            return Ok(None);
        }
        let path = self
            .path
            .to_str()
            .ok_or_else(|| MegaError::Other("repository path is not valid UTF-8".into()))?;
        let mono = self.storage.mono_storage();
        if mono.get_main_ref(path).await?.is_some()
            || mono.get_tombstone(path, MEGA_BRANCH_NAME).await?.is_some()
        {
            return Ok(None);
        }
        let Some(root) = mono.get_main_ref("/").await? else {
            return Ok(None);
        };
        let txn = mono.get_connection().begin().await?;
        let resolved = mono
            .resolve_path_tree_hash_in_txn_with_kind(
                &root.ref_tree_hash,
                path,
                &txn,
                self.object_hash_kind()?,
            )
            .await?;
        txn.rollback().await?;
        Ok(resolved.is_none().then(|| path.to_owned()))
    }

    /// B3 classifies a true creation again under its lock (ADR-FU-04 item 5)
    /// and reports a refusal as a queue failure message, which comes back as
    /// `MegaError::Other`. Give it back its typed error so the `ng` line still
    /// starts with the code.
    fn typed_creation_rejection(&self, path: &str, err: MegaError) -> MegaError {
        match path_policy::classify_creation_path(&self.storage.config().monorepo, path) {
            Err(policy) if err.to_string() == format!("Other error: {policy}") => policy.into(),
            _ => err,
        }
    }

    fn chain_commit_limit(&self) -> usize {
        match self.storage.config().monorepo.push_policy {
            PushPolicy::Trunk => self.storage.config().monorepo.max_push_commits,
            PushPolicy::Review => MAX_CL_CHAIN_COMMITS,
        }
    }

    /// Build the [`PushChain`] for a branch command, cached per `new_id` so a
    /// finalize builds each chain at most once (MC01-R1 P2-2). `None` means
    /// the ADR-MC-05 no-op (empty pack / known `new_id`) — callers must leave
    /// CL refs and the CL untouched; the notice is logged and stored on the
    /// first (cache-miss) build only.
    ///
    /// Under `push_policy=trunk` (GAP-14 / TP-12) a Noop still yields a chain
    /// walked from storage so B1/B3 can persist `{commits, fork_base, n}`.
    /// Review morphology keeps the Noop short-circuit (hard constraint 8).
    pub(crate) async fn build_push_chain(
        &self,
        cmd: &RefCommand,
    ) -> Result<Option<PushChain>, MegaError> {
        if let Some(cached) = self
            .push_chain_cache
            .lock()
            .expect("push_chain_cache lock poisoned")
            .get(&cmd.new_id)
        {
            return Ok(cached.clone());
        }
        let pack_commit_ids = self
            .pack_commit_ids
            .lock()
            .expect("pack_commit_ids lock poisoned")
            .clone();
        let new_commit_ids = self
            .new_commit_ids
            .lock()
            .expect("new_commit_ids lock poisoned")
            .clone();
        let tip_commit = self
            .storage
            .mono_storage()
            .get_commit_by_hash(&cmd.new_id)
            .await?
            .map(|model| commit_from_mega_model_with_kind(model, self.object_hash_kind()?))
            .transpose()?;
        let chain = match PushChain::resolve(
            cmd,
            &pack_commit_ids,
            &new_commit_ids,
            tip_commit.clone(),
            &self.storage.mono_storage(),
            self.chain_commit_limit(),
        )
        .await?
        {
            PushChainResolution::Chain(chain) => Some(*chain),
            PushChainResolution::Noop { notice } => {
                if self.storage.config().monorepo.push_policy == PushPolicy::Trunk {
                    let tip = tip_commit.ok_or_else(|| {
                        MegaError::Other(format!(
                            "trunk Noop bridge expected a known tip for {}",
                            cmd.new_id
                        ))
                    })?;
                    Some(
                        PushChain::from_known_tip(
                            cmd,
                            tip,
                            &self.storage.mono_storage(),
                            self.chain_commit_limit(),
                        )
                        .await?,
                    )
                } else {
                    // GC-MC-14: the no-op is logged, not silent; the notice also
                    // reaches the git client as a `remote:` line (sideband
                    // channel 2, see `receive_pack_notice`).
                    tracing::info!(ref_name = %cmd.ref_name, new_id = %cmd.new_id, "{notice}");
                    *self
                        .no_op_notice
                        .lock()
                        .expect("no_op_notice lock poisoned") = Some(notice);
                    None
                }
            }
        };
        self.push_chain_cache
            .lock()
            .expect("push_chain_cache lock poisoned")
            .insert(cmd.new_id.clone(), chain.clone());
        Ok(chain)
    }

    pub fn username(&self) -> String {
        self.username.clone().unwrap_or(String::from("Anonymous"))
    }

    /// Trunk morphology: enqueue `kind=push` and run B3. Does not write
    /// `refs/cl/*` or run the CL post-push pipeline. Requester is the protocol
    /// actor (`None` under `push_auth=none`), never [`Self::username`]'s
    /// `"Anonymous"` default.
    async fn finalize_trunk_push(&self) -> Result<(), MegaError> {
        let cmds = self
            .command_list
            .lock()
            .expect("command_list lock poisoned")
            .clone();
        if cmds.iter().any(|c| {
            c.ref_type == RefTypeEnum::Branch
                && (c.command_type == CommandType::Delete || is_protocol_zero_id(&c.new_id))
        }) {
            return Err(MegaError::Other(
                "trunk push rejects delete commands; remove content via a parent-path commit"
                    .into(),
            ));
        }
        let Some(cmd) = self.primary_branch_command() else {
            return Ok(());
        };
        let Some(chain) = self.build_push_chain(&cmd).await? else {
            return Err(MegaError::Other(
                "trunk receive-pack expected a push chain (GAP-14 Noop bridge)".into(),
            ));
        };
        let payload = PushPayload::from_chain(&cmd.old_id, &cmd.new_id, &chain);
        let path = self
            .path
            .to_str()
            .ok_or_else(|| MegaError::Other("repository path is not valid UTF-8".into()))?;
        let landed = land_api_tip_push(
            &self.storage,
            self.git_object_cache.clone(),
            path,
            &cmd.old_id,
            &cmd.new_id,
            self.username.clone(),
            &payload,
        )
        .await
        .map_err(|err| self.typed_creation_rejection(path, err))?;
        if payload.n > 1 {
            *self
                .no_op_notice
                .lock()
                .expect("no_op_notice lock poisoned") = Some(format!(
                "trunk squash landed as {landed}; git fetch && git reset --hard origin/main"
            ));
        }
        Ok(())
    }

    pub async fn get_commit_blobs(
        &self,
        commit_hash: &str,
    ) -> Result<Vec<(PathBuf, ObjectHash)>, MegaError> {
        let api_service: MonoApiService = self.into();
        api_service.get_commit_blobs(commit_hash).await
    }

    pub async fn cl_files_list(
        &self,
        old_files: Vec<(PathBuf, ObjectHash)>,
        new_files: Vec<(PathBuf, ObjectHash)>,
    ) -> Result<Vec<ClDiffFile>, MegaError> {
        let api_service: MonoApiService = self.into();
        api_service.cl_files_list(old_files, new_files).await
    }
}

/// Default Q6b incremental commit-walk limit (`have = [last_pushed]`).
pub(crate) const PACK_MAX_WALK_COMMITS_INCREMENTAL: usize = 4096;
/// Default Q6b full-history commit-walk limit (`have = []` or cursor fallback).
pub(crate) const PACK_MAX_WALK_COMMITS_FULL: usize = 65536;
/// Default Q6b tracked object-id set limit across `exist_objs` / `counted_obj`.
pub(crate) const PACK_MAX_OBJECT_IDS: usize = 1_000_000;

/// Q6b reported pack resource limits (`OX-09`, `OX-66`, `OX-151`, `OX-27`, `OX-178`).
#[derive(Debug, Clone)]
pub(crate) struct ReportedPackLimits {
    pub(crate) max_walk_commits_incremental: usize,
    pub(crate) max_walk_commits_full: usize,
    pub(crate) max_object_ids: usize,
    pub(crate) entry_queue_slots: usize,
    pub(crate) fold_concurrency: usize,
    pub(crate) output_queue_slots: usize,
    pub(crate) max_blob_bytes: usize,
    pub(crate) max_inflight_blob_bytes: usize,
    pub(crate) max_encode_bytes: usize,
}

impl ReportedPackLimits {
    pub(crate) fn default_q6b() -> Self {
        Self {
            max_walk_commits_incremental: PACK_MAX_WALK_COMMITS_INCREMENTAL,
            max_walk_commits_full: PACK_MAX_WALK_COMMITS_FULL,
            max_object_ids: PACK_MAX_OBJECT_IDS,
            entry_queue_slots: PACK_ENTRY_QUEUE_SLOTS,
            fold_concurrency: PACK_FOLD_CONCURRENCY,
            output_queue_slots: PACK_OUTPUT_QUEUE_SLOTS,
            max_blob_bytes: PACK_MAX_BLOB_BYTES,
            max_inflight_blob_bytes: PACK_MAX_INFLIGHT_BLOB_BYTES,
            max_encode_bytes: PACK_MAX_ENCODE_BYTES,
        }
    }
}

/// Raw storage lookup surface wrapped by [`ReportedStorageLookup`] (`OX-187`).
#[async_trait]
pub(crate) trait ReportedStorageBackend: Send + Sync + 'static {
    async fn get_commits_by_hashes(
        &self,
        hashes: &[String],
    ) -> Result<Vec<mega_commit::Model>, MegaError>;

    async fn get_commit_by_hash(&self, hash: &str)
    -> Result<Option<mega_commit::Model>, MegaError>;

    async fn get_trees_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<Vec<mega_tree::Model>, MegaError>;
}

/// Blob streaming + metadata surface for the reported monorepo producer.
#[async_trait]
pub(crate) trait ReportedPackBackend: ReportedStorageBackend {
    async fn get_blobs_stream(
        &self,
        hashes: Vec<String>,
    ) -> Result<MultiObjectByteStream<'_>, MegaError>;

    async fn get_blob_metadata(
        &self,
        hashes: Vec<String>,
    ) -> Result<HashMap<String, EntryMeta>, MegaError>;
}

#[async_trait]
impl ReportedStorageBackend for MonoStorage {
    async fn get_commits_by_hashes(
        &self,
        hashes: &[String],
    ) -> Result<Vec<mega_commit::Model>, MegaError> {
        let hashes_vec = hashes.to_vec();
        MonoStorage::get_commits_by_hashes(self, &hashes_vec).await
    }

    async fn get_commit_by_hash(
        &self,
        hash: &str,
    ) -> Result<Option<mega_commit::Model>, MegaError> {
        MonoStorage::get_commit_by_hash(self, hash).await
    }

    async fn get_trees_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<Vec<mega_tree::Model>, MegaError> {
        MonoStorage::get_trees_by_hashes(self, hashes).await
    }
}

struct MonorepoReportedBackend {
    storage: Storage,
}

#[async_trait]
impl ReportedStorageBackend for MonorepoReportedBackend {
    async fn get_commits_by_hashes(
        &self,
        hashes: &[String],
    ) -> Result<Vec<mega_commit::Model>, MegaError> {
        let hashes_vec = hashes.to_vec();
        self.storage
            .mono_storage()
            .get_commits_by_hashes(&hashes_vec)
            .await
    }

    async fn get_commit_by_hash(
        &self,
        hash: &str,
    ) -> Result<Option<mega_commit::Model>, MegaError> {
        self.storage.mono_storage().get_commit_by_hash(hash).await
    }

    async fn get_trees_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<Vec<mega_tree::Model>, MegaError> {
        self.storage
            .mono_storage()
            .get_trees_by_hashes(hashes)
            .await
    }
}

#[async_trait]
impl ReportedPackBackend for MonorepoReportedBackend {
    async fn get_blobs_stream(
        &self,
        hashes: Vec<String>,
    ) -> Result<MultiObjectByteStream<'_>, MegaError> {
        Ok(self.storage.git_service.get_objects_stream(hashes))
    }

    async fn get_blob_metadata(
        &self,
        hashes: Vec<String>,
    ) -> Result<HashMap<String, EntryMeta>, MegaError> {
        let models = self
            .storage
            .mono_storage()
            .get_mega_blobs_by_hashes(hashes)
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
                        crc32: None,
                    },
                )
            })
            .collect();
        Ok(map)
    }
}

/// Typed storage lookup adapter for the reported pack path (`OX-187`).
///
/// Maps all three storage reads (`get_commits_by_hashes`, `get_commit_by_hash`,
/// `get_trees_by_hashes`) and model conversions into [`PackStreamError::Storage`]
/// without `unwrap` or `expect`. Live `incremental_pack` does not use this adapter.
pub(crate) struct ReportedStorageLookup<B> {
    backend: Arc<B>,
    hash_kind: HashKind,
}

impl<B: ReportedStorageBackend> ReportedStorageLookup<B> {
    pub(crate) fn new(backend: Arc<B>, hash_kind: HashKind) -> Self {
        Self { backend, hash_kind }
    }

    pub(crate) async fn get_commits_by_hashes(
        &self,
        hashes: &[String],
    ) -> Result<Vec<Commit>, PackStreamError> {
        if hashes.is_empty() {
            return Ok(Vec::new());
        }
        let models = self
            .backend
            .get_commits_by_hashes(hashes)
            .await
            .map_err(|e| PackStreamError::Storage(format!("get_commits_by_hashes failed: {e}")))?;
        models
            .into_iter()
            .map(|model| {
                commit_from_mega_model_with_kind(model, self.hash_kind).map_err(|e| {
                    PackStreamError::Storage(format!("decode commit model failed: {e}"))
                })
            })
            .collect()
    }

    pub(crate) async fn get_commit_by_hash(
        &self,
        hash: &str,
    ) -> Result<Option<Commit>, PackStreamError> {
        let model = self.backend.get_commit_by_hash(hash).await.map_err(|e| {
            PackStreamError::Storage(format!("get_commit_by_hash({hash}) failed: {e}"))
        })?;
        match model {
            Some(m) => commit_from_mega_model_with_kind(m, self.hash_kind)
                .map(Some)
                .map_err(|e| PackStreamError::Storage(format!("decode commit {hash} failed: {e}"))),
            None => Ok(None),
        }
    }

    pub(crate) async fn get_trees_by_hashes(
        &self,
        hashes: Vec<String>,
    ) -> Result<Vec<Tree>, PackStreamError> {
        if hashes.is_empty() {
            return Ok(Vec::new());
        }
        let models = self
            .backend
            .get_trees_by_hashes(hashes)
            .await
            .map_err(|e| PackStreamError::Storage(format!("get_trees_by_hashes failed: {e}")))?;
        models
            .into_iter()
            .map(|model| {
                tree_from_mega_model_with_kind(model, self.hash_kind)
                    .map_err(|e| PackStreamError::Storage(format!("decode tree model failed: {e}")))
            })
            .collect()
    }
}

#[cfg(test)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ReportedEncoderFault {
    CloseSenderBeforeTrailer,
    ProducerJoinFail,
    EncoderPanicAfterTrailer,
    EncoderUnexpectedCancel,
}

#[cfg(test)]
#[derive(Default)]
pub(crate) struct ReportedPackHooks {
    pub(crate) tracker: Option<Arc<EncodeBudgetTracker>>,
    pub(crate) blob_budget: Option<Arc<BlobBudget>>,
    pub(crate) on_entry_start: Option<crate::ceres::pack::bounded_encoder::EntryStartObserver>,
    pub(crate) on_fold_spawn: Option<Arc<dyn Fn() + Send + Sync>>,
    pub(crate) on_entry_enqueued: Option<Arc<dyn Fn() + Send + Sync>>,
    pub(crate) on_walk_done: Option<Arc<dyn Fn(bool, usize) + Send + Sync>>,
    pub(crate) gate_encoder_recv: Option<Arc<tokio::sync::Notify>>,
    pub(crate) encoder_fault: Option<ReportedEncoderFault>,
}

fn validate_reported_pack_oids(
    hash_kind: HashKind,
    want: &[String],
    have: &[String],
) -> Result<(), GitError> {
    if want.is_empty() {
        return Err(GitError::CustomError(
            "reported pack requires at least one want OID".to_string(),
        ));
    }
    for oid in want {
        ObjectHash::from_hex_for_kind(hash_kind, oid)
            .map_err(|e| GitError::CustomError(format!("malformed want OID '{oid}': {e}")))?;
    }
    for oid in have {
        ObjectHash::from_hex_for_kind(hash_kind, oid)
            .map_err(|e| GitError::CustomError(format!("malformed have OID '{oid}': {e}")))?;
    }
    Ok(())
}

struct ReportedWalkPlan {
    want_commits: Vec<Commit>,
    want_trees: HashMap<ObjectHash, Tree>,
    exist_objs: HashSet<String>,
    obj_num: usize,
    is_full: bool,
}

fn insert_bounded_object_id(
    set: &mut HashSet<String>,
    other_len: usize,
    id: String,
    cap: usize,
) -> Result<bool, PackStreamError> {
    if set.contains(&id) {
        return Ok(false);
    }
    if set.len().saturating_add(other_len) >= cap {
        return Err(PackStreamError::Encode(format!(
            "reported pack object-id set exceeded cap {cap}"
        )));
    }
    Ok(set.insert(id))
}

async fn plan_reported_walk<B: ReportedStorageBackend>(
    lookup: &ReportedStorageLookup<B>,
    want: &[String],
    have: &[String],
    limits: &ReportedPackLimits,
    cancel: &CancellationToken,
) -> Result<ReportedWalkPlan, PackStreamError> {
    if cancel.is_cancelled() {
        return Err(PackStreamError::Canceled(
            "reported walk canceled before start".to_string(),
        ));
    }

    // Deduplicate have/want while preserving order.
    let mut unique_have = Vec::new();
    let mut have_dedup = HashSet::new();
    for h in have {
        if have_dedup.insert(h.clone()) {
            unique_have.push(h.clone());
        }
    }

    let mut unique_want = Vec::new();
    let mut want_dedup = HashSet::new();
    for w in want {
        if want_dedup.insert(w.clone()) {
            unique_want.push(w.clone());
        }
    }

    // Q6b OX-28: only locally present cursor tips qualify as sync `have`;
    // any missing cursor tip invalidates incremental have and falls back to full.
    let (effective_have, have_commits, is_full) = if unique_have.is_empty() {
        (HashSet::new(), Vec::new(), true)
    } else {
        let found = lookup.get_commits_by_hashes(&unique_have).await?;
        let found_ids: HashSet<String> = found.iter().map(|c| c.id.to_string()).collect();
        if found_ids.len() == unique_have.len() {
            (found_ids, found, false)
        } else {
            (HashSet::new(), Vec::new(), true)
        }
    };

    let walk_cap = if is_full {
        limits.max_walk_commits_full
    } else {
        limits.max_walk_commits_incremental
    };

    let mut want_commits = lookup.get_commits_by_hashes(&unique_want).await?;
    let loaded_wants: HashSet<String> = want_commits.iter().map(|c| c.id.to_string()).collect();
    if loaded_wants.len() != unique_want.len() {
        return Err(PackStreamError::Storage(
            "wanted commit missing from local storage".to_string(),
        ));
    }
    if want_commits.len() > walk_cap {
        return Err(PackStreamError::Encode(format!(
            "want commit count {} exceeds walk cap {walk_cap}",
            want_commits.len()
        )));
    }

    let mut seen_commits = loaded_wants;
    let mut traversal_list = want_commits.clone();
    while let Some(commit) = traversal_list.pop() {
        if cancel.is_cancelled() {
            return Err(PackStreamError::Canceled(
                "reported commit walk canceled".to_string(),
            ));
        }
        for parent_oid in commit.parent_commit_ids {
            let parent_id = parent_oid.to_string();
            if !effective_have.contains(&parent_id) && seen_commits.insert(parent_id.clone()) {
                if want_commits.len() >= walk_cap {
                    return Err(PackStreamError::Encode(format!(
                        "reported commit walk exceeded cap {walk_cap} (full={is_full})"
                    )));
                }
                let parent = lookup
                    .get_commit_by_hash(&parent_id)
                    .await?
                    .ok_or_else(|| {
                        PackStreamError::Storage(format!(
                            "required ancestor commit {parent_id} missing from storage"
                        ))
                    })?;
                want_commits.push(parent.clone());
                traversal_list.push(parent);
            }
        }
    }

    // Deduplicate commit root trees and enforce walk_cap on trees as well.
    let mut want_tree_ids = Vec::new();
    let mut want_tree_dedup = HashSet::new();
    for c in &want_commits {
        let tid = c.tree_id.to_string();
        if want_tree_dedup.insert(tid.clone()) {
            want_tree_ids.push(tid);
        }
    }
    if want_tree_ids.len() > walk_cap {
        return Err(PackStreamError::Encode(format!(
            "want tree count {} exceeds walk cap {walk_cap}",
            want_tree_ids.len()
        )));
    }
    let want_trees: HashMap<ObjectHash, Tree> = lookup
        .get_trees_by_hashes(want_tree_ids)
        .await?
        .into_iter()
        .map(|t| (t.id, t))
        .collect();
    for c in &want_commits {
        if !want_trees.contains_key(&c.tree_id) {
            return Err(PackStreamError::Storage(format!(
                "commit {} root tree {} missing from storage",
                c.id, c.tree_id
            )));
        }
    }

    // Populate exist_objs from have commits' trees (iterative, bounded by max_object_ids).
    let mut exist_objs: HashSet<String> = HashSet::new();
    if !have_commits.is_empty() {
        let mut have_tree_ids = Vec::new();
        let mut have_tree_dedup = HashSet::new();
        for hc in &have_commits {
            let tid = hc.tree_id.to_string();
            if have_tree_dedup.insert(tid.clone()) {
                have_tree_ids.push(tid);
            }
        }
        let have_trees = lookup.get_trees_by_hashes(have_tree_ids).await?;
        let mut stack = Vec::new();
        for t in have_trees {
            if insert_bounded_object_id(
                &mut exist_objs,
                0,
                t.id.to_string(),
                limits.max_object_ids,
            )? {
                stack.push(t);
            }
        }
        while let Some(tree) = stack.pop() {
            if cancel.is_cancelled() {
                return Err(PackStreamError::Canceled(
                    "reported have-tree walk canceled".to_string(),
                ));
            }
            let mut child_tree_ids = Vec::new();
            for item in &tree.tree_items {
                let hash = item.id.to_string();
                match item.mode {
                    TreeItemMode::Tree => {
                        if insert_bounded_object_id(
                            &mut exist_objs,
                            0,
                            hash.clone(),
                            limits.max_object_ids,
                        )? {
                            child_tree_ids.push(hash);
                        }
                    }
                    TreeItemMode::Blob | TreeItemMode::BlobExecutable | TreeItemMode::Link => {
                        insert_bounded_object_id(&mut exist_objs, 0, hash, limits.max_object_ids)?;
                    }
                    TreeItemMode::Commit => {}
                }
            }
            if !child_tree_ids.is_empty() {
                let subtrees = lookup.get_trees_by_hashes(child_tree_ids).await?;
                stack.extend(subtrees);
            }
        }
    }

    // Count exact objects to emit (trees + blobs + want_commits) under max_object_ids.
    let mut counted_obj: HashSet<String> = HashSet::new();
    let mut obj_num: usize = want_commits.len();
    for c in &want_commits {
        if cancel.is_cancelled() {
            return Err(PackStreamError::Canceled(
                "reported count walk canceled".to_string(),
            ));
        }
        let root_tid = c.tree_id.to_string();
        if exist_objs.contains(&root_tid) {
            continue;
        }
        if !insert_bounded_object_id(
            &mut counted_obj,
            exist_objs.len(),
            root_tid,
            limits.max_object_ids,
        )? {
            continue;
        }
        let Some(root_tree) = want_trees.get(&c.tree_id) else {
            return Err(PackStreamError::Storage(format!(
                "commit {} tree {} missing",
                c.id, c.tree_id
            )));
        };
        let mut stack = vec![root_tree.clone()];
        while let Some(tree) = stack.pop() {
            if cancel.is_cancelled() {
                return Err(PackStreamError::Canceled(
                    "reported count traversal canceled".to_string(),
                ));
            }
            obj_num = obj_num.saturating_add(1);
            let mut child_tree_ids = Vec::new();
            let mut child_blob_count = 0usize;
            for item in &tree.tree_items {
                match item.mode {
                    TreeItemMode::Tree => {
                        let hash = item.id.to_string();
                        if !exist_objs.contains(&hash)
                            && insert_bounded_object_id(
                                &mut counted_obj,
                                exist_objs.len(),
                                hash.clone(),
                                limits.max_object_ids,
                            )?
                        {
                            child_tree_ids.push(hash);
                        }
                    }
                    TreeItemMode::Blob | TreeItemMode::BlobExecutable | TreeItemMode::Link => {
                        let hash = item.id.to_string();
                        if !exist_objs.contains(&hash)
                            && insert_bounded_object_id(
                                &mut counted_obj,
                                exist_objs.len(),
                                hash,
                                limits.max_object_ids,
                            )?
                        {
                            child_blob_count += 1;
                        }
                    }
                    TreeItemMode::Commit => {}
                }
            }
            obj_num = obj_num.saturating_add(child_blob_count);
            if !child_tree_ids.is_empty() {
                let expected = child_tree_ids.len();
                let subtrees = lookup.get_trees_by_hashes(child_tree_ids).await?;
                if subtrees.len() != expected {
                    return Err(PackStreamError::Storage(format!(
                        "missing child trees during pack count: expected {expected}, got {}",
                        subtrees.len()
                    )));
                }
                stack.extend(subtrees);
            }
        }
    }

    Ok(ReportedWalkPlan {
        want_commits,
        want_trees,
        exist_objs,
        obj_num,
        is_full,
    })
}

#[allow(clippy::too_many_arguments)]
async fn emit_blobs_budgeted<B: ReportedPackBackend>(
    backend: &Arc<B>,
    hash_kind: HashKind,
    blob_ids: Vec<String>,
    entry_tx: &mpsc::Sender<BudgetedEntry>,
    blob_budget: &Arc<BlobBudget>,
    fold_concurrency: usize,
    cancel: &CancellationToken,
    #[cfg(test)] on_fold_spawn: &Option<Arc<dyn Fn() + Send + Sync>>,
    #[cfg(test)] on_entry_enqueued: &Option<Arc<dyn Fn() + Send + Sync>>,
) -> Result<(), PackStreamError> {
    if blob_ids.is_empty() {
        return Ok(());
    }
    if cancel.is_cancelled() {
        return Err(PackStreamError::Canceled(
            "blob fold canceled before start".to_string(),
        ));
    }

    let expected_blobs = blob_ids.len();
    let blobs_meta = backend
        .get_blob_metadata(blob_ids.clone())
        .await
        .map_err(|e| PackStreamError::Storage(format!("get_blob_metadata failed: {e}")))?;
    let blobs_meta = Arc::new(blobs_meta);
    let mut blobs_stream = backend
        .get_blobs_stream(blob_ids)
        .await
        .map_err(|e| PackStreamError::Storage(format!("get_blobs_stream failed: {e}")))?;

    let fold_cancel = cancel.child_token();
    let fold_sem = Arc::new(Semaphore::new(fold_concurrency.max(1)));
    let mut tasks: JoinSet<Result<(), PackStreamError>> = JoinSet::new();
    let mut scheduled_blobs = 0usize;
    let mut first_err: Option<PackStreamError> = None;

    'schedule: loop {
        // Acquire concurrency permit BEFORE polling the next blob stream or spawning a fold task (OX-66 AC-6/7).
        let permit = loop {
            tokio::select! {
                biased;
                _ = fold_cancel.cancelled() => {
                    first_err.get_or_insert_with(|| PackStreamError::Canceled("blob fold canceled".to_string()));
                    break 'schedule;
                }
                Some(join_res) = tasks.join_next(), if !tasks.is_empty() => {
                    if let Some(err) = extract_fold_error(join_res) {
                        first_err = Some(err);
                        fold_cancel.cancel();
                        break 'schedule;
                    }
                }
                perm_res = Arc::clone(&fold_sem).acquire_owned() => {
                    match perm_res {
                        Ok(p) => break p,
                        Err(_) => {
                            first_err = Some(PackStreamError::Canceled("fold semaphore closed".to_string()));
                            fold_cancel.cancel();
                            break 'schedule;
                        }
                    }
                }
            }
        };

        // Pull next blob item while still responsive to cancel and sibling fold errors.
        let next_item = loop {
            tokio::select! {
                biased;
                _ = fold_cancel.cancelled() => {
                    drop(permit);
                    first_err.get_or_insert_with(|| PackStreamError::Canceled("blob stream canceled".to_string()));
                    break 'schedule;
                }
                Some(join_res) = tasks.join_next(), if !tasks.is_empty() => {
                    if let Some(err) = extract_fold_error(join_res) {
                        drop(permit);
                        first_err = Some(err);
                        fold_cancel.cancel();
                        break 'schedule;
                    }
                }
                item = blobs_stream.next() => break item,
            }
        };

        let Some(item_res) = next_item else {
            drop(permit);
            break;
        };

        let (key, mut byte_stream, _meta) = match item_res {
            Ok(tuple) => tuple,
            Err(err) => {
                drop(permit);
                first_err = Some(PackStreamError::Storage(format!(
                    "blob stream read failed: {err}"
                )));
                fold_cancel.cancel();
                break;
            }
        };

        scheduled_blobs += 1;
        #[cfg(test)]
        if let Some(hook) = on_fold_spawn {
            hook();
        }

        let task_budget = Arc::clone(blob_budget);
        let task_cancel = fold_cancel.clone();
        let task_tx = entry_tx.clone();
        let task_meta_map = Arc::clone(&blobs_meta);
        #[cfg(test)]
        let task_enqueued_hook = on_entry_enqueued.clone();

        tasks.spawn(async move {
            let _permit = permit;
            let mut credit = task_budget.begin_fold().await;
            let mut data = Vec::new();

            loop {
                let next_chunk = tokio::select! {
                    biased;
                    _ = task_cancel.cancelled() => {
                        return Err(PackStreamError::Canceled(
                            "blob fold canceled while reading chunks".to_string(),
                        ));
                    }
                    chunk = byte_stream.next() => chunk,
                };
                let Some(chunk_res) = next_chunk else {
                    break;
                };
                let bytes = chunk_res.map_err(|e| {
                    PackStreamError::Storage(format!("blob {} read error: {e}", key.key))
                })?;
                credit.grow(bytes.len(), &task_cancel).await?;
                data.extend_from_slice(&bytes);
            }

            let hash = ObjectHash::from_type_and_data_for_kind(hash_kind, ObjectType::Blob, &data)
                .map_err(|e| {
                    PackStreamError::Encode(format!("blob {} hash failed: {e}", key.key))
                })?;
            let meta = task_meta_map
                .get(&hash.to_string())
                .cloned()
                .unwrap_or_default();

            // Credit stays attached to BudgetedEntry across queue and encoder (OX-27 AC-5/6).
            credit.mark_post_fold().await;
            let budgeted = BudgetedEntry::with_credit(
                Entry {
                    obj_type: ObjectType::Blob,
                    data,
                    hash,
                    chain_len: 0,
                },
                meta,
                credit,
            );

            tokio::select! {
                biased;
                _ = task_cancel.cancelled() => {
                    Err(PackStreamError::Canceled(
                        "blob fold canceled while enqueueing entry".to_string(),
                    ))
                }
                res = task_tx.send(budgeted) => {
                    match res {
                        Ok(()) => {
                            #[cfg(test)]
                            if let Some(hook) = task_enqueued_hook {
                                hook();
                            }
                            Ok(())
                        }
                        Err(_) => Err(PackStreamError::Canceled(
                            "entry queue receiver closed".to_string(),
                        )),
                    }
                }
            }
        });
    }

    // Always bounded-join every spawned fold task (OX-33 AC-2).
    while let Some(join_res) = tasks.join_next().await {
        if let Some(err) = extract_fold_error(join_res)
            && first_err.is_none()
        {
            first_err = Some(err);
            fold_cancel.cancel();
        }
    }

    if let Some(err) = first_err {
        return Err(err);
    }
    if scheduled_blobs != expected_blobs {
        return Err(PackStreamError::Storage(format!(
            "missing blobs during pack emit: expected {expected_blobs}, got {scheduled_blobs}"
        )));
    }
    Ok(())
}

fn extract_fold_error(
    join_res: Result<Result<(), PackStreamError>, tokio::task::JoinError>,
) -> Option<PackStreamError> {
    match join_res {
        Ok(Ok(())) => None,
        Ok(Err(err)) => Some(err),
        Err(join_err) if join_err.is_panic() => Some(PackStreamError::Encode(format!(
            "blob fold task panicked: {join_err}"
        ))),
        Err(join_err) => Some(PackStreamError::Canceled(format!(
            "blob fold task canceled: {join_err}"
        ))),
    }
}

async fn send_budgeted_entry(
    entry_tx: &mpsc::Sender<BudgetedEntry>,
    entry: BudgetedEntry,
    cancel: &CancellationToken,
    #[cfg(test)] on_entry_enqueued: &Option<Arc<dyn Fn() + Send + Sync>>,
) -> Result<(), PackStreamError> {
    tokio::select! {
        biased;
        _ = cancel.cancelled() => Err(PackStreamError::Canceled(
            "entry send canceled".to_string(),
        )),
        res = entry_tx.send(entry) => match res {
            Ok(()) => {
                #[cfg(test)]
                if let Some(hook) = on_entry_enqueued {
                    hook();
                }
                Ok(())
            }
            Err(_) => Err(PackStreamError::Canceled(
                "entry queue receiver closed".to_string(),
            )),
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn emit_reported_entries<B: ReportedPackBackend>(
    backend: Arc<B>,
    hash_kind: HashKind,
    plan: ReportedWalkPlan,
    entry_tx: mpsc::Sender<BudgetedEntry>,
    blob_budget: Arc<BlobBudget>,
    limits: ReportedPackLimits,
    cancel: CancellationToken,
    #[cfg(test)] on_fold_spawn: Option<Arc<dyn Fn() + Send + Sync>>,
    #[cfg(test)] on_entry_enqueued: Option<Arc<dyn Fn() + Send + Sync>>,
    #[cfg(test)] fault: Option<ReportedEncoderFault>,
) -> Result<(), PackStreamError> {
    let lookup = ReportedStorageLookup::new(Arc::clone(&backend), hash_kind);
    let mut exist_objs = plan.exist_objs;

    for commit in plan.want_commits {
        if cancel.is_cancelled() {
            return Err(PackStreamError::Canceled(
                "reported producer canceled".to_string(),
            ));
        }

        let root_tid = commit.tree_id.to_string();
        if exist_objs.insert(root_tid) {
            let root_tree = plan
                .want_trees
                .get(&commit.tree_id)
                .cloned()
                .ok_or_else(|| {
                    PackStreamError::Storage(format!(
                        "commit {} tree {} missing during emit",
                        commit.id, commit.tree_id
                    ))
                })?;

            // Iterative traversal mirroring count order without deep async recursion.
            let mut stack = vec![root_tree];
            while let Some(tree) = stack.pop() {
                if cancel.is_cancelled() {
                    return Err(PackStreamError::Canceled(
                        "reported tree emit canceled".to_string(),
                    ));
                }
                let mut child_tree_ids = Vec::new();
                let mut child_blob_ids = Vec::new();
                for item in &tree.tree_items {
                    let hash = item.id.to_string();
                    match item.mode {
                        TreeItemMode::Tree => {
                            if exist_objs.insert(hash.clone()) {
                                child_tree_ids.push(hash);
                            }
                        }
                        TreeItemMode::Blob | TreeItemMode::BlobExecutable | TreeItemMode::Link => {
                            if exist_objs.insert(hash.clone()) {
                                child_blob_ids.push(hash);
                            }
                        }
                        TreeItemMode::Commit => {}
                    }
                }

                if !child_blob_ids.is_empty() {
                    emit_blobs_budgeted(
                        &backend,
                        hash_kind,
                        child_blob_ids,
                        &entry_tx,
                        &blob_budget,
                        limits.fold_concurrency,
                        &cancel,
                        #[cfg(test)]
                        &on_fold_spawn,
                        #[cfg(test)]
                        &on_entry_enqueued,
                    )
                    .await?;
                }

                if !child_tree_ids.is_empty() {
                    let expected = child_tree_ids.len();
                    let subtrees = lookup.get_trees_by_hashes(child_tree_ids).await?;
                    if subtrees.len() != expected {
                        return Err(PackStreamError::Storage(format!(
                            "missing child trees during pack emit: expected {expected}, got {}",
                            subtrees.len()
                        )));
                    }
                    stack.extend(subtrees);
                }

                let tree_data = tree.to_data().map_err(|e| {
                    PackStreamError::Encode(format!("serialize tree {} failed: {e}", tree.id))
                })?;
                let tree_entry = BudgetedEntry::unbudgeted(
                    Entry {
                        obj_type: ObjectType::Tree,
                        data: tree_data,
                        hash: tree.id,
                        chain_len: 0,
                    },
                    EntryMeta::new(),
                );
                send_budgeted_entry(
                    &entry_tx,
                    tree_entry,
                    &cancel,
                    #[cfg(test)]
                    &on_entry_enqueued,
                )
                .await?;
            }
        }

        let commit_data = commit.to_data().map_err(|e| {
            PackStreamError::Encode(format!("serialize commit {} failed: {e}", commit.id))
        })?;
        let commit_entry = BudgetedEntry::unbudgeted(
            Entry {
                obj_type: ObjectType::Commit,
                data: commit_data,
                hash: commit.id,
                chain_len: 0,
            },
            EntryMeta::new(),
        );
        send_budgeted_entry(
            &entry_tx,
            commit_entry,
            &cancel,
            #[cfg(test)]
            &on_entry_enqueued,
        )
        .await?;

        #[cfg(test)]
        if fault == Some(ReportedEncoderFault::ProducerJoinFail) {
            panic!("injected reported producer panic");
        }
    }

    Ok(())
}

pub(crate) fn spawn_reported_pack_stream<B: ReportedPackBackend>(
    backend: Arc<B>,
    hash_kind: HashKind,
    want: Vec<String>,
    have: Vec<String>,
    limits: ReportedPackLimits,
    #[cfg(test)] hooks: ReportedPackHooks,
) -> ReportedPackStream {
    let stream_cancel = CancellationToken::new();
    let (out_tx, out_rx) =
        mpsc::channel::<Result<bytes::Bytes, PackStreamError>>(limits.output_queue_slots.max(1));

    let coord_cancel = stream_cancel.clone();
    let coord_handle = tokio::spawn(async move {
        let internal_cancel = coord_cancel.child_token();
        let lookup = ReportedStorageLookup::new(Arc::clone(&backend), hash_kind);

        // Phase 1: walk & count before starting encoder (Q6b AC-1).
        let plan = match plan_reported_walk(&lookup, &want, &have, &limits, &internal_cancel).await
        {
            Ok(plan) => plan,
            Err(err) => {
                if !coord_cancel.is_cancelled() {
                    let _ = tokio::select! {
                        biased;
                        _ = coord_cancel.cancelled() => Ok(()),
                        res = out_tx.send(Err(err)) => res,
                    };
                }
                return;
            }
        };

        #[cfg(test)]
        if let Some(ref hook) = hooks.on_walk_done {
            hook(plan.is_full, plan.want_commits.len());
        }

        let (entry_tx, entry_rx) = mpsc::channel::<BudgetedEntry>(limits.entry_queue_slots.max(1));

        #[cfg(test)]
        let tracker = hooks
            .tracker
            .unwrap_or_else(|| EncodeBudgetTracker::new(limits.max_encode_bytes));
        #[cfg(not(test))]
        let tracker = EncodeBudgetTracker::new(limits.max_encode_bytes);

        #[cfg(test)]
        let blob_budget = hooks.blob_budget.unwrap_or_else(|| {
            BlobBudget::new(limits.max_blob_bytes, limits.max_inflight_blob_bytes)
        });
        #[cfg(not(test))]
        let blob_budget = BlobBudget::new(limits.max_blob_bytes, limits.max_inflight_blob_bytes);

        let obj_num = plan.obj_num;
        let producer_cancel = internal_cancel.clone();
        let encoder_cancel = internal_cancel.clone();
        let encoder_out_tx = out_tx.clone();

        #[cfg(test)]
        let fault = hooks.encoder_fault;
        #[cfg(test)]
        let gate_encoder_recv = hooks.gate_encoder_recv;
        #[cfg(test)]
        let on_entry_start = hooks.on_entry_start;
        #[cfg(test)]
        let on_fold_spawn = hooks.on_fold_spawn;
        #[cfg(test)]
        let on_entry_enqueued = hooks.on_entry_enqueued;

        let mut producer_handle = tokio::spawn(async move {
            emit_reported_entries(
                backend,
                hash_kind,
                plan,
                entry_tx,
                blob_budget,
                limits,
                producer_cancel,
                #[cfg(test)]
                on_fold_spawn,
                #[cfg(test)]
                on_entry_enqueued,
                #[cfg(test)]
                fault,
            )
            .await
        });

        let mut encoder_handle: tokio::task::JoinHandle<
            Result<BoundedEncodeCompletion, PackStreamError>,
        > = tokio::spawn(async move {
            #[cfg(test)]
            if let Some(gate) = gate_encoder_recv {
                tokio::select! {
                    biased;
                    _ = encoder_cancel.cancelled() => {
                        return Err(PackStreamError::Canceled(
                            "encoder canceled while waiting on test gate".to_string(),
                        ));
                    }
                    _ = gate.notified() => {}
                }
            }

            #[cfg(test)]
            if fault == Some(ReportedEncoderFault::CloseSenderBeforeTrailer) {
                drop(encoder_out_tx);
                return Ok(BoundedEncodeCompletion {
                    trailer: ObjectHash::zero_for_kind(hash_kind),
                    encoded_objects: 0,
                    total_bytes: 0,
                    trailer_written: false,
                });
            }

            #[cfg(test)]
            let encoder = {
                let mut enc = BoundedPackEncoder::new(hash_kind, obj_num, tracker);
                if let Some(obs) = on_entry_start {
                    enc = enc.with_entry_observer(obs);
                }
                enc
            };
            #[cfg(not(test))]
            let encoder = BoundedPackEncoder::new(hash_kind, obj_num, tracker);
            let completion = encoder
                .encode(entry_rx, encoder_out_tx, encoder_cancel)
                .await?;

            #[cfg(test)]
            if fault == Some(ReportedEncoderFault::EncoderPanicAfterTrailer) {
                panic!("injected encoder panic after trailer");
            }

            Ok(completion)
        });

        #[cfg(test)]
        if fault == Some(ReportedEncoderFault::EncoderUnexpectedCancel) {
            encoder_handle.abort();
        }

        // Wait until either task finishes (or stream is canceled), then cancel-and-join the other
        // so both tasks are completely stopped before any terminal Err or clean None (OX-02/OX-33).
        let (producer_res, encoder_res) = tokio::select! {
            p_res = &mut producer_handle => {
                if !matches!(p_res, Ok(Ok(()))) {
                    internal_cancel.cancel();
                }
                let e_res = encoder_handle.await;
                (p_res, e_res)
            }
            e_res = &mut encoder_handle => {
                if !matches!(e_res, Ok(Ok(ref c)) if c.trailer_written) {
                    internal_cancel.cancel();
                }
                let p_res = producer_handle.await;
                (p_res, e_res)
            }
        };

        // If consumer already dropped/canceled the stream, exit cleanly without sending errors.
        if coord_cancel.is_cancelled() {
            return;
        }

        // Completion gate (OX-02 AC-3/4/5/6/7):
        // Clean `None` is ONLY permitted if producer joined Ok(Ok(())),
        // encoder joined Ok(Ok(c)), AND c.trailer_written == true.
        let producer_err = match producer_res {
            Ok(Ok(())) => None,
            Ok(Err(err)) => Some(err),
            Err(join_err) => Some(PackStreamError::Encode(format!(
                "reported pack producer task failed: {join_err}"
            ))),
        };

        let encoder_err = match encoder_res {
            Ok(Ok(completion)) if completion.trailer_written => None,
            Ok(Ok(_)) => Some(PackStreamError::Encode(
                "pack encoder exited before writing pack trailer".to_string(),
            )),
            Ok(Err(err)) => Some(err),
            Err(join_err) if join_err.is_panic() => Some(PackStreamError::Encode(format!(
                "pack encoder task panicked: {join_err}"
            ))),
            Err(join_err) if join_err.is_cancelled() => Some(PackStreamError::Encode(format!(
                "pack encoder task unexpectedly canceled: {join_err}"
            ))),
            Err(join_err) => Some(PackStreamError::Encode(format!(
                "pack encoder join failed: {join_err}"
            ))),
        };

        // Prefer non-Canceled root cause if the sibling returned Canceled as a side effect.
        let terminal_err = match (producer_err, encoder_err) {
            (None, None) => None,
            (Some(p), None) => Some(p),
            (None, Some(e)) => Some(e),
            (Some(PackStreamError::Canceled(_)), Some(e)) => Some(e),
            (Some(p), Some(_)) => Some(p),
        };

        if let Some(err) = terminal_err {
            let _ = tokio::select! {
                biased;
                _ = coord_cancel.cancelled() => Ok(()),
                res = out_tx.send(Err(err)) => res,
            };
        }
        // Dropping `out_tx` here emits `None` to the consumer ONLY after all gates passed (or after Err).
    });

    ReportedPackStream::new(out_rx, stream_cancel, Some(coord_handle))
}

// Codex R1 P1-2: commit bindings (`commit_auths`) are written only after a
// push has been accepted, and only for the accepted chain's commits. These
// tests pin the two named rejection paths (multi-branch refusal, ref target
// missing from the pack) plus the unpack stage itself.
#[cfg(test)]
mod tests {
    use std::{
        collections::{HashMap, HashSet},
        path::PathBuf,
        str::FromStr,
        sync::{Arc, Mutex},
    };

    use bytes::Bytes;
    use futures::StreamExt;
    use git_internal::{
        hash::ObjectHash,
        internal::{
            metadata::{EntryMeta, MetaAttached},
            object::{
                blob::Blob,
                commit::Commit,
                signature::{Signature, SignatureType},
                tree::{Tree, TreeItem, TreeItemMode},
            },
            pack::{Pack, entry::Entry},
        },
    };
    use sea_orm::{
        ColumnTrait, EntityTrait, IntoActiveModel, PaginatorTrait, QueryFilter, QueryOrder,
        TransactionTrait,
    };
    use tempfile::TempDir;
    use tokio::sync::RwLock;

    use super::{Monorepo, RepoHandler};
    use crate::{
        callisto::{
            commit_auths, mega_cl, mega_commit, mega_refs, mega_tree, push_queue,
            sea_orm_active_enums::{PushQueueFailureEnum, PushQueueKindEnum, PushQueueStatusEnum},
        },
        ceres::{
            api_service::cache::GitObjectCache,
            pack::{api_tip_lander::trunk_nff_align_message, materialize},
            protocol::import_refs::{RefCommand, Refs},
        },
        common::{
            errors::{MegaError, PathPolicyError, ProtocolError},
            utils::{MEGA_BRANCH_NAME, ZERO_ID, commit_body_subject, split_commit_message},
        },
        config::{MonoObjectFormat, PushPolicy, testing::isolated_config},
        jupiter::{
            storage::{Storage, base_storage::StorageConnector},
            tests::{test_storage, test_storage_with_config, with_test_vault},
            utils::converter::{FromMegaModel, IntoMegaModel},
        },
    };

    fn test_commit(message: &str) -> Commit {
        let tree_id = ObjectHash::from_str("27dd8d4cf39f3868c6eee38b601bc9e9939304f5").unwrap();
        let parent = ObjectHash::from_str("119bc457cb05b52dfb0d6b14f66d9a8a52d09e25").unwrap();
        Commit::new(
            Signature::new(
                SignatureType::Author,
                "Mega2 Test".to_string(),
                "mega2-test@example.invalid".to_string(),
            ),
            Signature::new(
                SignatureType::Committer,
                "Mega2 Test".to_string(),
                "mega2-test@example.invalid".to_string(),
            ),
            tree_id,
            vec![parent],
            message,
        )
    }

    fn id_set(ids: &[&str]) -> HashSet<String> {
        ids.iter().map(|s| s.to_string()).collect()
    }

    fn test_monorepo(
        storage: &Storage,
        commands: Vec<RefCommand>,
        pack_commit_ids: HashSet<String>,
        new_commit_ids: HashSet<String>,
    ) -> Monorepo {
        // Never connected: the gate paths under test do not touch the cache.
        let connection = ::redis::aio::ConnectionManager::new_lazy_with_config(
            ::redis::Client::open("redis://127.0.0.1:6379").expect("redis client"),
            ::redis::aio::ConnectionManagerConfig::new(),
        )
        .expect("lazy connection manager");
        Monorepo {
            storage: storage.clone(),
            git_object_cache: Arc::new(GitObjectCache {
                connection,
                prefix: "mc06-test".to_string(),
            }),
            path: PathBuf::from("/"),
            base_branch: "main".to_string(),
            pack_commit_ids: Mutex::new(pack_commit_ids),
            new_commit_ids: Mutex::new(new_commit_ids),
            no_op_notice: Mutex::new(None),
            push_chain_cache: Mutex::new(HashMap::new()),
            cl_link: Arc::new(RwLock::new(None)),
            username: Some("tester".to_string()),
            command_list: Mutex::new(commands),
        }
    }

    #[tokio::test]
    async fn native_empty_ref_advertise_monorepo_hash_kinds() {
        for (format, width) in [
            (MonoObjectFormat::Sha1, 40),
            (MonoObjectFormat::Sha256, 64),
            (MonoObjectFormat::Blake3, 64),
        ] {
            let temp = TempDir::new().expect("fixture directory");
            let mut config = isolated_config(temp.path().join("config"));
            config.monorepo.object_format = format;
            let storage = test_storage_with_config(temp.path(), config).await;
            let repo = test_monorepo(&storage, Vec::new(), HashSet::new(), HashSet::new());
            let (head, refs) = repo.find_head_hash(Vec::new()).expect("empty HEAD");
            assert_eq!(head, "0".repeat(width));
            assert!(refs.is_empty());

            let main = Refs {
                id: 1,
                ref_name: MEGA_BRANCH_NAME.to_owned(),
                ref_hash: "a".repeat(width),
                default_branch: true,
            };
            let topic = Refs {
                id: 2,
                ref_name: "refs/heads/topic".to_owned(),
                ref_hash: "b".repeat(width),
                default_branch: false,
            };
            let (head, refs) = repo
                .find_head_hash(vec![topic.clone(), main.clone()])
                .expect("nonempty HEAD");
            assert_eq!(head, main.ref_hash);
            assert_eq!(refs.len(), 2);
            assert_eq!(refs[0].ref_name, topic.ref_name);
            assert_eq!(refs[0].ref_hash, topic.ref_hash);
            assert_eq!(refs[1].ref_name, main.ref_name);
            assert_eq!(refs[1].ref_hash, main.ref_hash);
        }
    }

    fn blob_item(name: &str, hex: &str) -> TreeItem {
        TreeItem::new(
            TreeItemMode::Blob,
            ObjectHash::from_str(hex).unwrap(),
            name.to_string(),
        )
    }

    async fn trunk_storage(temp: &std::path::Path) -> Storage {
        let mut config = isolated_config(temp.join("config"));
        config.monorepo.push_policy = PushPolicy::Trunk;
        let storage = test_storage_with_config(temp, config).await;
        with_test_vault(storage, temp).await
    }

    async fn trunk_monorepo(
        storage: &Storage,
        path: &str,
        commands: Vec<RefCommand>,
        pack_commit_ids: HashSet<String>,
        new_commit_ids: HashSet<String>,
        username: Option<String>,
    ) -> Monorepo {
        Monorepo {
            storage: storage.clone(),
            git_object_cache: Arc::new(GitObjectCache {
                connection: crate::jupiter::tests::test_redis_manager().await,
                prefix: String::new(),
            }),
            path: PathBuf::from(path),
            base_branch: "main".to_string(),
            pack_commit_ids: Mutex::new(pack_commit_ids),
            new_commit_ids: Mutex::new(new_commit_ids),
            no_op_notice: Mutex::new(None),
            push_chain_cache: Mutex::new(HashMap::new()),
            cl_link: Arc::new(RwLock::new(None)),
            username,
            command_list: Mutex::new(commands),
        }
    }

    async fn trunk_path_fixture(
        dir: &str,
        path_commit_msg: &str,
    ) -> (TempDir, Storage, Tree, Commit, Tree, Commit, String) {
        let temp = TempDir::new().expect("temp");
        let storage = trunk_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let child = Tree::from_tree_items(vec![blob_item(
            "x.txt",
            "dddddddddddddddddddddddddddddddddddddddd",
        )])
        .expect("child");
        let root_tree = Tree::from_tree_items(vec![
            blob_item(".gitkeep", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
            TreeItem::new(TreeItemMode::Tree, child.id, dir.to_string()),
        ])
        .expect("root");
        let root_commit = Commit::from_tree_id(root_tree.id, vec![], "root");
        let path_commit = Commit::from_tree_id(child.id, vec![], path_commit_msg);
        mono.save_mega_trees(vec![child.clone(), root_tree.clone()], root_commit.id, None)
            .await
            .unwrap();
        mono.save_mega_commits(vec![root_commit.clone(), path_commit.clone()], None)
            .await
            .unwrap();
        mono.save_refs(
            mega_refs::Model::new(
                "/",
                MEGA_BRANCH_NAME.to_owned(),
                root_commit.id.to_string(),
                root_tree.id.to_string(),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        let path = format!("/{dir}");
        mono.save_refs(
            mega_refs::Model::new(
                path.clone(),
                MEGA_BRANCH_NAME.to_owned(),
                path_commit.id.to_string(),
                child.id.to_string(),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        (
            temp,
            storage,
            root_tree,
            root_commit,
            child,
            path_commit,
            path,
        )
    }

    async fn commit_auth_count(storage: &Storage) -> u64 {
        commit_auths::Entity::find()
            .count(storage.mono_storage().get_connection())
            .await
            .expect("count commit_auths")
    }

    #[tokio::test]
    async fn multi_branch_rejection_never_binds_commits() {
        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let old = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".to_string();
        let t1 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".to_string();
        let t2 = "cccccccccccccccccccccccccccccccccccccccc".to_string();
        let commands = vec![
            RefCommand::new(old.clone(), t1.clone(), "refs/heads/one".to_string()),
            RefCommand::new(old.clone(), t2.clone(), "refs/heads/two".to_string()),
        ];
        let repo = test_monorepo(&storage, commands, id_set(&[&t1]), id_set(&[&t1]));

        let err = repo
            .validate_incoming_push()
            .await
            .expect_err("a two-branch receive-pack must be rejected");

        assert!(
            err.to_string()
                .contains("at most one branch update per push"),
            "{err}"
        );
        assert_eq!(
            commit_auth_count(&storage).await,
            0,
            "a rejected push must leave commit_auths untouched"
        );
    }

    #[tokio::test]
    async fn missing_ref_target_rejection_never_binds_commits() {
        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        // The ref target exists in storage but the pack carries only an
        // unrelated commit — resolve fail-closes on "tip not in pack".
        let tip = test_commit("the ref update target");
        let other = test_commit("unrelated pack content");
        let model: mega_commit::Model = tip.clone().into_mega_model(EntryMeta::default());
        mega_commit::Entity::insert(model.into_active_model())
            .exec(storage.mono_storage().get_connection())
            .await
            .expect("insert tip commit");
        let tip_id = tip.id.to_string();
        let commands = vec![RefCommand::new(
            ZERO_ID.to_string(),
            tip_id.clone(),
            "refs/heads/main".to_string(),
        )];
        let repo = test_monorepo(
            &storage,
            commands,
            id_set(&[&other.id.to_string()]),
            id_set(&[&other.id.to_string()]),
        );

        let err = repo
            .validate_incoming_push()
            .await
            .expect_err("a pack missing the ref update target must be rejected");

        assert!(
            err.to_string()
                .contains("does not contain the ref update target"),
            "{err}"
        );
        assert_eq!(
            commit_auth_count(&storage).await,
            0,
            "a rejected push must leave commit_auths untouched"
        );
    }

    #[tokio::test]
    async fn save_entry_does_not_bind_commits() {
        let temp = TempDir::new().expect("temp dir");
        let mut storage = test_storage(temp.path()).await;
        // `test_storage` hands out a mock MonoService on a disconnected
        // connection; re-point it at the test database. The mock GitService is
        // fine: a commit-only entry never touches object storage.
        storage.mono_service = crate::jupiter::service::mono_service::MonoService {
            mono_storage: storage.mono_storage(),
            git_service: storage.git_service.clone(),
        };
        let tip = test_commit("unpacked but not yet accepted");
        let tip_id = tip.id.to_string();
        let commands = vec![RefCommand::new(
            ZERO_ID.to_string(),
            tip_id.clone(),
            "refs/heads/main".to_string(),
        )];
        let repo = test_monorepo(&storage, commands, id_set(&[&tip_id]), id_set(&[&tip_id]));

        let entry: Entry = tip.into();
        repo.save_entry(vec![MetaAttached {
            inner: entry,
            meta: EntryMeta::new(),
        }])
        .await
        .expect("save_entry must persist the commit");

        assert!(
            storage
                .mono_storage()
                .get_commit_by_hash(&tip_id)
                .await
                .expect("lookup")
                .is_some(),
            "save_entry must have persisted the commit row"
        );
        assert_eq!(
            commit_auth_count(&storage).await,
            0,
            "unpack/save_entry must not bind commits (Codex R1 P1-2)"
        );
    }

    // --- MC-04: pipeline backfill of a missing/stale CL commit listing ---

    /// The well-known git empty-tree id: the seeded chain shares it, so the
    /// pipeline's file walk is a no-op.
    const MC04_TREE: &str = "4b825dc642cb6eb9a060e54bf8d69288fbee4904";

    fn mc04_sha(n: u64) -> String {
        format!("{n:040x}")
    }

    fn mc04_commit_row(n: u64, parents: &[u64]) -> mega_commit::Model {
        mega_commit::Model {
            id: crate::callisto::entity_ext::generate_id(),
            commit_id: mc04_sha(n),
            tree: MC04_TREE.to_string(),
            parents_id: serde_json::json!(parents.iter().map(|p| mc04_sha(*p)).collect::<Vec<_>>()),
            author: Some("author Test User <mc04@example.invalid> 1750000000 +0000".to_string()),
            committer: Some(
                "committer Test User <mc04@example.invalid> 1750000000 +0000".to_string(),
            ),
            content: Some(format!("mc04 message {n}")),
            created_at: chrono::Utc::now().naive_utc(),
            pack_id: String::new(),
            pack_offset: 0,
        }
    }

    /// MC-04 AC⑥: a CL whose listing does not cover its current `to_hash`
    /// (missing or stale — legacy rows, or intermediate states from before the
    /// transactional invariant) gets the listing rebuilt by the post-push
    /// pipeline over the full frozen `(from_hash, to_hash]` chain, with the CL
    /// body untouched.
    #[tokio::test]
    async fn post_push_pipeline_backfills_missing_cl_commits() {
        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let mono_storage = storage.mono_storage();
        // Seed the shared empty tree and the chain t0 ← t1 ← t2.
        mega_tree::Entity::insert(
            mega_tree::Model {
                id: crate::callisto::entity_ext::generate_id(),
                tree_id: MC04_TREE.to_string(),
                sub_trees: Vec::new(),
                size: 0,
                created_at: chrono::Utc::now().naive_utc(),
                pack_id: String::new(),
                pack_offset: 0,
                commit_id: String::new(),
            }
            .into_active_model(),
        )
        .exec(mono_storage.get_connection())
        .await
        .expect("insert empty tree");
        mega_commit::Entity::insert_many(
            vec![
                mc04_commit_row(700, &[]),
                mc04_commit_row(701, &[700]),
                mc04_commit_row(702, &[701]),
            ]
            .into_iter()
            .map(|m| m.into_active_model())
            .collect::<Vec<_>>(),
        )
        .exec(mono_storage.get_connection())
        .await
        .expect("insert chain");
        // The open CL exists with to_hash = t2, but its listing is empty (the
        // state the backfill exists for).
        let seeded_cl = storage
            .cl_storage()
            .new_cl_model(
                "/",
                "CLMC04BP",
                "backfill probe",
                "main",
                &mc04_sha(700),
                &mc04_sha(702),
                "tester",
            )
            .await
            .expect("seed open CL");

        let commands = vec![RefCommand::new(
            mc04_sha(700),
            mc04_sha(702),
            "refs/heads/main".to_string(),
        )];
        let repo = test_monorepo(
            &storage,
            commands,
            id_set(&[&mc04_sha(701), &mc04_sha(702)]),
            id_set(&[&mc04_sha(701), &mc04_sha(702)]),
        );

        repo.run_mono_post_push_pipeline()
            .await
            .expect("pipeline must run");

        let listing = storage
            .cl_storage()
            .get_cl_commits("CLMC04BP")
            .await
            .expect("read backfilled listing");
        let shas: Vec<String> = listing.iter().map(|r| r.commit_sha.clone()).collect();
        assert_eq!(
            shas,
            vec![mc04_sha(701), mc04_sha(702)],
            "the backfilled listing must be the full (from, to] chain, oldest first"
        );
        assert_eq!(listing[0].author_email, "mc04@example.invalid");

        let cl_after = storage
            .cl_storage()
            .get_cl("CLMC04BP")
            .await
            .expect("get_cl")
            .expect("CL row exists");
        assert_eq!(cl_after.from_hash, seeded_cl.from_hash, "CL from unchanged");
        assert_eq!(cl_after.to_hash, seeded_cl.to_hash, "CL to unchanged");
        assert_eq!(cl_after.title, seeded_cl.title, "CL title unchanged");
        assert_eq!(cl_after.status, seeded_cl.status, "CL status unchanged");
        assert_eq!(
            cl_after.updated_at, seeded_cl.updated_at,
            "the backfill must not touch the CL body (updated_at unchanged)"
        );
    }

    /// MC-04 R1 P2: the other staleness shape — an old listing exists but does
    /// not cover the CL's current `to_hash` (it was built for a previous tip).
    /// The probe must call it stale and the backfill must rebuild the full
    /// chain to the current tip.
    #[tokio::test]
    async fn post_push_pipeline_backfills_stale_cl_commits() {
        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let mono_storage = storage.mono_storage();
        mega_tree::Entity::insert(
            mega_tree::Model {
                id: crate::callisto::entity_ext::generate_id(),
                tree_id: MC04_TREE.to_string(),
                sub_trees: Vec::new(),
                size: 0,
                created_at: chrono::Utc::now().naive_utc(),
                pack_id: String::new(),
                pack_offset: 0,
                commit_id: String::new(),
            }
            .into_active_model(),
        )
        .exec(mono_storage.get_connection())
        .await
        .expect("insert empty tree");
        mega_commit::Entity::insert_many(
            vec![
                mc04_commit_row(800, &[]),
                mc04_commit_row(801, &[800]),
                mc04_commit_row(802, &[801]),
            ]
            .into_iter()
            .map(|m| m.into_active_model())
            .collect::<Vec<_>>(),
        )
        .exec(mono_storage.get_connection())
        .await
        .expect("insert chain");
        let seeded_cl = storage
            .cl_storage()
            .new_cl_model(
                "/",
                "CLMC04ST",
                "stale listing probe",
                "main",
                &mc04_sha(800),
                &mc04_sha(802),
                "tester",
            )
            .await
            .expect("seed open CL");
        // Stage the stale listing: built for the previous tip t1, so it does
        // not contain the current to_hash t2.
        let cl_stg = storage.cl_storage();
        let stale_chain = [Commit::from_mega_model(mc04_commit_row(801, &[800]))];
        let txn = mono_storage
            .get_connection()
            .begin()
            .await
            .expect("begin txn");
        cl_stg
            .save_cl_commits_in_txn("CLMC04ST", &stale_chain, &txn)
            .await
            .expect("stage stale listing");
        txn.commit().await.expect("commit staging txn");

        let commands = vec![RefCommand::new(
            mc04_sha(800),
            mc04_sha(802),
            "refs/heads/main".to_string(),
        )];
        let repo = test_monorepo(
            &storage,
            commands,
            id_set(&[&mc04_sha(801), &mc04_sha(802)]),
            id_set(&[&mc04_sha(801), &mc04_sha(802)]),
        );

        repo.run_mono_post_push_pipeline()
            .await
            .expect("pipeline must run");

        let listing = cl_stg
            .get_cl_commits("CLMC04ST")
            .await
            .expect("read backfilled listing");
        let shas: Vec<String> = listing.iter().map(|r| r.commit_sha.clone()).collect();
        assert_eq!(
            shas,
            vec![mc04_sha(801), mc04_sha(802)],
            "a stale listing (previous tip only) must be rebuilt to the full current chain"
        );

        let cl_after = cl_stg
            .get_cl("CLMC04ST")
            .await
            .expect("get_cl")
            .expect("CL row exists");
        assert_eq!(cl_after.from_hash, seeded_cl.from_hash);
        assert_eq!(cl_after.to_hash, seeded_cl.to_hash);
        assert_eq!(
            cl_after.updated_at, seeded_cl.updated_at,
            "the backfill must not touch the CL body"
        );
    }

    #[tokio::test]
    async fn delete_path_dirty_outbox_skips_published_version() {
        let temp = TempDir::new().expect("temp dir");
        let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
        config.cedar.enforcement = "enforce".to_string();
        let storage = crate::jupiter::tests::test_storage_with_config(temp.path(), config).await;
        storage
            .entity_store()
            .swap(
                &crate::contract::policy::entitystore::generate_entity(&["admin".to_string()], "/")
                    .expect("generate"),
            )
            .expect("baseline snapshot");
        assert!(!storage.entity_store().is_dirty());

        let old = "a".repeat(40);
        storage
            .mono_storage()
            .save_refs(
                crate::callisto::mega_refs::Model::new(
                    "/",
                    "refs/heads/feature".to_owned(),
                    old.clone(),
                    "c".repeat(40),
                    true,
                ),
                None,
            )
            .await
            .expect("seed feature ref");

        let commands = vec![RefCommand::new(
            old,
            ZERO_ID.to_string(),
            "refs/heads/feature".to_string(),
        )];
        let repo = test_monorepo(&storage, commands, HashSet::new(), HashSet::new());
        repo.persist_mono_branch_cl_mega_refs_transaction()
            .await
            .expect("delete persist");

        let conn = storage.mono_storage().get_connection().clone();
        let rows = crate::callisto::authz_notify_outbox::Entity::find()
            .all(&conn)
            .await
            .expect("outbox");
        assert_eq!(rows.len(), 1);
        assert!(rows[0].dirty, "delete path is an unversioned dirty mark");
        assert!(rows[0].version.is_none());
        assert!(rows[0].replayed_at.is_some());
        assert_eq!(
            crate::jupiter::storage::push_queue_storage::PushQueueStorage::load_published_version(
                &conn
            )
            .await
            .expect("watermark"),
            0,
            "delete compensate must not CAS published_version"
        );
    }

    async fn seed_root_with_dir(storage: &Storage, dir: &str) -> (String, String) {
        seed_root_with_dir_message(storage, dir, &test_commit("root with dir").message).await
    }

    async fn seed_root_with_dir_message(
        storage: &Storage,
        dir: &str,
        message: &str,
    ) -> (String, String) {
        let blob_id = storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from_static(b"keep"))
            .await
            .expect("blob");
        let leaf = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            ObjectHash::from_str(&blob_id).expect("blob hash"),
            ".gitkeep".to_string(),
        )])
        .expect("leaf");
        let root = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            leaf.id,
            dir.to_string(),
        )])
        .expect("root");
        let commit = test_commit(message);
        let commit = Commit::new(commit.author, commit.committer, root.id, vec![], message);
        let commit_id = commit.id.to_string();
        let tree_id = root.id.to_string();
        storage
            .mono_storage()
            .save_mega_trees(
                vec![leaf, root],
                ObjectHash::from_str(&commit_id).unwrap(),
                None,
            )
            .await
            .expect("trees");
        storage
            .mono_storage()
            .save_mega_commits(vec![commit], None)
            .await
            .expect("commit");
        storage
            .mono_storage()
            .save_refs(
                crate::callisto::mega_refs::Model::new(
                    "/",
                    MEGA_BRANCH_NAME.to_owned(),
                    commit_id.clone(),
                    tree_id.clone(),
                    false,
                ),
                None,
            )
            .await
            .expect("root ref");
        (commit_id, tree_id)
    }

    const FU02_SIGNED_ROOT_MESSAGE: &str = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n iQFU02ServerArmor\n -----END PGP SIGNATURE-----\n\nsigned root subject\n\nroot body\n";

    async fn fu02_materialized_commit(storage: &Storage, path: &str) -> Commit {
        let head = crate::ceres::code_edit::utils::create_repo_commit(storage, path)
            .await
            .expect("materialize");
        assert_ne!(head, ZERO_ID);
        Commit::from_mega_model(
            storage
                .mono_storage()
                .get_commit_by_hash(&head)
                .await
                .expect("load commit")
                .expect("materialized commit row"),
        )
    }

    #[tokio::test]
    async fn fu02_materialize_strips_root_signature() {
        let _lock = materialize::lock_materialize_tests().await;
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir_message(&storage, "foo", FU02_SIGNED_ROOT_MESSAGE).await;
        let commit = fu02_materialized_commit(&storage, "/foo").await;
        let parts = split_commit_message(&commit.message);
        assert!(
            parts.headers.is_empty(),
            "materialized commit must not copy root headers: {:?}",
            parts.headers
        );
        assert_eq!(parts.body, "signed root subject\n\nroot body\n");
        assert_eq!(commit_body_subject(parts.body), "signed root subject");
        assert!(!commit.message.contains("PGP SIGNATURE"));
        assert!(!commit.message.contains("iQFU02ServerArmor"));
    }

    #[tokio::test]
    async fn fu02_materialize_message_framed() {
        use git_internal::internal::object::ObjectTrait;

        let _lock = materialize::lock_materialize_tests().await;
        for (root_message, body) in [
            (
                FU02_SIGNED_ROOT_MESSAGE,
                "signed root subject\n\nroot body\n",
            ),
            ("\nunsigned root subject\n", "unsigned root subject\n"),
            ("root with dir", "root with dir"),
            ("\n", ""),
        ] {
            let temp = TempDir::new().expect("temp");
            let storage = test_storage(temp.path()).await;
            seed_root_with_dir_message(&storage, "foo", root_message).await;
            let commit = fu02_materialized_commit(&storage, "/foo").await;
            assert_eq!(commit.message, format!("\n{body}"));
            let raw = String::from_utf8(commit.to_data().expect("commit bytes")).expect("utf8");
            let (header, raw_body) = raw.split_once("\n\n").expect("header/body blank line");
            assert!(
                header
                    .lines()
                    .last()
                    .expect("committer")
                    .starts_with("committer ")
            );
            assert!(!header.contains("gpgsig"));
            assert_eq!(raw_body, body);
            let reparsed = Commit::from_bytes(raw.as_bytes(), commit.id).expect("reparse");
            assert_eq!(reparsed.message, commit.message);
        }
    }

    /// ADR-FU-07 (review morphology): retrying an orphan push re-carries the
    /// same, now-known commit and gets the first-push text again.
    #[tokio::test]
    async fn fu09_review_orphan_retry_text() {
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let orphan = test_commit("fu09 orphan");
        let orphan = Commit::new(
            orphan.author,
            orphan.committer,
            orphan.tree_id,
            vec![],
            &orphan.message,
        );
        storage
            .mono_storage()
            .save_mega_commits(vec![orphan.clone()], None)
            .await
            .expect("orphan commit");
        let tip = orphan.id.to_string();
        let cmd = RefCommand::new(
            ZERO_ID.to_string(),
            tip.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let mut texts = Vec::new();
        for new_ids in [id_set(&[&tip]), HashSet::new()] {
            let repo = test_monorepo(&storage, vec![cmd.clone()], id_set(&[&tip]), new_ids);
            let err = repo
                .validate_incoming_push()
                .await
                .expect_err("orphan push");
            texts.push(err.to_string());
        }
        assert_eq!(
            texts,
            [
                "Other error: Can not init directory under monorepo directory!",
                "Other error: Can not init directory under monorepo directory!"
            ]
        );
    }

    #[tokio::test]
    async fn fu10_trunk_creation_path_cases() {
        let _lock = materialize::lock_materialize_tests().await;
        let (temp, storage, _rt, _rc, _child, path_commit, _path) =
            trunk_path_fixture("project", "path tip").await;
        let tip = path_commit.id.to_string();
        storage
            .mono_storage()
            .upsert_tombstone("/project/gone", MEGA_BRANCH_NAME, &tip, &"b".repeat(40))
            .await
            .expect("tombstone");
        let zero = RefCommand::new(
            ZERO_ID.to_string(),
            tip.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let update = RefCommand::new(tip.clone(), tip.clone(), MEGA_BRANCH_NAME.to_string());
        let cases = [
            ("/project/new", &zero, Some("/project/new")),
            ("/project", &zero, None),
            ("/project/gone", &zero, None),
            ("/project/new", &update, None),
        ];
        for (repo_path, cmd, expected) in cases {
            let repo = trunk_monorepo(
                &storage,
                repo_path,
                vec![cmd.clone()],
                HashSet::new(),
                HashSet::new(),
                None,
            )
            .await;
            let creation = repo.trunk_creation_path(cmd).await.expect("creation path");
            assert_eq!(creation.as_deref(), expected, "{repo_path}");
        }

        // Without a row, a path that resolves to a tree is not a creation; a
        // blob at the path does not count as a tree.
        mega_refs::Entity::delete_many()
            .filter(mega_refs::Column::Path.eq("/project"))
            .exec(storage.mono_storage().get_connection())
            .await
            .expect("drop /project row");
        for (repo_path, expected) in [
            ("/project", None),
            ("/project/x.txt", Some("/project/x.txt")),
        ] {
            let repo = trunk_monorepo(
                &storage,
                repo_path,
                vec![zero.clone()],
                HashSet::new(),
                HashSet::new(),
                None,
            )
            .await;
            let creation = repo
                .trunk_creation_path(&zero)
                .await
                .expect("creation path");
            assert_eq!(creation.as_deref(), expected, "{repo_path}");
        }

        let review = test_storage(&temp.path().join("review")).await;
        let repo = trunk_monorepo(
            &review,
            "/project/new",
            vec![zero.clone()],
            HashSet::new(),
            HashSet::new(),
            None,
        )
        .await;
        let creation = repo.trunk_creation_path(&zero).await.expect("review");
        assert_eq!(creation, None, "review morphology never classifies");
    }

    #[tokio::test]
    async fn fu10_outside_roots_rejected_before_chain() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, child, path_commit, _path) =
            trunk_path_fixture("project", "path tip").await;
        let orphan = Commit::from_tree_id(child.id, vec![], "fu10 orphan");
        let fork = Commit::from_tree_id(child.id, vec![path_commit.id], "fu10 fork");
        storage
            .mono_storage()
            .save_mega_commits(vec![orphan.clone(), fork.clone()], None)
            .await
            .expect("commits");
        for tip in [orphan.id.to_string(), fork.id.to_string()] {
            let cmd = RefCommand::new(
                ZERO_ID.to_string(),
                tip.clone(),
                MEGA_BRANCH_NAME.to_string(),
            );
            let repo = trunk_monorepo(
                &storage,
                "/outside/fu10",
                vec![cmd],
                id_set(&[&tip]),
                id_set(&[&tip]),
                None,
            )
            .await;
            let err = repo
                .validate_incoming_push()
                .await
                .expect_err("outside the roots");
            assert!(
                matches!(
                    &err,
                    MegaError::PathPolicy(PathPolicyError::NotAllowed { path, .. })
                        if path == "/outside/fu10"
                ),
                "{err}"
            );
            assert!(
                err.to_string().starts_with("MONO_PATH_NOT_ALLOWED: "),
                "{err}"
            );
        }
    }

    #[tokio::test]
    async fn fu10_orphan_allowed_root_uninitialized() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, child, _path_commit, _path) =
            trunk_path_fixture("project", "path tip").await;
        let orphan = Commit::from_tree_id(child.id, vec![], "fu10 orphan");
        storage
            .mono_storage()
            .save_mega_commits(vec![orphan.clone()], None)
            .await
            .expect("orphan");
        let tip = orphan.id.to_string();
        let cmd = RefCommand::new(
            ZERO_ID.to_string(),
            tip.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let mut texts = Vec::new();
        // First push (tip new) and verbatim retry (tip already stored).
        for new_ids in [id_set(&[&tip]), HashSet::new()] {
            let repo = trunk_monorepo(
                &storage,
                "/project/fresh",
                vec![cmd.clone()],
                id_set(&[&tip]),
                new_ids,
                None,
            )
            .await;
            let err = repo
                .validate_incoming_push()
                .await
                .expect_err("orphan on an allowed root");
            assert!(
                matches!(
                    &err,
                    MegaError::PathPolicy(PathPolicyError::Uninitialized { path })
                        if path == "/project/fresh"
                ),
                "{err}"
            );
            texts.push(err.to_string());
        }
        assert_eq!(texts[0], texts[1]);

        // Not a creation (tombstone; tree without a row): the orphan keeps
        // its own rejection.
        storage
            .mono_storage()
            .upsert_tombstone("/project/gone", MEGA_BRANCH_NAME, &tip, &"b".repeat(40))
            .await
            .expect("tombstone");
        mega_refs::Entity::delete_many()
            .filter(mega_refs::Column::Path.eq("/project"))
            .exec(storage.mono_storage().get_connection())
            .await
            .expect("drop /project row");
        for repo_path in ["/project/gone", "/project"] {
            let repo = trunk_monorepo(
                &storage,
                repo_path,
                vec![cmd.clone()],
                id_set(&[&tip]),
                HashSet::new(),
                None,
            )
            .await;
            let err = repo
                .validate_incoming_push()
                .await
                .expect_err("orphan outside a creation");
            assert!(matches!(err, MegaError::OrphanChain), "{repo_path}: {err}");
        }
    }

    #[tokio::test]
    async fn fu10_fork_creation_allowed_root_lands() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, _child, path_commit, _path) =
            trunk_path_fixture("project", "path tip").await;
        let tree = Tree::from_tree_items(vec![blob_item(
            "f.txt",
            "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        )])
        .unwrap();
        let fork = Commit::from_tree_id(tree.id, vec![path_commit.id], "fu10 fork");
        storage
            .mono_storage()
            .save_mega_trees(vec![tree], fork.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![fork.clone()], None)
            .await
            .unwrap();
        let tip = fork.id.to_string();
        let cmd = RefCommand::new(
            ZERO_ID.to_string(),
            tip.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            "/project/forked",
            vec![cmd],
            id_set(&[&tip]),
            id_set(&[&tip]),
            None,
        )
        .await;
        repo.finalize_receive_pack()
            .await
            .expect("fork-type creation under an allowed root");
        let pref = storage
            .mono_storage()
            .get_main_ref("/project/forked")
            .await
            .unwrap()
            .expect("created row");
        assert_eq!(pref.ref_commit_hash, tip);
    }

    #[tokio::test]
    async fn fu10_b3_creation_reclassifies_under_lock() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, child, path_commit, _path) =
            trunk_path_fixture("project", "path tip").await;
        let fork = Commit::from_tree_id(child.id, vec![path_commit.id], "fu10 b3");
        storage
            .mono_storage()
            .save_mega_commits(vec![fork.clone()], None)
            .await
            .expect("fork");
        let tip = fork.id.to_string();
        let cmd = RefCommand::new(
            ZERO_ID.to_string(),
            tip.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            "/outside/b3",
            vec![cmd.clone()],
            id_set(&[&tip]),
            id_set(&[&tip]),
            None,
        )
        .await;
        // Skip the admission gate: finalize_trunk_push lands the chain through
        // MonoWriteQueue, whose B3 re-check refuses the creation; the queue
        // message comes back as the typed error.
        let mono = storage.mono_storage();
        let root_before = mono.get_main_ref("/").await.unwrap().unwrap();
        let err = repo
            .finalize_trunk_push()
            .await
            .expect_err("B3 must reclassify the creation");
        assert!(
            matches!(
                &err,
                MegaError::PathPolicy(PathPolicyError::NotAllowed { path, .. })
                    if path == "/outside/b3"
            ),
            "{err}"
        );
        let root_after = mono.get_main_ref("/").await.unwrap().unwrap();
        assert_eq!(root_after.ref_commit_hash, root_before.ref_commit_hash);
        assert_eq!(root_after.ref_tree_hash, root_before.ref_tree_hash);
        assert!(mono.get_main_ref("/outside/b3").await.unwrap().is_none());
        let row = push_queue::Entity::find()
            .filter(push_queue::Column::Path.eq("/outside/b3"))
            .one(mono.get_connection())
            .await
            .unwrap()
            .expect("push_queue row");
        assert_eq!(row.status, PushQueueStatusEnum::Failed);
        assert_eq!(row.failure_type, Some(PushQueueFailureEnum::PushFailure));
        assert!(
            row.error_message.as_deref().is_some_and(
                |m| m.starts_with("MONO_PATH_NOT_ALLOWED: cannot create \"/outside/b3\"")
            ),
            "{:?}",
            row.error_message
        );
        let other = MegaError::Other("non-fast-forward".into());
        let kept = repo.typed_creation_rejection("/outside/b3", other);
        assert!(matches!(kept, MegaError::Other(_)), "{kept}");
    }

    #[tokio::test]
    async fn tp09_materialize_skips_when_tombstone_path_missing_from_root() {
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir(&storage, "other").await;
        storage
            .mono_storage()
            .upsert_tombstone("/foo", MEGA_BRANCH_NAME, &"a".repeat(40), &"b".repeat(40))
            .await
            .unwrap();
        let head = crate::ceres::code_edit::utils::create_repo_commit(&storage, "/foo")
            .await
            .unwrap();
        assert_eq!(head, ZERO_ID);
        assert!(
            storage
                .mono_storage()
                .get_main_ref("/foo")
                .await
                .unwrap()
                .is_none()
        );
        assert!(
            storage
                .mono_storage()
                .get_tombstone("/foo", MEGA_BRANCH_NAME)
                .await
                .unwrap()
                .is_some(),
            "skip must keep the tombstone"
        );
    }

    #[tokio::test]
    async fn tp09_materialize_continues_from_tombstone_then_deletes_it() {
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir(&storage, "foo").await;
        let old_tip = "119bc457cb05b52dfb0d6b14f66d9a8a52d09e25";
        storage
            .mono_storage()
            .upsert_tombstone("/foo", MEGA_BRANCH_NAME, old_tip, &"b".repeat(40))
            .await
            .unwrap();
        let head = crate::ceres::code_edit::utils::create_repo_commit(&storage, "/foo")
            .await
            .unwrap();
        assert_ne!(head, ZERO_ID);
        let commit = storage
            .mono_storage()
            .get_commit_by_hash(&head)
            .await
            .unwrap()
            .expect("commit");
        let parents: Vec<String> = serde_json::from_value(commit.parents_id).unwrap();
        assert_eq!(parents, vec![old_tip.to_string()]);
        assert!(
            storage
                .mono_storage()
                .get_tombstone("/foo", MEGA_BRANCH_NAME)
                .await
                .unwrap()
                .is_none(),
            "revival must delete the tombstone"
        );
        let row = storage
            .mono_storage()
            .get_main_ref("/foo")
            .await
            .unwrap()
            .unwrap();
        assert_eq!(row.ref_commit_hash, head);
    }

    async fn advance_root_dir(
        storage: &Storage,
        dir: &str,
        blob: &'static [u8],
    ) -> (String, String) {
        let mono = storage.mono_storage();
        let old = mono.get_main_ref("/").await.unwrap().expect("root ref");
        let blob_id = storage
            .git_service
            .save_object_from_raw(bytes::Bytes::from_static(blob))
            .await
            .expect("blob");
        let leaf = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            ObjectHash::from_str(&blob_id).expect("blob hash"),
            ".gitkeep".to_string(),
        )])
        .expect("leaf");
        let root = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Tree,
            leaf.id,
            dir.to_string(),
        )])
        .expect("root");
        let commit = test_commit("advanced root");
        let parent = ObjectHash::from_str(&old.ref_commit_hash).unwrap();
        let commit = Commit::new(
            commit.author,
            commit.committer,
            root.id,
            vec![parent],
            &commit.message,
        );
        let commit_id = commit.id.to_string();
        let tree_id = root.id.to_string();
        mono.save_mega_trees(
            vec![leaf, root],
            ObjectHash::from_str(&commit_id).unwrap(),
            None,
        )
        .await
        .expect("trees");
        mono.save_mega_commits(vec![commit], None)
            .await
            .expect("commit");
        let txn = mono.get_connection().begin().await.unwrap();
        let ok = mono
            .cas_update_root_main_ref_in_txn(
                &txn,
                Some(&old.ref_commit_hash),
                Some(&old.ref_tree_hash),
                &commit_id,
                &tree_id,
            )
            .await
            .unwrap();
        assert!(ok, "root CAS must succeed");
        txn.commit().await.unwrap();
        (commit_id, tree_id)
    }

    #[tokio::test]
    async fn tp10_materialize_abandons_when_root_advances_after_walk() {
        let _lock = materialize::lock_materialize_tests().await;
        materialize::reset_materialize_test_counters();
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir(&storage, "foo").await;
        let mut first = true;
        let refs = materialize::materialize_path_refs_with_hook(&storage, "/foo", false, || {
            let s = storage.clone();
            let run = first;
            first = false;
            async move {
                if run {
                    advance_root_dir(&s, "foo", b"next").await;
                }
            }
        })
        .await
        .expect("retry after abandon must succeed");
        assert!(
            materialize::ABANDON_COUNT.load(std::sync::atomic::Ordering::SeqCst) >= 1,
            "lock insert must abandon the stale walk"
        );
        let row = refs
            .iter()
            .find(|r| r.ref_name == MEGA_BRANCH_NAME)
            .expect("main ref");
        let root = storage
            .mono_storage()
            .get_main_ref("/")
            .await
            .unwrap()
            .unwrap();
        let root_tree = Tree::from_mega_model(
            storage
                .mono_storage()
                .get_tree_by_hash(&root.ref_tree_hash)
                .await
                .unwrap()
                .unwrap(),
        );
        let foo_id = root_tree
            .tree_items
            .iter()
            .find(|i| i.name == "foo")
            .expect("foo")
            .id
            .to_string();
        assert_eq!(row.ref_tree_hash, foo_id);
        assert_ne!(row.ref_commit_hash, ZERO_ID);
    }

    #[tokio::test]
    async fn tp10_materialize_retries_exhausted_returns_error_not_empty_refs() {
        let _lock = materialize::lock_materialize_tests().await;
        materialize::reset_materialize_test_counters();
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir(&storage, "foo").await;
        let err = materialize::materialize_path_refs_with_hook(&storage, "/foo", false, || {
            let s = storage.clone();
            async move {
                advance_root_dir(&s, "foo", b"spin").await;
            }
        })
        .await
        .expect_err("retries exhausted");
        assert!(matches!(err, MegaError::MaterializeAborted));
        let mapped: ProtocolError = err.into();
        assert!(matches!(mapped, ProtocolError::AdvertiseFailed));
        assert!(
            storage
                .mono_storage()
                .get_main_ref("/foo")
                .await
                .unwrap()
                .is_none(),
            "abandon must not insert"
        );
        let create_err = crate::ceres::code_edit::utils::create_repo_commit(&storage, "/missing")
            .await
            .unwrap();
        assert_eq!(
            create_err, ZERO_ID,
            "path absent still advertises as empty, not MaterializeAborted"
        );
    }

    #[tokio::test]
    async fn tp10_not_exists_rereads_persisted_row() {
        let _lock = materialize::lock_materialize_tests().await;
        materialize::reset_materialize_test_counters();
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir(&storage, "foo").await;
        let dummy_commit = "aa".repeat(20);
        let dummy_tree = "bb".repeat(20);
        storage
            .mono_storage()
            .save_refs(
                crate::callisto::mega_refs::Model::new(
                    "/foo",
                    MEGA_BRANCH_NAME.to_owned(),
                    dummy_commit.clone(),
                    dummy_tree.clone(),
                    false,
                ),
                None,
            )
            .await
            .unwrap();
        let refs =
            materialize::materialize_path_refs_with_hook(&storage, "/foo", true, || async {})
                .await
                .expect("NOT EXISTS re-read");
        let row = refs
            .iter()
            .find(|r| r.ref_name == MEGA_BRANCH_NAME)
            .expect("main");
        assert_eq!(row.ref_commit_hash, dummy_commit);
        assert_eq!(row.ref_tree_hash, dummy_tree);
    }

    #[tokio::test]
    async fn tp10_retry_bypasses_heads_exist() {
        let _lock = materialize::lock_materialize_tests().await;
        materialize::reset_materialize_test_counters();
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir(&storage, "foo").await;
        let dummy_commit = "cc".repeat(20);
        let dummy_tree = "dd".repeat(20);
        let mut n = 0u8;
        let _refs = materialize::materialize_path_refs_with_hook(&storage, "/foo", false, || {
            n += 1;
            let s = storage.clone();
            let insert = n == 1;
            let dummy_commit = dummy_commit.clone();
            let dummy_tree = dummy_tree.clone();
            async move {
                if insert {
                    s.mono_storage()
                        .save_refs(
                            crate::callisto::mega_refs::Model::new(
                                "/foo",
                                MEGA_BRANCH_NAME.to_owned(),
                                dummy_commit,
                                dummy_tree,
                                false,
                            ),
                            None,
                        )
                        .await
                        .unwrap();
                    advance_root_dir(&s, "foo", b"next").await;
                }
            }
        })
        .await
        .expect("retry after concurrent insert");
        assert!(
            materialize::WALK_COUNT.load(std::sync::atomic::Ordering::SeqCst) >= 2,
            "retry must bypass heads_exist and walk again"
        );
    }

    #[tokio::test]
    async fn tp10_refs_with_head_hash_materializes_without_race() {
        let _lock = materialize::lock_materialize_tests().await;
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        seed_root_with_dir(&storage, "foo").await;
        let mut repo = test_monorepo(&storage, vec![], HashSet::new(), HashSet::new());
        repo.path = PathBuf::from("/foo");
        let (head, refs) = repo.refs_with_head_hash().await.expect("advertise");
        assert_ne!(head, ZERO_ID);
        assert!(refs.iter().any(|r| r.default_branch));
        let via_create = crate::ceres::code_edit::utils::create_repo_commit(&storage, "/foo")
            .await
            .unwrap();
        assert_eq!(head, via_create);
    }

    #[tokio::test]
    async fn tp13_review_index_writes_null_watermark() {
        use crate::jupiter::storage::blob_path_index::BlobPathIndexMode;

        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let blob = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        let tree =
            Tree::from_tree_items(vec![git_internal::internal::object::tree::TreeItem::new(
                TreeItemMode::Blob,
                ObjectHash::from_str(blob).unwrap(),
                "readme.txt".to_string(),
            )])
            .unwrap();
        let commit = ObjectHash::from_str("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb").unwrap();
        mono.save_mega_trees(vec![tree.clone()], commit, None)
            .await
            .unwrap();
        let stats = mono
            .index_tree_blob_paths(&tree.id.to_string(), "/", BlobPathIndexMode::Review)
            .await
            .unwrap();
        assert!(!stats.skipped);
        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].path, "/readme.txt");
        assert!(rows[0].indexed_push_id.is_none());
    }

    #[tokio::test]
    async fn tp13_c_segment_after_commit_uses_queue_watermark() {
        use crate::{
            callisto::mega_refs, common::utils::MEGA_BRANCH_NAME,
            jupiter::storage::blob_path_index::BlobPathIndexMode,
        };

        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let blob = "cccccccccccccccccccccccccccccccccccccccc";
        let tree =
            Tree::from_tree_items(vec![git_internal::internal::object::tree::TreeItem::new(
                TreeItemMode::Blob,
                ObjectHash::from_str(blob).unwrap(),
                "q.txt".to_string(),
            )])
            .unwrap();
        let commit = ObjectHash::from_str("dddddddddddddddddddddddddddddddddddddddd").unwrap();
        mono.save_mega_trees(vec![tree.clone()], commit, None)
            .await
            .unwrap();
        mono.save_refs(
            mega_refs::Model::new(
                "/q",
                MEGA_BRANCH_NAME.to_owned(),
                commit.to_string(),
                tree.id.to_string(),
                false,
            ),
            None,
        )
        .await
        .unwrap();

        // C-segment runs after B3 commit (lock released); this is the same
        // entry `execute_b3` calls once the txn has committed.
        let stats = mono
            .index_blob_paths_c_segment("/q", BlobPathIndexMode::Queue { push_id: 42 })
            .await
            .unwrap();
        assert!(!stats.skipped);
        let rows = mono.list_blob_paths().await.unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].path, "/q/q.txt");
        assert_eq!(rows[0].indexed_push_id, Some(42));
    }

    #[test]
    fn trunk_nff_align_appends_fetch_reset_once() {
        let raw = "non-fast-forward: ref_commit_hash does not match old_id";
        let aligned = trunk_nff_align_message(raw);
        assert!(aligned.contains("git fetch && git reset --hard origin/main"));
        assert_eq!(trunk_nff_align_message(&aligned), aligned);
        assert_eq!(trunk_nff_align_message("other"), "other");
        let broken = "push chain is broken: base aaa is not on the first-parent chain of tip bbb";
        let broken_aligned = trunk_nff_align_message(broken);
        assert!(broken_aligned.contains("git fetch && git reset --hard origin/main"));
        assert_eq!(trunk_nff_align_message(&broken_aligned), broken_aligned);
    }

    #[tokio::test]
    async fn tp17_trunk_advertise_omits_cl_refs_review_keeps_them() {
        let _lock = materialize::lock_materialize_tests().await;
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let (commit_id, tree_id) = seed_root_with_dir(&storage, "foo").await;
        storage
            .mono_storage()
            .save_refs(
                mega_refs::Model::new(
                    "/foo",
                    MEGA_BRANCH_NAME.to_owned(),
                    commit_id.clone(),
                    tree_id.clone(),
                    false,
                ),
                None,
            )
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_refs(
                mega_refs::Model::new(
                    "/foo",
                    "refs/cl/archived".to_owned(),
                    commit_id,
                    tree_id,
                    true,
                ),
                None,
            )
            .await
            .unwrap();

        let mut review = test_monorepo(&storage, vec![], HashSet::new(), HashSet::new());
        review.path = PathBuf::from("/foo");
        let (_head, refs) = review
            .refs_with_head_hash()
            .await
            .expect("review advertise");
        assert!(
            refs.iter().any(|r| r.ref_name == "refs/cl/archived"),
            "review morphology advertises archived CL refs: {:?}",
            refs.iter().map(|r| r.ref_name.as_str()).collect::<Vec<_>>()
        );

        let trunk_temp = TempDir::new().expect("trunk temp");
        let trunk_storage = trunk_storage(trunk_temp.path()).await;
        let (commit_id, tree_id) = seed_root_with_dir(&trunk_storage, "foo").await;
        trunk_storage
            .mono_storage()
            .save_refs(
                mega_refs::Model::new(
                    "/foo",
                    MEGA_BRANCH_NAME.to_owned(),
                    commit_id.clone(),
                    tree_id.clone(),
                    false,
                ),
                None,
            )
            .await
            .unwrap();
        trunk_storage
            .mono_storage()
            .save_refs(
                mega_refs::Model::new(
                    "/foo",
                    "refs/cl/archived".to_owned(),
                    commit_id,
                    tree_id,
                    true,
                ),
                None,
            )
            .await
            .unwrap();
        let repo = trunk_monorepo(
            &trunk_storage,
            "/foo",
            vec![],
            HashSet::new(),
            HashSet::new(),
            Some("tester".into()),
        )
        .await;
        let (_head, refs) = repo.refs_with_head_hash().await.expect("trunk advertise");
        assert!(
            refs.iter().all(|r| r.ref_name != "refs/cl/archived"),
            "trunk morphology must not advertise CL refs: {:?}",
            refs.iter().map(|r| r.ref_name.as_str()).collect::<Vec<_>>()
        );
        assert!(refs.iter().any(|r| r.ref_name == MEGA_BRANCH_NAME));
    }

    #[tokio::test]
    async fn tp17_trunk_finalize_rejects_delete_without_cl() {
        let temp = TempDir::new().expect("temp");
        let storage = trunk_storage(temp.path()).await;
        let cmd = RefCommand::new(
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
            ZERO_ID.to_string(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            "/foo",
            vec![cmd],
            HashSet::new(),
            HashSet::new(),
            Some("tester".into()),
        )
        .await;
        let err = repo
            .finalize_receive_pack()
            .await
            .expect_err("trunk delete must be rejected");
        assert!(
            err.to_string()
                .contains("trunk push rejects delete commands"),
            "{err}"
        );
        let cl_count = mega_cl::Entity::find()
            .count(storage.mono_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(cl_count, 0);
        let cl_refs = mega_refs::Entity::find()
            .filter(mega_refs::Column::IsCl.eq(true))
            .count(storage.mono_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(cl_refs, 0);
    }

    #[tokio::test]
    async fn tp18_trunk_validate_rejects_non_main_ref() {
        let temp = TempDir::new().expect("temp");
        let storage = trunk_storage(temp.path()).await;
        let cmd = RefCommand::new(
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".into(),
            "refs/heads/dev".to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            "/foo",
            vec![cmd],
            HashSet::new(),
            HashSet::new(),
            Some("tester".into()),
        )
        .await;
        let err = repo
            .validate_incoming_push()
            .await
            .expect_err("trunk must reject refs/heads/dev at B0");
        assert!(err.to_string().contains("only public branch"), "{err}");
        assert!(err.to_string().contains("refs/heads/dev"), "{err}");
    }

    #[tokio::test]
    async fn tp18_review_validate_does_not_use_trunk_branch_reject() {
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let cmd = RefCommand::new(
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".into(),
            "refs/heads/dev".to_string(),
        );
        let repo = test_monorepo(&storage, vec![cmd], HashSet::new(), HashSet::new());
        let err = repo
            .validate_incoming_push()
            .await
            .expect_err("review still validates the chain");
        assert!(
            !err.to_string().contains("only public branch"),
            "review must not use the trunk unique-branch reject: {err}"
        );
    }

    #[tokio::test]
    async fn tp18_review_still_refuses_delete_main() {
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let cmd = RefCommand::new(
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".into(),
            ZERO_ID.to_string(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = test_monorepo(&storage, vec![cmd.clone()], HashSet::new(), HashSet::new());
        let err = repo
            .apply_cl_mega_ref_for_push_command(&cmd, None)
            .await
            .expect_err("UN-16 must still refuse deleting main under review");
        assert!(
            err.to_string()
                .contains("refusing to delete the main branch ref"),
            "{err}"
        );
    }

    #[tokio::test]
    async fn cas_delete_does_not_remove_moved_cl_ref() {
        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let old = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        let new = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
        let tree = "cccccccccccccccccccccccccccccccccccccccc";
        let ref_name = "refs/cl/FC09CAS01";
        storage
            .mono_storage()
            .save_refs(
                crate::callisto::mega_refs::Model::new(
                    "/",
                    ref_name.to_owned(),
                    old.to_owned(),
                    tree.to_owned(),
                    true,
                ),
                None,
            )
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_or_update_cl_ref("/", ref_name, new, tree)
            .await
            .unwrap();

        let cmd = RefCommand::new(old.to_string(), ZERO_ID.to_string(), ref_name.to_string());
        let repo = test_monorepo(&storage, vec![cmd.clone()], HashSet::new(), HashSet::new());
        let err = repo
            .apply_cl_mega_ref_for_push_command(&cmd, None)
            .await
            .expect_err("stale CL delete must conflict");
        assert!(
            err.to_string().contains("moved since advertisement"),
            "{err}"
        );
        let kept = storage
            .mono_storage()
            .get_ref_by_name(ref_name)
            .await
            .unwrap()
            .expect("moved CL ref must remain");
        assert_eq!(kept.ref_commit_hash, new);
    }

    #[tokio::test]
    async fn tp17_trunk_finalize_n1_lands_client_tip_and_records_requester() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, _child, path_commit, path) =
            trunk_path_fixture("p17n1", "path tip").await;
        let new_child = Tree::from_tree_items(vec![blob_item(
            "y.txt",
            "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        )])
        .unwrap();
        let new_commit = Commit::from_tree_id(new_child.id, vec![path_commit.id], "n1");
        storage
            .mono_storage()
            .save_mega_trees(vec![new_child], new_commit.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![new_commit.clone()], None)
            .await
            .unwrap();
        let new_id = new_commit.id.to_string();
        let cmd = RefCommand::new(
            path_commit.id.to_string(),
            new_id.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            &path,
            vec![cmd],
            id_set(&[&new_id]),
            id_set(&[&new_id]),
            None,
        )
        .await;
        repo.finalize_receive_pack()
            .await
            .expect("trunk N=1 finalize");
        let pref = storage
            .mono_storage()
            .get_main_ref(&path)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(pref.ref_commit_hash, new_id);
        let cl_refs = mega_refs::Entity::find()
            .filter(mega_refs::Column::IsCl.eq(true))
            .count(storage.mono_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(cl_refs, 0, "trunk push must not write refs/cl/*");
        let cl_count = mega_cl::Entity::find()
            .count(storage.mono_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(cl_count, 0, "trunk push must not create CLs");
        let row = push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(PushQueueKindEnum::Push))
            .one(storage.mono_storage().get_connection())
            .await
            .unwrap()
            .expect("push_queue row");
        assert_eq!(row.status, PushQueueStatusEnum::Done);
        assert!(
            row.requester.is_none(),
            "push_auth=none records NULL requester"
        );
    }

    #[tokio::test]
    async fn tp17_trunk_finalize_token_requester_and_n_gt1_notice() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, _child, path_commit, path) =
            trunk_path_fixture("p17n3", "path tip").await;
        let t1 = Tree::from_tree_items(vec![blob_item(
            "a.txt",
            "1111111111111111111111111111111111111111",
        )])
        .unwrap();
        let t2 = Tree::from_tree_items(vec![blob_item(
            "b.txt",
            "2222222222222222222222222222222222222222",
        )])
        .unwrap();
        let t3 = Tree::from_tree_items(vec![blob_item(
            "c.txt",
            "3333333333333333333333333333333333333333",
        )])
        .unwrap();
        let c1 = Commit::from_tree_id(t1.id, vec![path_commit.id], "c1");
        let c2 = Commit::from_tree_id(t2.id, vec![c1.id], "c2");
        let c3 = Commit::from_tree_id(t3.id, vec![c2.id], "c3");
        storage
            .mono_storage()
            .save_mega_trees(vec![t1, t2, t3.clone()], c3.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone(), c2.clone(), c3.clone()], None)
            .await
            .unwrap();
        let new_id = c3.id.to_string();
        let cmd = RefCommand::new(
            path_commit.id.to_string(),
            new_id.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            &path,
            vec![cmd],
            id_set(&[&c1.id.to_string(), &c2.id.to_string(), &new_id]),
            id_set(&[&c1.id.to_string(), &c2.id.to_string(), &new_id]),
            Some("ci".into()),
        )
        .await;
        repo.finalize_receive_pack()
            .await
            .expect("trunk N>1 finalize");
        let pref = storage
            .mono_storage()
            .get_main_ref(&path)
            .await
            .unwrap()
            .unwrap();
        assert_ne!(pref.ref_commit_hash, new_id, "N>1 must squash");
        let squash = storage
            .mono_storage()
            .get_commit_by_hash(&pref.ref_commit_hash)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(squash.tree, t3.id.to_string());
        let parents: Vec<String> = serde_json::from_value(squash.parents_id).unwrap();
        assert_eq!(parents, vec![path_commit.id.to_string()]);
        let notice = repo.receive_pack_notice().expect("ADR-TP-18 squash notice");
        assert!(
            notice.contains(&pref.ref_commit_hash),
            "sideband must name the squash id: {notice}"
        );
        assert!(notice.contains("git fetch && git reset --hard origin/main"));
        let row = push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(PushQueueKindEnum::Push))
            .one(storage.mono_storage().get_connection())
            .await
            .unwrap()
            .expect("push_queue row");
        assert_eq!(row.requester.as_deref(), Some("ci"));
    }

    #[tokio::test]
    async fn tp17_trunk_finalize_nff_includes_align_command() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, _child, path_commit, path) =
            trunk_path_fixture("p17nff", "path tip").await;
        let landed = Tree::from_tree_items(vec![blob_item(
            "y.txt",
            "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        )])
        .unwrap();
        let landed_commit = Commit::from_tree_id(landed.id, vec![path_commit.id], "already landed");
        let sibling = Tree::from_tree_items(vec![blob_item(
            "z.txt",
            "ffffffffffffffffffffffffffffffffffffffff",
        )])
        .unwrap();
        let sibling_commit = Commit::from_tree_id(sibling.id, vec![path_commit.id], "sibling");
        storage
            .mono_storage()
            .save_mega_trees(vec![landed, sibling], landed_commit.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![landed_commit.clone(), sibling_commit.clone()], None)
            .await
            .unwrap();

        let landed_id = landed_commit.id.to_string();
        let land_cmd = RefCommand::new(
            path_commit.id.to_string(),
            landed_id.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let land_repo = trunk_monorepo(
            &storage,
            &path,
            vec![land_cmd],
            id_set(&[&landed_id]),
            id_set(&[&landed_id]),
            Some("tester".into()),
        )
        .await;
        land_repo
            .finalize_receive_pack()
            .await
            .expect("land N=1 tip before NFF probe");

        let new_id = sibling_commit.id.to_string();
        let cmd = RefCommand::new(
            path_commit.id.to_string(),
            new_id.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            &path,
            vec![cmd],
            id_set(&[&new_id]),
            id_set(&[&new_id]),
            Some("tester".into()),
        )
        .await;
        let err = repo
            .finalize_receive_pack()
            .await
            .expect_err("stale old_id must NFF");
        let msg = err.to_string();
        assert!(msg.contains("non-fast-forward"), "{msg}");
        assert!(
            msg.contains("git fetch && git reset --hard origin/main"),
            "{msg}"
        );
    }

    #[tokio::test]
    async fn tp17_trunk_finalize_stale_nested_baseline_refuses() {
        let _lock = materialize::lock_materialize_tests().await;
        let (_temp, storage, _rt, _rc, child, path_commit, path) =
            trunk_path_fixture("p17st", "path tip").await;
        let nested = Tree::from_tree_items(vec![blob_item(
            "n.txt",
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        )])
        .unwrap();
        let nested_commit = Commit::from_tree_id(nested.id, vec![], "nested");
        storage
            .mono_storage()
            .save_mega_trees(vec![nested.clone()], nested_commit.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![nested_commit.clone()], None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_refs(
                mega_refs::Model::new(
                    format!("{path}/b"),
                    MEGA_BRANCH_NAME.to_owned(),
                    nested_commit.id.to_string(),
                    nested.id.to_string(),
                    false,
                ),
                None,
            )
            .await
            .unwrap();
        let mut pref = storage
            .mono_storage()
            .get_main_ref(&path)
            .await
            .unwrap()
            .unwrap();
        pref.ref_tree_hash = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee".into();
        storage.mono_storage().update_ref(pref, None).await.unwrap();

        let new_child = Tree::from_tree_items(vec![blob_item(
            "y.txt",
            "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        )])
        .unwrap();
        let new_commit = Commit::from_tree_id(new_child.id, vec![path_commit.id], "n1");
        storage
            .mono_storage()
            .save_mega_trees(vec![new_child], new_commit.id, None)
            .await
            .unwrap();
        storage
            .mono_storage()
            .save_mega_commits(vec![new_commit.clone()], None)
            .await
            .unwrap();
        let new_id = new_commit.id.to_string();
        let cmd = RefCommand::new(
            path_commit.id.to_string(),
            new_id.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = trunk_monorepo(
            &storage,
            &path,
            vec![cmd],
            id_set(&[&new_id]),
            id_set(&[&new_id]),
            Some("tester".into()),
        )
        .await;
        let err = repo
            .finalize_receive_pack()
            .await
            .expect_err("stale /a with nested /a/b must refuse");
        let msg = err.to_string();
        assert!(
            msg.contains("stale materialized") || msg.contains("advertise"),
            "{msg}"
        );
        let _ = child;
    }

    #[tokio::test]
    async fn tp17_twenty_concurrent_trunk_finalizes_serialize_root_chain() {
        let _lock = materialize::lock_materialize_tests().await;
        const N: usize = 20;
        let temp = TempDir::new().expect("temp");
        let storage = trunk_storage(temp.path()).await;
        let mono = storage.mono_storage();

        let mut child_trees = Vec::new();
        for i in 0..N {
            let tree =
                Tree::from_tree_items(vec![blob_item("base.txt", &format!("{:040x}", i + 1))])
                    .expect("child tree");
            child_trees.push(tree);
        }
        let root_items: Vec<TreeItem> = child_trees
            .iter()
            .enumerate()
            .map(|(i, t)| TreeItem::new(TreeItemMode::Tree, t.id, format!("p{i:02}")))
            .collect();
        let old_root = Tree::from_tree_items(root_items).expect("root");
        let old_commit = Commit::from_tree_id(old_root.id, vec![], "base");
        for t in &child_trees {
            mono.save_mega_trees(vec![t.clone()], old_commit.id, None)
                .await
                .unwrap();
        }
        mono.save_mega_trees(vec![old_root.clone()], old_commit.id, None)
            .await
            .unwrap();
        mono.save_mega_commits(vec![old_commit.clone()], None)
            .await
            .unwrap();
        mono.save_refs(
            mega_refs::Model::new(
                "/",
                MEGA_BRANCH_NAME.to_owned(),
                old_commit.id.to_string(),
                old_root.id.to_string(),
                false,
            ),
            None,
        )
        .await
        .unwrap();

        let mut repos = Vec::new();
        for (i, child) in child_trees.iter().enumerate() {
            let path = format!("/p{i:02}");
            let path_commit = Commit::from_tree_id(child.id, vec![], "path tip");
            let new_tree =
                Tree::from_tree_items(vec![blob_item("new.txt", &format!("{:040x}", 1000 + i))])
                    .expect("new tree");
            let new_commit = Commit::from_tree_id(new_tree.id, vec![path_commit.id], "n1");
            mono.save_mega_trees(vec![new_tree], new_commit.id, None)
                .await
                .unwrap();
            mono.save_mega_commits(vec![path_commit.clone(), new_commit.clone()], None)
                .await
                .unwrap();
            mono.save_refs(
                mega_refs::Model::new(
                    path.clone(),
                    MEGA_BRANCH_NAME.to_owned(),
                    path_commit.id.to_string(),
                    child.id.to_string(),
                    false,
                ),
                None,
            )
            .await
            .unwrap();
            let new_id = new_commit.id.to_string();
            let cmd = RefCommand::new(
                path_commit.id.to_string(),
                new_id.clone(),
                MEGA_BRANCH_NAME.to_string(),
            );
            repos.push(
                trunk_monorepo(
                    &storage,
                    &path,
                    vec![cmd],
                    id_set(&[&new_id]),
                    id_set(&[&new_id]),
                    Some("tester".into()),
                )
                .await,
            );
        }

        let mut joins = Vec::new();
        for repo in repos {
            joins.push(tokio::spawn(
                async move { repo.finalize_receive_pack().await },
            ));
        }
        for j in joins {
            j.await.expect("join").expect("concurrent trunk finalize");
        }

        for i in 0..N {
            let path = format!("/p{i:02}");
            let pref = mono.get_main_ref(&path).await.unwrap().unwrap();
            assert_ne!(
                pref.ref_commit_hash,
                old_commit.id.to_string(),
                "{path} must advance"
            );
        }
        let final_root = mono.get_main_ref("/").await.unwrap().unwrap();
        let final_tree = Tree::from_mega_model(
            mono.get_tree_by_hash(&final_root.ref_tree_hash)
                .await
                .unwrap()
                .unwrap(),
        );
        assert_eq!(final_tree.tree_items.len(), N, "root tree keeps every path");

        let qrows = push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(PushQueueKindEnum::Push))
            .filter(push_queue::Column::Status.eq(PushQueueStatusEnum::Done))
            .order_by_asc(push_queue::Column::Id)
            .all(storage.mono_storage().get_connection())
            .await
            .unwrap();
        assert_eq!(qrows.len(), N);

        // Root roll-up parent chain is one commit per serialized B3 round; the
        // changed child name of each roll-up matches push_queue.id order.
        let mut hash = final_root.ref_commit_hash.clone();
        let mut changed_paths = Vec::new();
        for _ in 0..N {
            let commit = mono.get_commit_by_hash(&hash).await.unwrap().unwrap();
            let parents: Vec<String> =
                serde_json::from_value(commit.parents_id).unwrap_or_default();
            let parent_hash = parents
                .into_iter()
                .next()
                .expect("root roll-up must have a parent");
            let this_tree =
                Tree::from_mega_model(mono.get_tree_by_hash(&commit.tree).await.unwrap().unwrap());
            let parent_commit = mono
                .get_commit_by_hash(&parent_hash)
                .await
                .unwrap()
                .unwrap();
            let parent_tree = Tree::from_mega_model(
                mono.get_tree_by_hash(&parent_commit.tree)
                    .await
                    .unwrap()
                    .unwrap(),
            );
            let parent_ids: HashMap<String, String> = parent_tree
                .tree_items
                .iter()
                .map(|i| (i.name.clone(), i.id.to_string()))
                .collect();
            let changed: Vec<String> = this_tree
                .tree_items
                .iter()
                .filter(|i| parent_ids.get(&i.name).map(String::as_str) != Some(&i.id.to_string()))
                .map(|i| format!("/{}", i.name))
                .collect();
            assert_eq!(changed.len(), 1, "each roll-up changes exactly one path");
            changed_paths.push(changed[0].clone());
            hash = parent_hash;
        }
        assert_eq!(hash, old_commit.id.to_string());
        changed_paths.reverse();
        let queue_paths: Vec<String> = qrows.iter().map(|r| r.path.clone()).collect();
        assert_eq!(
            changed_paths, queue_paths,
            "root roll-up parent chain must follow push_queue.id order"
        );
    }

    /// Regression (RCV-01 typed-failure half): a pack whose ref-delta base is
    /// outside the pack must fail `unpack_stream` with a typed error — never
    /// panic the worker. The `no-thin` advertisement stops compliant clients
    /// from producing such packs; this pins the fail-closed behaviour for
    /// malformed ones.
    #[tokio::test]
    async fn thin_pack_decode_failure_is_typed_not_panic() {
        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let repo =
            trunk_monorepo(&storage, "/", vec![], HashSet::new(), HashSet::new(), None).await;

        // Minimal thin pack: header (1 object) + one ref-delta entry whose
        // 20-byte base oid exists nowhere, carrying a valid empty git delta
        // (base_size=0, result_size=0, no instructions), zlib-wrapped with a
        // stored (uncompressed) block so no compression crate is needed.
        let delta: Vec<u8> = vec![0x00, 0x00];
        let mut entry: Vec<u8> = Vec::new();
        let size = delta.len();
        entry.push((7u8 << 4) | ((size & 0x0F) as u8));
        let mut rem = size >> 4;
        while rem > 0 {
            let mut b = (rem & 0x7F) as u8;
            rem >>= 7;
            if rem > 0 {
                b |= 0x80;
            }
            entry.push(b);
        }
        let base = ObjectHash::new(b"missing-base-object");
        entry.extend_from_slice(base.to_data().as_slice());
        let mut zlib: Vec<u8> = vec![0x78, 0x01];
        zlib.push(0x01); // BFINAL=1, BTYPE=00 (stored)
        zlib.extend_from_slice(&(delta.len() as u16).to_le_bytes());
        zlib.extend_from_slice(&(!(delta.len() as u16)).to_le_bytes());
        zlib.extend_from_slice(&delta);
        let (mut a, mut b) = (1u32, 0u32);
        for &byte in &delta {
            a = (a + byte as u32) % 65521;
            b = (b + a) % 65521;
        }
        zlib.extend_from_slice(((b << 16) | a).to_be_bytes().as_slice());
        entry.extend_from_slice(&zlib);

        let mut pack = b"PACK".to_vec();
        pack.extend_from_slice(&2u32.to_be_bytes());
        pack.extend_from_slice(&1u32.to_be_bytes());
        pack.extend_from_slice(&entry);
        let trailer = ObjectHash::new(&pack);
        pack.extend_from_slice(trailer.to_data().as_slice());

        let stream: std::pin::Pin<
            Box<dyn futures::Stream<Item = Result<Bytes, axum::Error>> + Send>,
        > = Box::pin(futures::stream::once(async move { Ok(Bytes::from(pack)) }));
        let pack_config = repo.storage.config().pack.clone();
        let result = RepoHandler::unpack_stream(&repo, &pack_config, stream).await;

        let err = result.expect_err("thin pack must fail with a typed error, not panic");
        assert!(
            err.to_string().contains("pack decode failed"),
            "unpack_stream must convert the decoder failure into a typed error: {err}"
        );
    }

    #[tokio::test]
    async fn shallow_pack_respects_depth_and_excludes_parent_only_objects() {
        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let mono_storage = storage.mono_storage();
        let conn = mono_storage.get_connection();
        let sig = Signature::new(
            SignatureType::Author,
            "Shallow Test".into(),
            "shallow@example.invalid".into(),
        );
        let mut commits: Vec<Commit> = Vec::new();
        let mut objects = Vec::new();
        for index in 0..3 {
            let blob = Blob::from_content_bytes(format!("unique depth {index}").into_bytes());
            storage
                .git_service
                .put_objects(vec![blob.clone()])
                .await
                .unwrap();
            let tree = Tree::from_tree_items(vec![TreeItem::new(
                TreeItemMode::Blob,
                blob.id,
                format!("file-{index}.txt"),
            )])
            .unwrap();
            mega_tree::Entity::insert(
                tree.clone()
                    .into_mega_model(EntryMeta::default())
                    .into_active_model(),
            )
            .exec(conn)
            .await
            .unwrap();
            let parents = commits.last().map(|c| vec![c.id]).unwrap_or_default();
            let commit = Commit::new(sig.clone(), sig.clone(), tree.id, parents, "depth fixture");
            let model: mega_commit::Model = commit.clone().into_mega_model(EntryMeta::default());
            mega_commit::Entity::insert(model.into_active_model())
                .exec(conn)
                .await
                .unwrap();
            objects.push([
                blob.id.to_string(),
                tree.id.to_string(),
                commit.id.to_string(),
            ]);
            commits.push(commit);
        }
        let repo =
            trunk_monorepo(&storage, "/", vec![], HashSet::new(), HashSet::new(), None).await;
        for depth in [1, 2, 3, 5] {
            let (stream, boundaries) = repo
                .shallow_pack(vec![commits[2].id.to_string()], depth, false)
                .await
                .unwrap();
            let included = (depth as usize).min(commits.len());
            let expected_boundaries = if included < commits.len() {
                vec![commits[commits.len() - included].id.to_string()]
            } else {
                vec![]
            };
            assert_eq!(
                boundaries, expected_boundaries,
                "depth {depth}: cut at the included boundary commit"
            );
            let pack: Vec<u8> = stream.concat().await;
            let declared = u32::from_be_bytes(pack[8..12].try_into().unwrap()) as usize;
            let mut decoder = Pack::new_with_hash_kind(
                repo.object_hash_kind().unwrap(),
                Some(1),
                Some(64 * 1024 * 1024),
                Some(temp.path().to_path_buf()),
                true,
            );
            let ids = Arc::new(Mutex::new(Vec::new()));
            let sink = ids.clone();
            decoder
                .decode(
                    &mut std::io::Cursor::new(pack),
                    move |entry| sink.lock().unwrap().push(entry.inner.hash.to_string()),
                    None::<fn(ObjectHash)>,
                )
                .unwrap();
            let expected: HashSet<_> = objects[objects.len() - included..]
                .iter()
                .flatten()
                .cloned()
                .collect();
            let ids = ids.lock().unwrap();
            assert_eq!(
                declared,
                expected.len(),
                "depth {depth}: exact pack header count"
            );
            assert_eq!(ids.len(), expected.len(), "depth {depth}: no duplicates");
            assert_eq!(
                ids.iter().cloned().collect::<HashSet<_>>(),
                expected,
                "depth {depth}: no parent-only objects"
            );
        }

        let state = crate::ceres::api_service::state::ProtocolApiState {
            storage: storage.clone(),
            git_object_cache: repo.git_object_cache.clone(),
            entity_store: storage.entity_store(),
        };
        for depth in [1, 3] {
            for done in [false, true] {
                use crate::ceres::protocol::{ServiceType, SmartSession, TransportProtocol, smart};
                let mut session = SmartSession::from_state(
                    PathBuf::from("/"),
                    ServiceType::UploadPack,
                    TransportProtocol::Http,
                    &state,
                )
                .unwrap();
                let mut request = bytes::BytesMut::new();
                smart::add_pkt_line_string(&mut request, format!("want {}\n", commits[2].id));
                smart::add_pkt_line_string(&mut request, format!("deepen {depth}\n"));
                request.extend_from_slice(smart::PKT_LINE_END_MARKER);
                if done {
                    smart::add_pkt_line_string(&mut request, "done\n".to_string());
                }
                let (stream, response) = session
                    .git_upload_pack(&state, &mut request.freeze())
                    .await
                    .unwrap();
                let mut expected = bytes::BytesMut::new();
                if depth == 1 {
                    smart::add_pkt_line_string(
                        &mut expected,
                        format!("shallow {}\n", commits[2].id),
                    );
                }
                expected.extend_from_slice(smart::PKT_LINE_END_MARKER);
                if done {
                    smart::add_pkt_line_string(&mut expected, "NAK\n".to_string());
                }
                assert_eq!(
                    response, expected,
                    "depth {depth}, done {done}: v0 negotiation"
                );
                let pack: Vec<u8> = stream.concat().await;
                assert_eq!(pack.starts_with(b"PACK"), done);
                assert_eq!(pack.is_empty(), !done);
            }
        }
    }

    /// Regression (fetch duplicate/count defect): two want commits sharing
    /// one root tree (net-zero roll-ups) must produce a pack where every
    /// object appears exactly once and the entry count matches the header.
    #[tokio::test]
    async fn shared_commit_tree_pack_has_no_duplicates() {
        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let mono_storage = storage.mono_storage();
        let conn = mono_storage.get_connection();

        let blob = Blob::from_content_bytes(b"shared-content".to_vec());
        storage
            .git_service
            .put_objects(vec![blob.clone()])
            .await
            .expect("store blob content");
        let tree = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            blob.id,
            "x.txt".to_string(),
        )])
        .expect("tree");
        mega_tree::Entity::insert(
            tree.clone()
                .into_mega_model(EntryMeta::default())
                .into_active_model(),
        )
        .exec(conn)
        .await
        .expect("insert tree row");

        let sig = Signature::new(
            SignatureType::Author,
            "Mega2 Test".to_string(),
            "mega2-test@example.invalid".to_string(),
        );
        let c1 = Commit::new(sig.clone(), sig.clone(), tree.id, vec![], "first commit");
        let c2 = Commit::new(
            sig.clone(),
            sig,
            tree.id,
            vec![c1.id],
            "second commit, same tree",
        );
        for c in [&c1, &c2] {
            let model: mega_commit::Model = c.clone().into_mega_model(EntryMeta::default());
            mega_commit::Entity::insert(model.into_active_model())
                .exec(conn)
                .await
                .expect("insert commit row");
        }

        let repo =
            trunk_monorepo(&storage, "/", vec![], HashSet::new(), HashSet::new(), None).await;
        let stream = repo
            .incremental_pack(vec![c2.id.to_string()], vec![])
            .await
            .expect("pack generation");
        let pack: Vec<u8> = stream.concat().await;

        let declared = u32::from_be_bytes(pack[8..12].try_into().unwrap()) as usize;
        let kind = repo.object_hash_kind().expect("hash kind");
        let tmp = tempfile::tempdir().expect("temp");
        let mut decoder = Pack::new_with_hash_kind(
            kind,
            Some(1),
            Some(64 * 1024 * 1024),
            Some(tmp.path().to_path_buf()),
            true,
        );
        let ids = Arc::new(Mutex::new(Vec::new()));
        let sink = ids.clone();
        decoder
            .decode(
                &mut std::io::Cursor::new(&pack),
                move |entry| sink.lock().unwrap().push(entry.inner.hash.to_string()),
                None::<fn(ObjectHash)>,
            )
            .expect("pack must decode cleanly");

        let ids = ids.lock().unwrap();
        assert_eq!(ids.len(), declared, "entry count must match the header");
        let mut unique = ids.clone();
        unique.sort();
        unique.dedup();
        assert_eq!(
            unique.len(),
            ids.len(),
            "every object must appear exactly once (shared commit trees)"
        );
        assert!(ids.contains(&tree.id.to_string()));
    }

    /// Issue #109: a commit root tree that is also another commit's subtree,
    /// plus `have` roots/subtrees, must be counted and emitted once in every
    /// Monorepo pack mode.
    #[tokio::test]
    async fn shared_root_subtree_and_have_trees_pack_without_duplicates() {
        use git_internal::{
            hash::HashKind,
            internal::object::{ObjectTrait, types::ObjectType},
        };

        let temp = TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let mono = storage.mono_storage();
        let conn = mono.get_connection();
        let kind = HashKind::Sha1;
        assert_eq!(kind.size(), 20);

        let blob_p =
            Blob::from_content_bytes_with_kind(kind, b"issue-109 p\n".to_vec()).expect("blob p");
        let blob_a =
            Blob::from_content_bytes_with_kind(kind, b"issue-109 a\n".to_vec()).expect("blob a");
        let blob_b =
            Blob::from_content_bytes_with_kind(kind, b"issue-109 b\n".to_vec()).expect("blob b");
        let blob_c =
            Blob::from_content_bytes_with_kind(kind, b"issue-109 c\n".to_vec()).expect("blob c");
        let blob_dup = Blob::from_content_bytes_with_kind(kind, b"issue-109 dup\n".to_vec())
            .expect("blob dup");
        let gitlink =
            ObjectHash::from_type_and_data_for_kind(kind, ObjectType::Commit, b"issue-109 gitlink")
                .expect("gitlink");

        let tree_p = Tree::from_tree_items_with_kind(
            kind,
            vec![TreeItem::new(
                TreeItemMode::Blob,
                blob_p.id,
                "p.txt".to_owned(),
            )],
        )
        .expect("tree p");
        let tree_t = Tree::from_tree_items_with_kind(
            kind,
            vec![
                TreeItem::new(TreeItemMode::Blob, blob_a.id, "a.txt".to_owned()),
                TreeItem::new(TreeItemMode::Blob, blob_dup.id, "dup1.txt".to_owned()),
                TreeItem::new(TreeItemMode::Blob, blob_dup.id, "dup2.txt".to_owned()),
            ],
        )
        .expect("tree t");
        let tree_t_b = Tree::from_tree_items_with_kind(
            kind,
            vec![
                TreeItem::new(TreeItemMode::Tree, tree_t.id, "snapshot".to_owned()),
                TreeItem::new(TreeItemMode::Blob, blob_b.id, "b.txt".to_owned()),
                TreeItem::new(TreeItemMode::Commit, gitlink, "sub".to_owned()),
            ],
        )
        .expect("tree t_b");
        let tree_t_c = Tree::from_tree_items_with_kind(
            kind,
            vec![TreeItem::new(
                TreeItemMode::Blob,
                blob_c.id,
                "c.txt".to_owned(),
            )],
        )
        .expect("tree t_c");

        let author = Signature::from_data(
            b"author Mega2 Test <mega2-test@example.invalid> 1700000000 +0000".to_vec(),
        )
        .expect("author");
        let committer = Signature::from_data(
            b"committer Mega2 Test <mega2-test@example.invalid> 1700000000 +0000".to_vec(),
        )
        .expect("committer");
        let commit = |tree: &Tree, parents: Vec<ObjectHash>, message: &str| {
            Commit::new_with_kind(
                kind,
                author.clone(),
                committer.clone(),
                tree.id,
                parents,
                message,
            )
            .expect("commit")
        };
        let p = commit(&tree_p, vec![], "P");
        let a = commit(&tree_t, vec![p.id], "A: root tree T");
        let b = commit(&tree_t_b, vec![a.id], "B: snapshot subtree is T");
        let c = commit(&tree_t_c, vec![b.id], "C: deletes snapshot");
        let d = commit(&tree_t, vec![c.id], "D: restores root tree T");
        let e = commit(&tree_t, vec![a.id], "E: shares A root tree T");

        for blob in [&blob_p, &blob_a, &blob_b, &blob_c, &blob_dup] {
            crate::callisto::mega_blob::Entity::insert(
                blob.clone()
                    .into_mega_model(EntryMeta::default())
                    .into_active_model(),
            )
            .exec(conn)
            .await
            .expect("store blob metadata");
        }
        storage
            .git_service
            .put_objects(vec![
                blob_p.clone(),
                blob_a.clone(),
                blob_b.clone(),
                blob_c.clone(),
                blob_dup.clone(),
            ])
            .await
            .expect("store blobs");
        mono.save_mega_trees(
            vec![
                tree_p.clone(),
                tree_t.clone(),
                tree_t_b.clone(),
                tree_t_c.clone(),
            ],
            a.id,
            None,
        )
        .await
        .expect("store trees");
        mono.save_mega_commits(
            vec![
                p.clone(),
                a.clone(),
                b.clone(),
                c.clone(),
                d.clone(),
                e.clone(),
            ],
            None,
        )
        .await
        .expect("store commits");

        let objects: NativeHashObjects = [
            (p.id, (ObjectType::Commit, p.to_data().expect("p bytes"))),
            (a.id, (ObjectType::Commit, a.to_data().expect("a bytes"))),
            (b.id, (ObjectType::Commit, b.to_data().expect("b bytes"))),
            (c.id, (ObjectType::Commit, c.to_data().expect("c bytes"))),
            (d.id, (ObjectType::Commit, d.to_data().expect("d bytes"))),
            (e.id, (ObjectType::Commit, e.to_data().expect("e bytes"))),
            (
                tree_p.id,
                (ObjectType::Tree, tree_p.to_data().expect("tree p bytes")),
            ),
            (
                tree_t.id,
                (ObjectType::Tree, tree_t.to_data().expect("tree t bytes")),
            ),
            (
                tree_t_b.id,
                (
                    ObjectType::Tree,
                    tree_t_b.to_data().expect("tree t_b bytes"),
                ),
            ),
            (
                tree_t_c.id,
                (
                    ObjectType::Tree,
                    tree_t_c.to_data().expect("tree t_c bytes"),
                ),
            ),
            (
                blob_p.id,
                (ObjectType::Blob, blob_p.to_data().expect("blob p bytes")),
            ),
            (
                blob_a.id,
                (ObjectType::Blob, blob_a.to_data().expect("blob a bytes")),
            ),
            (
                blob_b.id,
                (ObjectType::Blob, blob_b.to_data().expect("blob b bytes")),
            ),
            (
                blob_c.id,
                (ObjectType::Blob, blob_c.to_data().expect("blob c bytes")),
            ),
            (
                blob_dup.id,
                (
                    ObjectType::Blob,
                    blob_dup.to_data().expect("blob dup bytes"),
                ),
            ),
        ]
        .into_iter()
        .collect();
        let expected = |ids: &[ObjectHash]| -> NativeHashObjects {
            ids.iter().map(|id| (*id, objects[id].clone())).collect()
        };

        let repo = test_monorepo(&storage, vec![], HashSet::new(), HashSet::new());
        let full = repo
            .full_pack(vec![c.id.to_string()])
            .await
            .expect("full pack")
            .concat()
            .await;
        native_hash_assert_pack(
            kind,
            full,
            &expected(&[
                p.id,
                a.id,
                b.id,
                c.id,
                tree_p.id,
                tree_t.id,
                tree_t_b.id,
                tree_t_c.id,
                blob_p.id,
                blob_a.id,
                blob_b.id,
                blob_c.id,
                blob_dup.id,
            ]),
            temp.path(),
        );

        let incremental = repo
            .incremental_pack(vec![c.id.to_string()], vec![p.id.to_string()])
            .await
            .expect("incremental A..C pack")
            .concat()
            .await;
        native_hash_assert_pack(
            kind,
            incremental,
            &expected(&[
                a.id,
                b.id,
                c.id,
                tree_t.id,
                tree_t_b.id,
                tree_t_c.id,
                blob_a.id,
                blob_b.id,
                blob_c.id,
                blob_dup.id,
            ]),
            temp.path(),
        );

        let have_subtree = repo
            .incremental_pack(vec![d.id.to_string()], vec![b.id.to_string()])
            .await
            .expect("incremental have-subtree pack")
            .concat()
            .await;
        native_hash_assert_pack(
            kind,
            have_subtree,
            &expected(&[c.id, d.id, tree_t_c.id, blob_c.id]),
            temp.path(),
        );

        let have_root = repo
            .incremental_pack(vec![e.id.to_string()], vec![a.id.to_string()])
            .await
            .expect("incremental have-root pack")
            .concat()
            .await;
        native_hash_assert_pack(kind, have_root, &expected(&[e.id]), temp.path());

        let (stream, boundaries) = repo
            .shallow_pack(vec![c.id.to_string()], 2, false)
            .await
            .expect("shallow depth 2");
        assert_eq!(boundaries, vec![b.id.to_string()]);
        let shallow = stream.concat().await;
        native_hash_assert_pack(
            kind,
            shallow,
            &expected(&[
                b.id,
                c.id,
                tree_t.id,
                tree_t_b.id,
                tree_t_c.id,
                blob_a.id,
                blob_b.id,
                blob_c.id,
                blob_dup.id,
            ]),
            temp.path(),
        );

        let (stream, boundaries) = repo
            .shallow_pack(vec![c.id.to_string()], 3, false)
            .await
            .expect("shallow depth 3");
        assert_eq!(boundaries, vec![a.id.to_string()]);
        let shallow = stream.concat().await;
        native_hash_assert_pack(
            kind,
            shallow,
            &expected(&[
                a.id,
                b.id,
                c.id,
                tree_t.id,
                tree_t_b.id,
                tree_t_c.id,
                blob_a.id,
                blob_b.id,
                blob_c.id,
                blob_dup.id,
            ]),
            temp.path(),
        );

        let filtered = repo
            .filtered_pack(vec![c.id.to_string()], Vec::new(), "blob:none")
            .await
            .expect("filtered pack")
            .concat()
            .await;
        native_hash_assert_pack(
            kind,
            filtered,
            &expected(&[
                p.id,
                a.id,
                b.id,
                c.id,
                tree_p.id,
                tree_t.id,
                tree_t_b.id,
                tree_t_c.id,
            ]),
            temp.path(),
        );

        let filtered_have_subtree = repo
            .filtered_pack(vec![d.id.to_string()], vec![b.id.to_string()], "blob:none")
            .await
            .expect("filtered have-subtree pack")
            .concat()
            .await;
        native_hash_assert_pack(
            kind,
            filtered_have_subtree,
            &expected(&[c.id, d.id, tree_t_c.id]),
            temp.path(),
        );

        let filtered_shared_root = repo
            .filtered_pack(
                vec![a.id.to_string(), e.id.to_string()],
                Vec::new(),
                "blob:none",
            )
            .await
            .expect("filtered shared-root pack")
            .concat()
            .await;
        native_hash_assert_pack(
            kind,
            filtered_shared_root,
            &expected(&[p.id, a.id, e.id, tree_p.id, tree_t.id]),
            temp.path(),
        );
    }
    type NativeHashObjects =
        HashMap<ObjectHash, (git_internal::internal::object::types::ObjectType, Vec<u8>)>;

    fn native_hash_assert_pack(
        kind: git_internal::hash::HashKind,
        pack: Vec<u8>,
        expected: &NativeHashObjects,
        cache: &std::path::Path,
    ) {
        assert_eq!(&pack[..8], b"PACK\0\0\0\x02");
        assert_eq!(
            u32::from_be_bytes(pack[8..12].try_into().expect("count")) as usize,
            expected.len()
        );
        let content_end = pack.len() - kind.size();
        assert_eq!(
            &pack[content_end..],
            ObjectHash::new_for_kind(kind, &pack[..content_end]).as_ref(),
            "exact PACK trailer"
        );
        let mut decoder = Pack::new_with_hash_kind(
            kind,
            Some(1),
            Some(64 * 1024 * 1024),
            Some(cache.to_path_buf()),
            true,
        );
        let observed = Arc::new(Mutex::new(Vec::new()));
        let sink = observed.clone();
        decoder
            .decode(
                &mut std::io::Cursor::new(pack),
                move |entry| sink.lock().expect("sink").push(entry.inner),
                None::<fn(ObjectHash)>,
            )
            .expect("strict PACK decode");
        let entries = observed.lock().expect("entries");
        assert_eq!(
            entries.len(),
            expected.len(),
            "no duplicate or missing objects"
        );
        let mut actual = HashMap::new();
        for entry in entries.iter() {
            assert_eq!(entry.hash.kind(), kind);
            assert_eq!(
                entry.hash,
                ObjectHash::from_type_and_data_for_kind(kind, entry.obj_type, &entry.data)
                    .expect("canonical object hash")
            );
            assert!(
                actual
                    .insert(entry.hash, (entry.obj_type, entry.data.clone()))
                    .is_none()
            );
        }
        assert_eq!(
            &actual, expected,
            "exact object identities, types and bytes"
        );
    }

    async fn native_hash_pack_modes(
        kind: git_internal::hash::HashKind,
        format: crate::config::MonoObjectFormat,
    ) {
        use git_internal::{
            hash::{HashKind, get_hash_kind, set_hash_kind_for_test},
            internal::object::{ObjectTrait, types::ObjectType},
        };
        let other = if kind == HashKind::Sha1 {
            HashKind::Sha256
        } else {
            HashKind::Sha1
        };
        let _guard = set_hash_kind_for_test(other);
        let temp = TempDir::new().expect("private fixture");
        let mut config = isolated_config(temp.path().join("config"));
        config.monorepo.object_format = format;
        let storage = test_storage_with_config(temp.path(), config).await;
        let mono = storage.mono_storage();
        let mut commits = Vec::new();
        let mut generations = Vec::new();
        for n in 0..2 {
            let blob = Blob::from_content_bytes_with_kind(
                kind,
                format!("native generation {n}\n").into_bytes(),
            )
            .expect("explicit blob");
            let child = Tree::from_tree_items_with_kind(
                kind,
                vec![TreeItem::new(
                    TreeItemMode::Blob,
                    blob.id,
                    "data.txt".to_owned(),
                )],
            )
            .expect("explicit subtree");
            let tree = Tree::from_tree_items_with_kind(
                kind,
                vec![TreeItem::new(
                    TreeItemMode::Tree,
                    child.id,
                    "project".to_owned(),
                )],
            )
            .expect("explicit root tree");
            let author =
                Signature::from_data(b"author Fixture <native@example.invalid> 1 +0000".to_vec())
                    .expect("author");
            let committer = Signature::from_data(
                b"committer Fixture <native@example.invalid> 1 +0000".to_vec(),
            )
            .expect("committer");
            let commit = Commit::new_with_kind(
                kind,
                author,
                committer,
                tree.id,
                commits
                    .last()
                    .map(|c: &Commit| vec![c.id])
                    .unwrap_or_default(),
                &format!("\ngeneration {n}\n"),
            )
            .expect("explicit commit");
            let expected = HashMap::from([
                (
                    blob.id,
                    (ObjectType::Blob, blob.to_data().expect("blob bytes")),
                ),
                (
                    child.id,
                    (ObjectType::Tree, child.to_data().expect("subtree bytes")),
                ),
                (
                    tree.id,
                    (ObjectType::Tree, tree.to_data().expect("tree bytes")),
                ),
                (
                    commit.id,
                    (ObjectType::Commit, commit.to_data().expect("commit bytes")),
                ),
            ]);
            crate::callisto::mega_blob::Entity::insert(
                blob.clone()
                    .into_mega_model(EntryMeta::default())
                    .into_active_model(),
            )
            .exec(mono.get_connection())
            .await
            .expect("store blob metadata");
            storage
                .git_service
                .put_objects(vec![blob])
                .await
                .expect("store blob");
            mono.save_mega_trees(vec![child, tree], commit.id, None)
                .await
                .expect("store trees");
            mono.save_mega_commits(vec![commit.clone()], None)
                .await
                .expect("store commit");
            commits.push(commit);
            generations.push(expected);
        }
        let repo = test_monorepo(&storage, vec![], HashSet::new(), HashSet::new());
        let want = vec![commits[1].id.to_string()];
        let all: NativeHashObjects = generations
            .iter()
            .flat_map(|objects| objects.iter().map(|(id, value)| (*id, value.clone())))
            .collect();
        let full = repo
            .full_pack(want.clone())
            .await
            .expect("full pack")
            .concat()
            .await;
        native_hash_assert_pack(kind, full, &all, temp.path());
        let incremental = repo
            .incremental_pack(want.clone(), vec![commits[0].id.to_string()])
            .await
            .expect("incremental pack")
            .concat()
            .await;
        native_hash_assert_pack(kind, incremental, &generations[1], temp.path());
        let (shallow, boundaries) = repo
            .shallow_pack(want.clone(), 1, false)
            .await
            .expect("shallow pack");
        assert_eq!(boundaries, want);
        native_hash_assert_pack(kind, shallow.concat().await, &generations[1], temp.path());
        let filtered = repo
            .filtered_pack(want, vec![], "blob:none")
            .await
            .expect("filtered pack")
            .concat()
            .await;
        let no_blobs: NativeHashObjects = all
            .iter()
            .filter(|(_, (kind, _))| *kind != ObjectType::Blob)
            .map(|(id, object)| (*id, object.clone()))
            .collect();
        native_hash_assert_pack(kind, filtered, &no_blobs, temp.path());
        let direct: NativeHashObjects = generations[1]
            .iter()
            .filter(|(_, (kind, _))| matches!(kind, ObjectType::Tree | ObjectType::Blob))
            .map(|(id, object)| (*id, object.clone()))
            .collect();
        let direct_pack = repo
            .incremental_pack(direct.keys().map(ToString::to_string).collect(), vec![])
            .await
            .expect("direct object pack")
            .concat()
            .await;
        native_hash_assert_pack(kind, direct_pack, &direct, temp.path());
        assert_eq!(get_hash_kind(), other, "read chain preserves caller TLS");
    }

    #[tokio::test]
    async fn native_hash_sha1_pack_modes() {
        native_hash_pack_modes(
            git_internal::hash::HashKind::Sha1,
            crate::config::MonoObjectFormat::Sha1,
        )
        .await;
    }

    #[tokio::test]
    async fn native_hash_sha256_pack_modes() {
        native_hash_pack_modes(
            git_internal::hash::HashKind::Sha256,
            crate::config::MonoObjectFormat::Sha256,
        )
        .await;
    }

    #[tokio::test]
    async fn native_hash_blake3_pack_modes() {
        native_hash_pack_modes(
            git_internal::hash::HashKind::Blake3,
            crate::config::MonoObjectFormat::Blake3,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_red_sha256_tip_with_sha1_tls() {
        use git_internal::hash::{HashKind, get_hash_kind, set_hash_kind_for_test};

        let _guard = set_hash_kind_for_test(HashKind::Sha1);
        let temp = TempDir::new().expect("private fixture");
        let mut config = isolated_config(temp.path().join("config"));
        config.monorepo.object_format = crate::config::MonoObjectFormat::Sha256;
        let storage = test_storage_with_config(temp.path(), config).await;
        let parent = ObjectHash::new_for_kind(HashKind::Sha256, b"known parent");
        let tree = Tree::from_tree_items_with_kind(
            HashKind::Sha256,
            vec![TreeItem::new(
                TreeItemMode::Blob,
                ObjectHash::new_for_kind(HashKind::Sha256, b"tip blob"),
                "red.txt".to_owned(),
            )],
        )
        .expect("explicit tree");
        let author =
            Signature::from_data(b"author Fixture <native@example.invalid> 1 +0000".to_vec())
                .expect("author");
        let committer =
            Signature::from_data(b"committer Fixture <native@example.invalid> 1 +0000".to_vec())
                .expect("committer");
        let tip = Commit::new_with_kind(
            HashKind::Sha256,
            author,
            committer,
            tree.id,
            vec![parent],
            "\nnative tip\n",
        )
        .expect("explicit commit");
        storage
            .mono_storage()
            .save_mega_commits(vec![tip.clone()], None)
            .await
            .expect("store tip");
        let tip_id = tip.id.to_string();
        let cmd = RefCommand::new(
            parent.to_string(),
            tip_id.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let repo = test_monorepo(
            &storage,
            vec![cmd.clone()],
            id_set(&[&tip_id]),
            id_set(&[&tip_id]),
        );
        let chain = repo
            .build_push_chain(&cmd)
            .await
            .expect("explicit SHA-256 tip decode")
            .expect("new tip makes a chain");
        assert_eq!(chain.tip.id, tip.id);
        assert_eq!(chain.base, parent.to_string());
        assert_eq!(chain.ordered_commits.len(), 1);
        assert_eq!(chain.ordered_commits[0].id, tip.id);
        assert_eq!(get_hash_kind(), HashKind::Sha1, "caller TLS is unchanged");
    }

    #[tokio::test]
    async fn native_push_chain_red_sha256_creation_path_with_sha1_tls() {
        use git_internal::hash::{HashKind, get_hash_kind, set_hash_kind_for_test};

        let _guard = set_hash_kind_for_test(HashKind::Sha1);
        let temp = TempDir::new().expect("private fixture");
        let mut config = isolated_config(temp.path().join("config"));
        config.monorepo.push_policy = PushPolicy::Trunk;
        config.monorepo.object_format = crate::config::MonoObjectFormat::Sha256;
        let storage = test_storage_with_config(temp.path(), config).await;
        let child = Tree::from_tree_items_with_kind(
            HashKind::Sha256,
            vec![TreeItem::new(
                TreeItemMode::Blob,
                ObjectHash::new_for_kind(HashKind::Sha256, b"path blob"),
                "leaf.txt".to_owned(),
            )],
        )
        .expect("explicit child");
        let root = Tree::from_tree_items_with_kind(
            HashKind::Sha256,
            vec![TreeItem::new(
                TreeItemMode::Tree,
                child.id,
                "project".to_owned(),
            )],
        )
        .expect("explicit root");
        let root_commit_id = ObjectHash::new_for_kind(HashKind::Sha256, b"root commit");
        let mono = storage.mono_storage();
        mono.save_mega_trees(vec![child, root.clone()], root_commit_id, None)
            .await
            .expect("store trees");
        mono.save_refs(
            mega_refs::Model::new(
                "/",
                MEGA_BRANCH_NAME.to_owned(),
                root_commit_id.to_string(),
                root.id.to_string(),
                false,
            ),
            None,
        )
        .await
        .expect("store root ref");
        let cmd = RefCommand::new(
            ZERO_ID.to_string(),
            root_commit_id.to_string(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let mut repo = test_monorepo(&storage, vec![cmd.clone()], HashSet::new(), HashSet::new());
        repo.path = PathBuf::from("/project");
        assert_eq!(
            repo.trunk_creation_path(&cmd)
                .await
                .expect("explicit SHA-256 path decode"),
            None,
            "an existing tree is not a new repository path"
        );
        assert_eq!(get_hash_kind(), HashKind::Sha1, "caller TLS is unchanged");
    }

    fn native_push_chain_commit(
        kind: git_internal::hash::HashKind,
        parents: Vec<ObjectHash>,
        message: &str,
    ) -> Commit {
        Commit::new_with_kind(
            kind,
            Signature::from_data(b"author Fixture <native@example.invalid> 1 +0000".to_vec())
                .unwrap(),
            Signature::from_data(b"committer Fixture <native@example.invalid> 1 +0000".to_vec())
                .unwrap(),
            ObjectHash::new_for_kind(kind, b"fixture tree"),
            parents,
            message,
        )
        .unwrap()
    }

    async fn native_push_chain_storage(
        format: crate::config::MonoObjectFormat,
        policy: PushPolicy,
    ) -> (TempDir, Storage) {
        let temp = TempDir::new().unwrap();
        let mut config = isolated_config(temp.path().join("config"));
        config.monorepo.object_format = format;
        config.monorepo.push_policy = policy;
        let storage = test_storage_with_config(temp.path(), config).await;
        (temp, storage)
    }

    async fn native_push_chain_matrix(
        kind: git_internal::hash::HashKind,
        format: crate::config::MonoObjectFormat,
    ) {
        use git_internal::hash::{HashKind, get_hash_kind, set_hash_kind_for_test};
        use sea_orm::ActiveModelTrait;

        let other = if kind == HashKind::Sha1 {
            HashKind::Sha256
        } else {
            HashKind::Sha1
        };
        let _guard = set_hash_kind_for_test(other);
        let (_temp, storage) = native_push_chain_storage(format, PushPolicy::Trunk).await;
        let mono = storage.mono_storage();
        let ancestor = native_push_chain_commit(kind, vec![], "ancestor");
        let base = native_push_chain_commit(kind, vec![ancestor.id], "base");
        let middle = native_push_chain_commit(kind, vec![base.id], "middle");
        let tip = native_push_chain_commit(kind, vec![middle.id], "tip");
        mono.save_mega_commits(
            vec![ancestor.clone(), base.clone(), middle.clone(), tip.clone()],
            None,
        )
        .await
        .unwrap();
        let cmd = RefCommand::new(
            base.id.to_string(),
            tip.id.to_string(),
            MEGA_BRANCH_NAME.to_owned(),
        );
        let pack = id_set(&[&middle.id.to_string(), &tip.id.to_string()]);
        for new_ids in [pack.clone(), HashSet::new()] {
            let repo = test_monorepo(&storage, vec![cmd.clone()], pack.clone(), new_ids.clone());
            let chain = repo.build_push_chain(&cmd).await.unwrap().unwrap();
            assert_eq!(chain.base, base.id.to_string());
            assert_eq!(
                chain
                    .ordered_commits
                    .iter()
                    .map(|c| c.id)
                    .collect::<Vec<_>>(),
                vec![tip.id, middle.id]
            );
            assert!(
                chain
                    .ordered_commits
                    .iter()
                    .all(|c| c.id.kind() == kind && c.tree_id.kind() == kind)
            );
            chain.validate(&cmd, &mono, None, 2).await.unwrap();
            assert!(
                chain
                    .validate(&cmd, &mono, None, 1)
                    .await
                    .unwrap_err()
                    .to_string()
                    .contains("more than 1")
            );
            let limited =
                super::PushChain::resolve(&cmd, &pack, &new_ids, Some(tip.clone()), &mono, 1).await;
            assert!(limited.unwrap_err().to_string().contains("more than 1"));
            assert_eq!(
                repo.build_push_chain(&cmd).await.unwrap().unwrap().tip.id,
                tip.id
            );
        }
        let new_branch = RefCommand::new(
            "0".repeat(tip.id.to_string().len()),
            tip.id.to_string(),
            MEGA_BRANCH_NAME.to_owned(),
        );
        let mixed = test_monorepo(
            &storage,
            vec![new_branch.clone()],
            pack.clone(),
            id_set(&[&tip.id.to_string()]),
        );
        let chain = mixed.build_push_chain(&new_branch).await.unwrap().unwrap();
        assert_eq!(chain.base, middle.id.to_string());
        assert_eq!(
            chain
                .ordered_commits
                .iter()
                .map(|c| c.id)
                .collect::<Vec<_>>(),
            vec![tip.id]
        );
        chain.validate(&new_branch, &mono, None, 2).await.unwrap();
        let known = test_monorepo(&storage, vec![cmd.clone()], HashSet::new(), HashSet::new());
        let bridge = known.build_push_chain(&cmd).await.unwrap().unwrap();
        assert_eq!(
            bridge
                .ordered_commits
                .iter()
                .map(|c| c.id)
                .collect::<Vec<_>>(),
            vec![tip.id, middle.id]
        );
        bridge.validate(&cmd, &mono, None, 2).await.unwrap();
        let cl = mega_cl::Model {
            id: 1,
            link: "native-chain".to_owned(),
            title: "native chain".to_owned(),
            merge_date: None,
            status: crate::callisto::sea_orm_active_enums::MergeStatusEnum::Open,
            path: "/".to_owned(),
            from_hash: ancestor.id.to_string(),
            to_hash: base.id.to_string(),
            created_at: chrono::Utc::now().naive_utc(),
            updated_at: chrono::Utc::now().naive_utc(),
            username: "fixture".to_owned(),
            base_branch: "main".to_owned(),
            revision: 0,
            head_revision: 1,
        };
        bridge.validate(&cmd, &mono, Some(&cl), 3).await.unwrap();
        assert!(
            bridge
                .validate(&cmd, &mono, Some(&cl), 2)
                .await
                .unwrap_err()
                .to_string()
                .contains("cumulative")
        );
        let same = RefCommand::new(
            tip.id.to_string(),
            tip.id.to_string(),
            MEGA_BRANCH_NAME.to_owned(),
        );
        let noop = test_monorepo(&storage, vec![same.clone()], HashSet::new(), HashSet::new());
        assert_eq!(
            noop.build_push_chain(&same)
                .await
                .unwrap()
                .unwrap()
                .ordered_commits
                .len(),
            1
        );

        let mut model = mono
            .get_commit_by_hash(&middle.id.to_string())
            .await
            .unwrap()
            .unwrap();
        model.parents_id = serde_json::json!([base.id.to_string(), tip.id.to_string()]);
        model
            .clone()
            .into_active_model()
            .reset_all()
            .update(mono.get_connection())
            .await
            .unwrap();
        for new_ids in [pack.clone(), HashSet::new()] {
            let repo = test_monorepo(&storage, vec![cmd.clone()], pack.clone(), new_ids.clone());
            assert!(
                repo.build_push_chain(&cmd)
                    .await
                    .unwrap_err()
                    .to_string()
                    .contains("merge commit")
            );
        }
        model.parents_id = serde_json::json!([tip.id.to_string()]);
        model
            .clone()
            .into_active_model()
            .reset_all()
            .update(mono.get_connection())
            .await
            .unwrap();
        for new_ids in [pack.clone(), HashSet::new()] {
            let repo = test_monorepo(&storage, vec![cmd.clone()], pack.clone(), new_ids.clone());
            assert!(
                repo.build_push_chain(&cmd)
                    .await
                    .unwrap_err()
                    .to_string()
                    .contains("cycle")
            );
        }
        assert!(
            super::PushChain::from_known_tip(&cmd, tip.clone(), &mono, 3)
                .await
                .unwrap_err()
                .to_string()
                .contains("more than 3")
        );
        model.parents_id = serde_json::json!([base.id.to_string()]);
        model.tree = ObjectHash::new_for_kind(other, b"wrong algorithm").to_string();
        model
            .into_active_model()
            .reset_all()
            .update(mono.get_connection())
            .await
            .unwrap();
        for new_ids in [pack.clone(), HashSet::new()] {
            let repo = test_monorepo(&storage, vec![cmd.clone()], pack.clone(), new_ids.clone());
            assert!(
                repo.build_push_chain(&cmd)
                    .await
                    .unwrap_err()
                    .to_string()
                    .contains("invalid native commit identity")
            );
        }
        assert!(
            super::PushChain::from_known_tip(&cmd, tip, &mono, 3)
                .await
                .unwrap_err()
                .to_string()
                .contains("invalid native commit identity")
        );
        assert_eq!(get_hash_kind(), other);
    }

    async fn native_push_chain_metadata(
        kind: git_internal::hash::HashKind,
        format: crate::config::MonoObjectFormat,
    ) {
        use git_internal::hash::{HashKind, get_hash_kind, set_hash_kind_for_test};
        use sea_orm::ActiveModelTrait;

        let other = if kind == HashKind::Sha1 {
            HashKind::Sha256
        } else {
            HashKind::Sha1
        };
        let _guard = set_hash_kind_for_test(other);
        let (_temp, storage) = native_push_chain_storage(format, PushPolicy::Review).await;
        let mono = storage.mono_storage();
        let base = ObjectHash::new_for_kind(kind, b"base");
        let tip = native_push_chain_commit(kind, vec![base], "tip");
        mono.save_mega_commits(vec![tip.clone()], None)
            .await
            .unwrap();
        let cmd = RefCommand::new(
            base.to_string(),
            tip.id.to_string(),
            MEGA_BRANCH_NAME.to_owned(),
        );
        let noop = test_monorepo(&storage, vec![cmd.clone()], HashSet::new(), HashSet::new());
        assert!(noop.build_push_chain(&cmd).await.unwrap().is_none());
        assert!(
            noop.no_op_notice
                .lock()
                .unwrap()
                .as_ref()
                .unwrap()
                .contains("no new commit")
        );
        let original = mono
            .get_commit_by_hash(&tip.id.to_string())
            .await
            .unwrap()
            .unwrap();
        for (case, expected) in [
            (0, "identity"),
            (1, "parents"),
            (2, "identity"),
            (3, "signature"),
            (4, "signature"),
            (5, "body"),
        ] {
            let mut bad = original.clone();
            match case {
                0 => bad.tree = ObjectHash::new_for_kind(other, b"wrong tree").to_string(),
                1 => bad.parents_id = serde_json::json!({"not": "an array"}),
                2 => {
                    bad.parents_id =
                        serde_json::json!([
                            ObjectHash::new_for_kind(other, b"wrong parent").to_string()
                        ])
                }
                3 => bad.author = None,
                4 => bad.committer = None,
                _ => bad.content = None,
            }
            bad.into_active_model()
                .reset_all()
                .update(mono.get_connection())
                .await
                .unwrap();
            let pack = id_set(&[&tip.id.to_string()]);
            let repo = test_monorepo(&storage, vec![cmd.clone()], pack.clone(), pack);
            assert!(
                repo.build_push_chain(&cmd)
                    .await
                    .unwrap_err()
                    .to_string()
                    .contains(expected),
                "case {case}"
            );
            assert!(repo.push_chain_cache.lock().unwrap().is_empty());
            assert_eq!(get_hash_kind(), other);
        }
    }

    async fn native_push_chain_paths(
        kind: git_internal::hash::HashKind,
        format: crate::config::MonoObjectFormat,
    ) {
        use git_internal::hash::{HashKind, get_hash_kind, set_hash_kind_for_test};
        use sea_orm::ActiveModelTrait;

        let other = if kind == HashKind::Sha1 {
            HashKind::Sha256
        } else {
            HashKind::Sha1
        };
        let _guard = set_hash_kind_for_test(other);
        let (_temp, storage) = native_push_chain_storage(format, PushPolicy::Trunk).await;
        let mono = storage.mono_storage();
        let child = Tree::from_tree_items_with_kind(
            kind,
            vec![TreeItem::new(
                TreeItemMode::Blob,
                ObjectHash::new_for_kind(kind, b"blob"),
                "leaf.txt".to_owned(),
            )],
        )
        .unwrap();
        let root = Tree::from_tree_items_with_kind(
            kind,
            vec![TreeItem::new(
                TreeItemMode::Tree,
                child.id,
                "project".to_owned(),
            )],
        )
        .unwrap();
        let commit_id = ObjectHash::new_for_kind(kind, b"root commit");
        mono.save_mega_trees(vec![child.clone(), root.clone()], commit_id, None)
            .await
            .unwrap();
        mono.save_refs(
            mega_refs::Model::new(
                "/",
                MEGA_BRANCH_NAME.to_owned(),
                commit_id.to_string(),
                root.id.to_string(),
                false,
            ),
            None,
        )
        .await
        .unwrap();
        let cmd = RefCommand::new(
            "0".repeat(commit_id.to_string().len()),
            commit_id.to_string(),
            MEGA_BRANCH_NAME.to_owned(),
        );
        let mut repo = test_monorepo(&storage, vec![cmd.clone()], HashSet::new(), HashSet::new());
        for (path, expected) in [
            ("/project", None),
            ("/missing", Some("/missing")),
            ("/project/leaf.txt", Some("/project/leaf.txt")),
        ] {
            repo.path = PathBuf::from(path);
            assert_eq!(
                repo.trunk_creation_path(&cmd).await.unwrap().as_deref(),
                expected
            );
            assert_eq!(get_hash_kind(), other);
        }
        let txn = mono.get_connection().begin().await.unwrap();
        assert_eq!(
            mono.resolve_path_tree_hash_in_txn_with_kind(
                &root.id.to_string(),
                "/project",
                &txn,
                kind
            )
            .await
            .unwrap(),
            Some(child.id.to_string())
        );
        assert!(
            mono.resolve_path_tree_hash_in_txn_with_kind("invalid", "/project", &txn, kind)
                .await
                .is_err()
        );
        if kind == HashKind::Sha1 {
            let _same = set_hash_kind_for_test(HashKind::Sha1);
            assert_eq!(
                mono.resolve_path_tree_hash_in_txn(&root.id.to_string(), "/project", &txn)
                    .await
                    .unwrap(),
                Some(child.id.to_string())
            );
        }
        txn.rollback().await.unwrap();
        let mut corrupt = mono
            .get_tree_by_hash(&child.id.to_string())
            .await
            .unwrap()
            .unwrap();
        corrupt.sub_trees = vec![0];
        corrupt
            .into_active_model()
            .reset_all()
            .update(mono.get_connection())
            .await
            .unwrap();
        repo.path = PathBuf::from("/project");
        assert!(
            repo.trunk_creation_path(&cmd)
                .await
                .unwrap_err()
                .to_string()
                .contains("invalid native tree body")
        );
        assert_eq!(get_hash_kind(), other);
    }

    #[tokio::test]
    async fn native_push_chain_sha1_matrix() {
        native_push_chain_matrix(
            git_internal::hash::HashKind::Sha1,
            crate::config::MonoObjectFormat::Sha1,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_sha1_metadata() {
        native_push_chain_metadata(
            git_internal::hash::HashKind::Sha1,
            crate::config::MonoObjectFormat::Sha1,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_sha1_paths() {
        native_push_chain_paths(
            git_internal::hash::HashKind::Sha1,
            crate::config::MonoObjectFormat::Sha1,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_sha256_matrix() {
        native_push_chain_matrix(
            git_internal::hash::HashKind::Sha256,
            crate::config::MonoObjectFormat::Sha256,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_sha256_metadata() {
        native_push_chain_metadata(
            git_internal::hash::HashKind::Sha256,
            crate::config::MonoObjectFormat::Sha256,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_sha256_paths() {
        native_push_chain_paths(
            git_internal::hash::HashKind::Sha256,
            crate::config::MonoObjectFormat::Sha256,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_blake3_matrix() {
        native_push_chain_matrix(
            git_internal::hash::HashKind::Blake3,
            crate::config::MonoObjectFormat::Blake3,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_blake3_metadata() {
        native_push_chain_metadata(
            git_internal::hash::HashKind::Blake3,
            crate::config::MonoObjectFormat::Blake3,
        )
        .await;
    }

    #[tokio::test]
    async fn native_push_chain_blake3_paths() {
        native_push_chain_paths(
            git_internal::hash::HashKind::Blake3,
            crate::config::MonoObjectFormat::Blake3,
        )
        .await;
    }

    #[tokio::test]
    async fn review_finalize_persists_cl_ref_atomically_with_cl_and_outbox() {
        use crate::callisto::cl_webhook_outbox;

        let temp = TempDir::new().expect("temp");
        let storage = test_storage(temp.path()).await;
        let (root_commit_id, _root_tree_id) = seed_root_with_dir(&storage, "foo").await;

        let new_tree = Tree::from_tree_items(vec![blob_item(
            "hello.txt",
            "dddddddddddddddddddddddddddddddddddddddd",
        )])
        .expect("new tree");
        let parent_oid = ObjectHash::from_str(&root_commit_id).expect("parent oid");
        let new_commit = Commit::from_tree_id(new_tree.id, vec![parent_oid], "feat: atomic cl ref");
        let new_commit_id = new_commit.id.to_string();
        let new_tree_id = new_tree.id.to_string();

        storage
            .mono_storage()
            .save_mega_trees(vec![new_tree], new_commit.id, None)
            .await
            .expect("save new tree");
        storage
            .mono_storage()
            .save_mega_commits(vec![new_commit], None)
            .await
            .expect("save new commit");

        let cmd = RefCommand::new(
            root_commit_id.clone(),
            new_commit_id.clone(),
            MEGA_BRANCH_NAME.to_string(),
        );
        let mut pack_commits = HashSet::new();
        pack_commits.insert(new_commit_id.clone());
        let repo = test_monorepo(&storage, vec![cmd], pack_commits.clone(), pack_commits);

        // Pre-pipeline step must NOT pre-write any refs/cl/* row for non-delete review pushes.
        repo.persist_mono_branch_cl_mega_refs_transaction()
            .await
            .expect("pre-pipeline step succeeds");
        let mono = storage.mono_storage();
        let conn = mono.get_connection();
        let pre_cl_refs = mega_refs::Entity::find()
            .filter(mega_refs::Column::IsCl.eq(true))
            .count(conn)
            .await
            .expect("count pre-pipeline cl refs");
        assert_eq!(
            pre_cl_refs, 0,
            "non-delete review push must not pre-write refs/cl/* before CL transaction"
        );

        // Full review finalize atomically creates mega_cl, refs/cl/<cl.link>, and outbox with the exact same link.
        repo.finalize_receive_pack()
            .await
            .expect("review finalize_receive_pack succeeds");

        let cl = storage
            .cl_storage()
            .get_open_cl_by_path("/", "tester")
            .await
            .expect("query open cl")
            .expect("open cl must exist");
        assert_eq!(cl.to_hash, new_commit_id);
        assert_eq!(repo.cl_link.read().await.as_deref(), Some(cl.link.as_str()));

        let cl_refs = mega_refs::Entity::find()
            .filter(mega_refs::Column::IsCl.eq(true))
            .all(conn)
            .await
            .expect("query cl refs");
        assert_eq!(cl_refs.len(), 1, "exactly one refs/cl/* row must exist");
        assert_eq!(cl_refs[0].ref_name, format!("refs/cl/{}", cl.link));
        assert_eq!(cl_refs[0].ref_commit_hash, new_commit_id);
        assert_eq!(cl_refs[0].ref_tree_hash, new_tree_id);

        let outbox = cl_webhook_outbox::Entity::find()
            .filter(cl_webhook_outbox::Column::ClLink.eq(&cl.link))
            .all(conn)
            .await
            .expect("query cl webhook outbox");
        assert_eq!(outbox.len(), 1);
        assert_eq!(outbox[0].event_type, "cl.created");
        assert_eq!(outbox[0].head_revision, 1);
    }

    // -------------------------------------------------------------------------
    // Plan-20260920 Track 2 (OX-187, OX-02, OX-33, OX-09, OX-66, OX-151, OX-27, OX-28)
    // -------------------------------------------------------------------------

    #[derive(Clone)]
    enum MockBlobBehavior {
        Static(Vec<u8>),
        Chunked {
            chunks: Vec<Vec<u8>>,
            delay_ms: u64,
        },
        Blocked {
            started: Arc<tokio::sync::Notify>,
            started_count: Arc<std::sync::atomic::AtomicUsize>,
            release: tokio::sync::watch::Receiver<bool>,
            payload: Vec<u8>,
        },
        Error(String),
    }

    struct MockReportedBackend {
        commits: HashMap<String, mega_commit::Model>,
        trees: HashMap<String, mega_tree::Model>,
        blobs: HashMap<String, MockBlobBehavior>,
        fail_get_commits_by_hashes: Option<String>,
        fail_get_commit_by_hash: Option<String>,
        fail_get_trees_by_hashes: Option<String>,
        fail_tree_ids: HashSet<String>,
        blob_stream_calls: Arc<std::sync::atomic::AtomicUsize>,
    }

    impl MockReportedBackend {
        fn new() -> Self {
            Self {
                commits: HashMap::new(),
                trees: HashMap::new(),
                blobs: HashMap::new(),
                fail_get_commits_by_hashes: None,
                fail_get_commit_by_hash: None,
                fail_get_trees_by_hashes: None,
                fail_tree_ids: HashSet::new(),
                blob_stream_calls: Arc::new(std::sync::atomic::AtomicUsize::new(0)),
            }
        }

        fn insert_commit(&mut self, commit: &Commit) {
            let model: mega_commit::Model = commit.clone().into_mega_model(EntryMeta::default());
            self.commits.insert(commit.id.to_string(), model);
        }

        fn insert_tree(&mut self, tree: &Tree) {
            let mut model: mega_tree::Model = tree.clone().into_mega_model(EntryMeta::default());
            model.commit_id = "0".repeat(40);
            self.trees.insert(tree.id.to_string(), model);
        }

        fn insert_blob(&mut self, data: Vec<u8>) -> Blob {
            let blob = Blob::from_content_bytes_with_kind(
                git_internal::hash::HashKind::Sha1,
                data.clone(),
            )
            .unwrap();
            self.blobs
                .insert(blob.id.to_string(), MockBlobBehavior::Static(data));
            blob
        }
    }

    #[async_trait::async_trait]
    impl super::ReportedStorageBackend for MockReportedBackend {
        async fn get_commits_by_hashes(
            &self,
            hashes: &[String],
        ) -> Result<Vec<mega_commit::Model>, MegaError> {
            if let Some(ref msg) = self.fail_get_commits_by_hashes {
                return Err(MegaError::Other(msg.clone()));
            }
            Ok(hashes
                .iter()
                .filter_map(|h| self.commits.get(h).cloned())
                .collect())
        }

        async fn get_commit_by_hash(
            &self,
            hash: &str,
        ) -> Result<Option<mega_commit::Model>, MegaError> {
            if let Some(ref msg) = self.fail_get_commit_by_hash {
                return Err(MegaError::Other(msg.clone()));
            }
            Ok(self.commits.get(hash).cloned())
        }

        async fn get_trees_by_hashes(
            &self,
            hashes: Vec<String>,
        ) -> Result<Vec<mega_tree::Model>, MegaError> {
            if let Some(ref msg) = self.fail_get_trees_by_hashes {
                return Err(MegaError::Other(msg.clone()));
            }
            for h in &hashes {
                if self.fail_tree_ids.contains(h) {
                    return Err(MegaError::Other(format!("injected tree failure on {h}")));
                }
            }
            Ok(hashes
                .iter()
                .filter_map(|h| self.trees.get(h).cloned())
                .collect())
        }
    }

    #[async_trait::async_trait]
    impl super::ReportedPackBackend for MockReportedBackend {
        async fn get_blobs_stream(
            &self,
            hashes: Vec<String>,
        ) -> Result<crate::orbit_api::object_storage::MultiObjectByteStream<'_>, MegaError>
        {
            self.blob_stream_calls
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let mut items = Vec::with_capacity(hashes.len());
            for h in hashes {
                let Some(behavior) = self.blobs.get(&h).cloned() else {
                    continue;
                };
                let key = crate::orbit_api::object_storage::ObjectKey {
                    namespace: crate::orbit_api::object_storage::ObjectNamespace::Git,
                    key: h,
                };
                let byte_stream: crate::orbit_api::object_storage::ObjectByteStream = match behavior
                {
                    MockBlobBehavior::Static(data) => {
                        Box::pin(futures::stream::once(async move { Ok(Bytes::from(data)) }))
                    }
                    MockBlobBehavior::Chunked { chunks, delay_ms } => Box::pin(
                        futures::stream::unfold(chunks.into_iter(), move |mut iter| async move {
                            let next = iter.next()?;
                            if delay_ms > 0 {
                                tokio::time::sleep(std::time::Duration::from_millis(delay_ms))
                                    .await;
                            }
                            Some((Ok(Bytes::from(next)), iter))
                        }),
                    ),
                    MockBlobBehavior::Blocked {
                        started,
                        started_count,
                        mut release,
                        payload,
                    } => Box::pin(futures::stream::once(async move {
                        started_count.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                        started.notify_waiters();
                        let _ = release.wait_for(|released| *released).await;
                        Ok(Bytes::from(payload))
                    })),
                    MockBlobBehavior::Error(msg) => Box::pin(futures::stream::once(async move {
                        Err(std::io::Error::other(msg))
                    })),
                };
                items.push(Ok((
                    key,
                    byte_stream,
                    crate::orbit_api::object_storage::ObjectMeta::default(),
                )));
            }
            Ok(Box::pin(futures::stream::iter(items)))
        }

        async fn get_blob_metadata(
            &self,
            _hashes: Vec<String>,
        ) -> Result<HashMap<String, EntryMeta>, MegaError> {
            Ok(HashMap::new())
        }
    }

    fn make_single_blob_commit(
        backend: &mut MockReportedBackend,
        filename: &str,
        content: Vec<u8>,
        parents: Vec<ObjectHash>,
        message: &str,
    ) -> (Commit, Tree, Blob) {
        let blob = backend.insert_blob(content);
        let tree = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            blob.id,
            filename.to_string(),
        )])
        .unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, parents, message);
        backend.insert_commit(&commit);
        (commit, tree, blob)
    }

    fn deterministic_bytes(len: usize, seed: u64) -> Vec<u8> {
        let mut out = vec![0u8; len];
        let mut x = seed ^ 0xd1b5_4a32_d192_ed03;
        let mut i = 0;
        while i < len {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            let b = x.to_le_bytes();
            let n = (len - i).min(8);
            out[i..i + n].copy_from_slice(&b[..n]);
            i += n;
        }
        out
    }

    #[tokio::test]
    async fn reported_storage_lookup_adapter_maps_all_errors() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{PackStreamError, monorepo::ReportedStorageLookup};

        let mut b1 = MockReportedBackend::new();
        b1.fail_get_commits_by_hashes = Some("db down commits".into());
        let l1 = ReportedStorageLookup::new(Arc::new(b1), HashKind::Sha1);
        let err1 = l1
            .get_commits_by_hashes(&["a".repeat(40)])
            .await
            .expect_err("commits lookup error must map to Storage");
        assert!(matches!(err1, PackStreamError::Storage(ref m) if m.contains("db down commits")));

        let mut b2 = MockReportedBackend::new();
        b2.fail_get_commit_by_hash = Some("db down single commit".into());
        let l2 = ReportedStorageLookup::new(Arc::new(b2), HashKind::Sha1);
        let err2 = l2
            .get_commit_by_hash(&"b".repeat(40))
            .await
            .expect_err("single commit lookup error must map to Storage");
        assert!(matches!(
            err2,
            PackStreamError::Storage(ref m) if m.contains("db down single commit")
        ));

        let mut b3 = MockReportedBackend::new();
        b3.fail_get_trees_by_hashes = Some("db down trees".into());
        let l3 = ReportedStorageLookup::new(Arc::new(b3), HashKind::Sha1);
        let err3 = l3
            .get_trees_by_hashes(vec!["c".repeat(40)])
            .await
            .expect_err("trees lookup error must map to Storage");
        assert!(matches!(err3, PackStreamError::Storage(ref m) if m.contains("db down trees")));
    }

    #[tokio::test]
    async fn reported_storage_error_is_terminal() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            PackStreamError,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        // Setup check: malformed want OID fails as GitError before stream creation.
        let err =
            super::validate_reported_pack_oids(HashKind::Sha1, &["not-a-hex-oid".into()], &[])
                .expect_err("malformed want OID must return setup GitError");
        assert!(err.to_string().contains("malformed want OID"));

        // Mid-walk storage error returns terminal PackStreamError::Storage and ends stream.
        let mut backend = MockReportedBackend::new();
        let (c1, _, _) =
            make_single_blob_commit(&mut backend, "a.txt", b"hello".to_vec(), vec![], "c1");
        let (c2, _, _) =
            make_single_blob_commit(&mut backend, "b.txt", b"world".to_vec(), vec![c1.id], "c2");
        backend.fail_get_commit_by_hash = Some("injected ancestor lookup failure".into());

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![c2.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            ReportedPackHooks::default(),
        );

        let first = stream.next().await.expect("must emit terminal error");
        assert!(
            matches!(first, Err(PackStreamError::Storage(ref m)) if m.contains("injected ancestor lookup failure")),
            "expected Storage error, got {first:?}"
        );
        assert!(
            stream.next().await.is_none(),
            "no items allowed after terminal error"
        );
    }

    #[tokio::test]
    async fn reported_error_terminates_without_trailer() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            PackStreamError,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        // Emit one good large blob (producing pack chunks) and a second failing blob;
        // verify stream terminates on first Err with zero chunks after Err and no valid trailer.
        let mut backend = MockReportedBackend::new();
        let good_blob = backend.insert_blob(deterministic_bytes(64 * 1024, 11));
        let bad_hash = ObjectHash::from_hex_for_kind(HashKind::Sha1, &"f".repeat(40)).unwrap();
        backend.blobs.insert(
            bad_hash.to_string(),
            MockBlobBehavior::Error("disk read failed".into()),
        );
        let tree = Tree::from_tree_items(vec![
            TreeItem::new(TreeItemMode::Blob, good_blob.id, "01_good.bin".into()),
            TreeItem::new(TreeItemMode::Blob, bad_hash, "02_bad.bin".into()),
        ])
        .unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "partial fail");
        backend.insert_commit(&commit);

        let mut limits = ReportedPackLimits::default_q6b();
        limits.fold_concurrency = 1; // deterministic order: good blob first, bad blob second

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            limits,
            ReportedPackHooks::default(),
        );

        let mut saw_err: Option<PackStreamError> = None;
        let mut chunks_after_err = 0usize;
        let mut raw_bytes = Vec::new();
        while let Some(item) = stream.next().await {
            match item {
                Ok(chunk) => {
                    if saw_err.is_some() {
                        chunks_after_err += 1;
                    }
                    raw_bytes.extend_from_slice(&chunk);
                }
                Err(err) => {
                    assert!(saw_err.is_none(), "must emit at most one terminal error");
                    saw_err = Some(err);
                }
            }
        }
        assert!(
            matches!(saw_err, Some(PackStreamError::Storage(_))),
            "expected Storage error, got {saw_err:?}"
        );
        assert_eq!(chunks_after_err, 0, "no chunks may follow first Err");
        assert!(
            stream.next().await.is_none(),
            "subsequent polls stay terminated"
        );
    }

    #[tokio::test]
    async fn reported_trailer_and_join_gate() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            PackStreamError,
            monorepo::{
                ReportedEncoderFault, ReportedPackHooks, ReportedPackLimits,
                spawn_reported_pack_stream,
            },
        };

        let make_repo = || {
            let mut backend = MockReportedBackend::new();
            let (c1, _, _) =
                make_single_blob_commit(&mut backend, "f.txt", b"payload".to_vec(), vec![], "c1");
            (Arc::new(backend), c1.id.to_string())
        };

        // 1. Sender close before trailer -> terminal Encode error, never clean None.
        // 2. Producer join failure (panic) -> terminal Encode error, never clean None.
        // 3. Encoder panic after writing trailer -> terminal Encode error, never clean None.
        // 4. Encoder unexpected cancel -> terminal Encode error, never clean None.
        for fault in [
            ReportedEncoderFault::CloseSenderBeforeTrailer,
            ReportedEncoderFault::ProducerJoinFail,
            ReportedEncoderFault::EncoderPanicAfterTrailer,
            ReportedEncoderFault::EncoderUnexpectedCancel,
        ] {
            let (backend, want) = make_repo();
            let hooks = ReportedPackHooks {
                encoder_fault: Some(fault),
                ..Default::default()
            };

            let mut stream = spawn_reported_pack_stream(
                backend,
                HashKind::Sha1,
                vec![want],
                vec![],
                ReportedPackLimits::default_q6b(),
                hooks,
            );

            let mut terminal: Option<PackStreamError> = None;
            while let Some(item) = stream.next().await {
                if let Err(err) = item {
                    terminal = Some(err);
                }
            }
            assert!(
                matches!(terminal, Some(PackStreamError::Encode(_))),
                "fault {fault:?} must fail with terminal Encode before None, got {terminal:?}"
            );
            assert!(stream.next().await.is_none());
        }
    }

    #[tokio::test]
    async fn reported_drop_cancels_walker_and_encoder() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        use git_internal::hash::HashKind;

        use crate::ceres::pack::monorepo::{
            ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream,
        };

        let mut backend = MockReportedBackend::new();
        let started = Arc::new(tokio::sync::Notify::new());
        let started_count = Arc::new(AtomicUsize::new(0));
        let (_release_tx, release_rx) = tokio::sync::watch::channel(false);

        let mut items = Vec::new();
        for i in 0..40usize {
            let payload = vec![i as u8; 4096];
            let blob = Blob::from_content_bytes_with_kind(HashKind::Sha1, payload.clone()).unwrap();
            backend.blobs.insert(
                blob.id.to_string(),
                MockBlobBehavior::Blocked {
                    started: Arc::clone(&started),
                    started_count: Arc::clone(&started_count),
                    release: release_rx.clone(),
                    payload,
                },
            );
            items.push(TreeItem::new(
                TreeItemMode::Blob,
                blob.id,
                format!("blob_{i:02}.bin"),
            ));
        }
        let tree = Tree::from_tree_items(items).unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "drop cancel test");
        backend.insert_commit(&commit);

        let spawned_folds = Arc::new(AtomicUsize::new(0));
        let spawned_folds_hook = Arc::clone(&spawned_folds);
        let hooks = ReportedPackHooks {
            on_fold_spawn: Some(Arc::new(move || {
                spawned_folds_hook.fetch_add(1, Ordering::SeqCst);
            })),
            ..Default::default()
        };

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks,
        );

        let coord = stream
            .take_coordinator_handle()
            .expect("coordinator handle present");

        // Wait until first batch of folds (capped at 16) is running and blocked.
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
        while started_count.load(Ordering::SeqCst) < 16 {
            assert!(
                tokio::time::Instant::now() < deadline,
                "expected 16 folds to start"
            );
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        let spawned_before_drop = spawned_folds.load(Ordering::SeqCst);
        assert_eq!(spawned_before_drop, 16);

        // Drop the stream without releasing the blocked folds -> must cancel walker & encoder and bounded-join without panic.
        drop(stream);

        tokio::time::timeout(std::time::Duration::from_secs(5), coord)
            .await
            .expect("coordinator + walker + encoder must join in bounded time after drop")
            .expect("coordinator must not panic on cancel/closed sender");

        assert_eq!(
            spawned_folds.load(Ordering::SeqCst),
            spawned_before_drop,
            "no additional blob folds may be scheduled after drop/cancel"
        );
    }

    #[tokio::test]
    async fn reported_walk_caps_incremental_and_full() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            PackStreamError,
            monorepo::{
                PACK_MAX_WALK_COMMITS_FULL, PACK_MAX_WALK_COMMITS_INCREMENTAL, ReportedPackHooks,
                ReportedPackLimits, spawn_reported_pack_stream,
            },
        };

        assert_eq!(PACK_MAX_WALK_COMMITS_INCREMENTAL, 4096);
        assert_eq!(PACK_MAX_WALK_COMMITS_FULL, 65536);

        // Build one shared blob/tree and a 65,537-commit linear chain in memory.
        let mut backend = MockReportedBackend::new();
        let blob = backend.insert_blob(b"x".to_vec());
        let tree =
            Tree::from_tree_items(vec![TreeItem::new(TreeItemMode::Blob, blob.id, "x".into())])
                .unwrap();
        backend.insert_tree(&tree);

        let mut commits: Vec<ObjectHash> = Vec::with_capacity(65_537);
        let mut prev: Option<ObjectHash> = None;
        for i in 0..65_537usize {
            let parents = prev.into_iter().collect();
            let c = Commit::from_tree_id(tree.id, parents, &format!("c{i}"));
            backend.insert_commit(&c);
            commits.push(c.id);
            prev = Some(c.id);
        }
        let backend = Arc::new(backend);

        // 1. Incremental walk of 4097 commits (have = commits[0], want = commits[4097]) exceeds 4096 -> Encode.
        let mut inc_over = spawn_reported_pack_stream(
            Arc::clone(&backend),
            HashKind::Sha1,
            vec![commits[4097].to_string()],
            vec![commits[0].to_string()],
            ReportedPackLimits::default_q6b(),
            ReportedPackHooks::default(),
        );
        let inc_err = inc_over.next().await.expect("incremental overflow error");
        assert!(
            matches!(inc_err, Err(PackStreamError::Encode(ref m)) if m.contains("4096")),
            "expected incremental 4096 cap Encode error, got {inc_err:?}"
        );
        assert!(inc_over.next().await.is_none());

        // 2. Full walk of 4098 commits (have = [], want = commits[4097]) is UNDER 65536 -> succeeds!
        let walked_full = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let walked_full_hook = Arc::clone(&walked_full);
        let hooks = ReportedPackHooks {
            on_walk_done: Some(Arc::new(move |is_full, count| {
                assert!(is_full, "have=[] must use full walk");
                walked_full_hook.store(count, std::sync::atomic::Ordering::SeqCst);
            })),
            ..Default::default()
        };
        let mut full_ok = spawn_reported_pack_stream(
            Arc::clone(&backend),
            HashKind::Sha1,
            vec![commits[4097].to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks,
        );
        let mut total_bytes = 0usize;
        while let Some(item) = full_ok.next().await {
            total_bytes += item.expect("full walk <= 65536 succeeds").len();
        }
        assert!(total_bytes > 32);
        assert_eq!(walked_full.load(std::sync::atomic::Ordering::SeqCst), 4098);

        // 3. Full walk of 65,537 commits (have = [], want = commits[65536]) exceeds 65536 -> Encode (no truncate).
        let mut full_over = spawn_reported_pack_stream(
            Arc::clone(&backend),
            HashKind::Sha1,
            vec![commits[65_536].to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            ReportedPackHooks::default(),
        );
        let full_err = full_over.next().await.expect("full overflow error");
        assert!(
            matches!(full_err, Err(PackStreamError::Encode(ref m)) if m.contains("65536")),
            "expected full 65536 cap Encode error, got {full_err:?}"
        );
        assert!(full_over.next().await.is_none());
    }

    #[tokio::test]
    async fn reported_object_id_cap() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            PackStreamError,
            monorepo::{
                PACK_MAX_OBJECT_IDS, ReportedPackHooks, ReportedPackLimits,
                insert_bounded_object_id, spawn_reported_pack_stream,
            },
        };

        assert_eq!(PACK_MAX_OBJECT_IDS, 1_000_000);

        // Verify the exact default 1,000,000 cap rejects insertion #1,000,001 with Encode.
        let mut exact_set = HashSet::with_capacity(1_000_000);
        for i in 0..PACK_MAX_OBJECT_IDS {
            assert!(
                insert_bounded_object_id(
                    &mut exact_set,
                    0,
                    format!("{i:040x}"),
                    PACK_MAX_OBJECT_IDS
                )
                .expect("within 1_000_000 cap")
            );
        }
        let exact_err = insert_bounded_object_id(
            &mut exact_set,
            0,
            format!("{:040x}", PACK_MAX_OBJECT_IDS),
            PACK_MAX_OBJECT_IDS,
        )
        .expect_err("1,000,001st object id must fail closed with Encode");
        assert!(matches!(exact_err, PackStreamError::Encode(_)));
        drop(exact_set);

        // Also verify end-to-end stream aborts before encode when object-id cap is exceeded.
        let mut backend = MockReportedBackend::new();
        let mut items = Vec::new();
        for i in 0..8usize {
            let blob = backend.insert_blob(format!("b{i}").into_bytes());
            items.push(TreeItem::new(TreeItemMode::Blob, blob.id, format!("f{i}")));
        }
        let tree = Tree::from_tree_items(items).unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "obj id cap");
        backend.insert_commit(&commit);

        let mut limits = ReportedPackLimits::default_q6b();
        limits.max_object_ids = 4;

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            limits,
            ReportedPackHooks::default(),
        );
        let first = stream.next().await.expect("must emit Encode error");
        assert!(
            matches!(first, Err(PackStreamError::Encode(ref m)) if m.contains("object-id")),
            "expected object-id Encode error, got {first:?}"
        );
        assert!(stream.next().await.is_none());
    }

    #[tokio::test]
    async fn missing_required_parent_is_storage() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            PackStreamError,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        let mut backend = MockReportedBackend::new();
        let missing_parent =
            ObjectHash::from_hex_for_kind(HashKind::Sha1, &"1".repeat(40)).unwrap();
        let (tip, _, _) = make_single_blob_commit(
            &mut backend,
            "file.txt",
            b"content".to_vec(),
            vec![missing_parent],
            "child with missing parent",
        );

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![tip.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            ReportedPackHooks::default(),
        );

        let first = stream.next().await.expect("missing parent error");
        assert!(
            matches!(first, Err(PackStreamError::Storage(ref m)) if m.contains(&missing_parent.to_string())),
            "missing required parent must return Storage, got {first:?}"
        );
        assert!(stream.next().await.is_none());
    }

    #[tokio::test]
    async fn reported_queue_stall_backpressures_without_drop() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            bounded_encoder::PACK_ENTRY_QUEUE_SLOTS,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        assert_eq!(PACK_ENTRY_QUEUE_SLOTS, 16);

        let mut backend = MockReportedBackend::new();
        let mut items = Vec::new();
        for i in 0..32usize {
            let blob = backend.insert_blob(format!("queued-blob-{i:02}").into_bytes());
            items.push(TreeItem::new(
                TreeItemMode::Blob,
                blob.id,
                format!("f{i:02}.txt"),
            ));
        }
        let tree = Tree::from_tree_items(items).unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "queue stall backpressure");
        backend.insert_commit(&commit);

        let gate = Arc::new(tokio::sync::Notify::new());
        let enqueued = Arc::new(AtomicUsize::new(0));
        let enqueued_hook = Arc::clone(&enqueued);
        let encoded_entries = Arc::new(AtomicUsize::new(0));
        let encoded_entries_hook = Arc::clone(&encoded_entries);

        let hooks = ReportedPackHooks {
            gate_encoder_recv: Some(Arc::clone(&gate)),
            on_entry_enqueued: Some(Arc::new(move || {
                enqueued_hook.fetch_add(1, Ordering::SeqCst);
            })),
            on_entry_start: Some(Arc::new(move |_| {
                encoded_entries_hook.fetch_add(1, Ordering::SeqCst);
            })),
            ..Default::default()
        };

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks,
        );

        // Encoder is stalled at gate: entry queue fills to exactly 16 slots and backpressures.
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
        while enqueued.load(Ordering::SeqCst) < PACK_ENTRY_QUEUE_SLOTS {
            assert!(
                tokio::time::Instant::now() < deadline,
                "expected entry queue to fill to 16 slots"
            );
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        tokio::time::sleep(std::time::Duration::from_millis(30)).await;
        assert_eq!(
            enqueued.load(Ordering::SeqCst),
            PACK_ENTRY_QUEUE_SLOTS,
            "producer must backpressure once 16 entry slots are full"
        );

        // Release encoder -> all 32 blobs + 1 tree + 1 commit = 34 entries arrive with zero loss.
        gate.notify_waiters();
        let mut pack = Vec::new();
        while let Some(item) = stream.next().await {
            pack.extend_from_slice(&item.expect("pack chunk ok"));
        }
        assert_eq!(encoded_entries.load(Ordering::SeqCst), 34);
        assert_eq!(u32::from_be_bytes(pack[8..12].try_into().unwrap()), 34);
    }

    #[tokio::test]
    async fn reported_entry_queue_cancel_stops_wait() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            bounded_encoder::PACK_ENTRY_QUEUE_SLOTS,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        let mut backend = MockReportedBackend::new();
        let mut items = Vec::new();
        for i in 0..24usize {
            let blob = backend.insert_blob(format!("cancel-wait-{i:02}").into_bytes());
            items.push(TreeItem::new(
                TreeItemMode::Blob,
                blob.id,
                format!("c{i:02}.txt"),
            ));
        }
        let tree = Tree::from_tree_items(items).unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "queue cancel wait");
        backend.insert_commit(&commit);

        let gate = Arc::new(tokio::sync::Notify::new());
        let enqueued = Arc::new(AtomicUsize::new(0));
        let enqueued_hook = Arc::clone(&enqueued);

        let hooks = ReportedPackHooks {
            gate_encoder_recv: Some(Arc::clone(&gate)),
            on_entry_enqueued: Some(Arc::new(move || {
                enqueued_hook.fetch_add(1, Ordering::SeqCst);
            })),
            ..Default::default()
        };

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks,
        );
        let coord = stream.take_coordinator_handle().expect("coordinator");

        // Wait until the 16-slot entry queue is full and producers are waiting for capacity.
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
        while enqueued.load(Ordering::SeqCst) < PACK_ENTRY_QUEUE_SLOTS {
            assert!(tokio::time::Instant::now() < deadline);
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;

        stream.cancel();
        drop(stream);

        tokio::time::timeout(std::time::Duration::from_secs(5), coord)
            .await
            .expect("waiting entry queue send must exit promptly on cancel")
            .expect("coordinator must not panic");
    }

    #[tokio::test]
    async fn live_incremental_pack_channel_unchanged() {
        let _tmp = TempDir::new().unwrap();
        let storage = test_storage(_tmp.path()).await;
        let expected_channel_size = storage.config().pack.channel_message_size;
        assert!(
            expected_channel_size > crate::ceres::pack::bounded_encoder::PACK_ENTRY_QUEUE_SLOTS,
            "live PackConfig.channel_message_size ({expected_channel_size}) must stay independent of reported 16-slot queue"
        );

        let blob = Blob::from_content("live-pack-blob");
        storage
            .git_service
            .save_object_from_raw(Bytes::from(blob.data.clone()))
            .await
            .expect("save blob");
        let tree = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            blob.id,
            "live.txt".into(),
        )])
        .unwrap();
        let commit = Commit::from_tree_id(tree.id, vec![], "live pack commit");
        storage
            .mono_storage()
            .save_mega_trees(vec![tree], commit.id, None)
            .await
            .expect("save tree");
        storage
            .mono_storage()
            .save_mega_commits(vec![commit.clone()], None)
            .await
            .expect("save commit");

        let repo = test_monorepo(&storage, vec![], HashSet::new(), HashSet::new());
        let mut live_stream = repo
            .incremental_pack(vec![commit.id.to_string()], vec![])
            .await
            .expect("live incremental_pack succeeds");
        let mut bytes = Vec::new();
        while let Some(chunk) = live_stream.next().await {
            bytes.extend_from_slice(&chunk);
        }
        assert!(bytes.starts_with(b"PACK"));
        assert_eq!(u32::from_be_bytes(bytes[8..12].try_into().unwrap()), 3);
    }

    #[tokio::test]
    async fn reported_fold_permit_blocks_before_spawn() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            bounded_encoder::PACK_FOLD_CONCURRENCY,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        assert_eq!(PACK_FOLD_CONCURRENCY, 16);

        let mut backend = MockReportedBackend::new();
        let started = Arc::new(tokio::sync::Notify::new());
        let started_count = Arc::new(AtomicUsize::new(0));
        let (release_tx, release_rx) = tokio::sync::watch::channel(false);

        let mut items = Vec::new();
        for i in 0..20usize {
            let payload = format!("fold-permit-{i:02}").into_bytes();
            let blob = Blob::from_content_bytes_with_kind(HashKind::Sha1, payload.clone()).unwrap();
            backend.blobs.insert(
                blob.id.to_string(),
                MockBlobBehavior::Blocked {
                    started: Arc::clone(&started),
                    started_count: Arc::clone(&started_count),
                    release: release_rx.clone(),
                    payload,
                },
            );
            items.push(TreeItem::new(
                TreeItemMode::Blob,
                blob.id,
                format!("p{i:02}.txt"),
            ));
        }
        let tree = Tree::from_tree_items(items).unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "fold permit test");
        backend.insert_commit(&commit);

        let spawned = Arc::new(AtomicUsize::new(0));
        let spawned_hook = Arc::clone(&spawned);
        let hooks = ReportedPackHooks {
            on_fold_spawn: Some(Arc::new(move || {
                spawned_hook.fetch_add(1, Ordering::SeqCst);
            })),
            ..Default::default()
        };

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks,
        );

        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
        while started_count.load(Ordering::SeqCst) < 16 {
            assert!(tokio::time::Instant::now() < deadline);
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        tokio::time::sleep(std::time::Duration::from_millis(30)).await;
        assert_eq!(
            spawned.load(Ordering::SeqCst),
            16,
            "17th fold must wait for concurrency permit BEFORE spawning"
        );

        let _ = release_tx.send(true);
        let mut pack = Vec::new();
        while let Some(item) = stream.next().await {
            pack.extend_from_slice(&item.expect("pack chunk ok"));
        }
        assert_eq!(spawned.load(Ordering::SeqCst), 20);
        assert_eq!(u32::from_be_bytes(pack[8..12].try_into().unwrap()), 22);
    }

    #[tokio::test]
    async fn reported_output_windows_bound_channel_bytes() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            bounded_encoder::{
                EncodeBudgetTracker, PACK_MAX_OUTPUT_RESIDENT_BYTES, PACK_OUTPUT_QUEUE_SLOTS,
                PACK_OUTPUT_WINDOW_BYTES,
            },
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        assert_eq!(PACK_OUTPUT_QUEUE_SLOTS, 64);
        assert_eq!(PACK_OUTPUT_WINDOW_BYTES, 16 * 1024);
        assert_eq!(PACK_MAX_OUTPUT_RESIDENT_BYTES, 1024 * 1024);

        // 2 MiB incompressible blob -> > 128 output windows (> 1 MiB total), proving 64-slot backpressure
        // and <= 16 KiB per window with zero dropped windows on slow receiver.
        let mut backend = MockReportedBackend::new();
        let payload = deterministic_bytes(2 * 1024 * 1024, 0x777);
        let (commit, _, _) = make_single_blob_commit(
            &mut backend,
            "big.bin",
            payload,
            vec![],
            "output window cap",
        );

        let tracker = EncodeBudgetTracker::default_q6b();
        let hooks = ReportedPackHooks {
            tracker: Some(Arc::clone(&tracker)),
            ..Default::default()
        };

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks,
        );

        // Pause consumer briefly so encoder saturates the 64-slot output channel.
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
        while tracker.enqueued_chunks() < PACK_OUTPUT_QUEUE_SLOTS {
            assert!(tokio::time::Instant::now() < deadline);
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        tokio::time::sleep(std::time::Duration::from_millis(25)).await;
        assert_eq!(
            tracker.enqueued_chunks(),
            PACK_OUTPUT_QUEUE_SLOTS,
            "stalled consumer must bound enqueued output slots to 64"
        );
        assert!(
            tracker.enqueued_bytes() <= PACK_MAX_OUTPUT_RESIDENT_BYTES,
            "enqueued output bytes {} must stay <= 1 MiB while receiver is stalled",
            tracker.enqueued_bytes()
        );

        // Slowly drain all windows and verify every window <= 16 KiB and valid pack integrity.
        let mut pack = Vec::new();
        let mut received_chunks = 0usize;
        while let Some(item) = stream.next().await {
            let chunk = item.expect("window ok");
            assert!(
                chunk.len() <= PACK_OUTPUT_WINDOW_BYTES,
                "window len {} exceeded 16 KiB",
                chunk.len()
            );
            pack.extend_from_slice(&chunk);
            received_chunks += 1;
        }
        assert_eq!(received_chunks, tracker.enqueued_chunks());
        assert_eq!(pack.len(), tracker.enqueued_bytes());
        assert!(tracker.max_chunk_bytes() <= PACK_OUTPUT_WINDOW_BYTES);
        assert!(pack.len() > PACK_MAX_OUTPUT_RESIDENT_BYTES);
        assert!(pack.starts_with(b"PACK"));

        // Receiver drop / close stops further enqueueing immediately.
        let mut backend2 = MockReportedBackend::new();
        let (c2, _, _) = make_single_blob_commit(
            &mut backend2,
            "big2.bin",
            deterministic_bytes(2 * 1024 * 1024, 0x888),
            vec![],
            "close stops enqueue",
        );
        let tracker2 = EncodeBudgetTracker::default_q6b();
        let hooks2 = ReportedPackHooks {
            tracker: Some(Arc::clone(&tracker2)),
            ..Default::default()
        };
        let mut stream2 = spawn_reported_pack_stream(
            Arc::new(backend2),
            HashKind::Sha1,
            vec![c2.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks2,
        );
        let coord2 = stream2.take_coordinator_handle().expect("coord2");
        let _first = stream2.next().await.expect("first window").expect("ok");
        drop(stream2);
        tokio::time::timeout(std::time::Duration::from_secs(5), coord2)
            .await
            .expect("closed receiver stops encoder")
            .expect("no panic");
        let enqueued_after_close = tracker2.enqueued_chunks();
        assert!(
            enqueued_after_close < received_chunks,
            "dropping receiver must stop enqueueing before full pack ({enqueued_after_close} < {received_chunks})"
        );
    }

    #[tokio::test]
    async fn live_incremental_pack_channel_compat() {
        let _tmp = TempDir::new().unwrap();
        let storage = test_storage(_tmp.path()).await;

        let blob = Blob::from_content_bytes_with_kind(
            git_internal::hash::HashKind::Sha1,
            deterministic_bytes(128 * 1024, 0xabc),
        )
        .unwrap();
        storage
            .git_service
            .save_object_from_raw(Bytes::from(blob.data.clone()))
            .await
            .expect("save blob");
        let tree = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            blob.id,
            "compat.bin".into(),
        )])
        .unwrap();
        let commit = Commit::from_tree_id(tree.id, vec![], "live compat");
        storage
            .mono_storage()
            .save_mega_trees(vec![tree], commit.id, None)
            .await
            .expect("save tree");
        storage
            .mono_storage()
            .save_mega_commits(vec![commit.clone()], None)
            .await
            .expect("save commit");

        let repo = test_monorepo(&storage, vec![], HashSet::new(), HashSet::new());
        let mut live = repo
            .incremental_pack(vec![commit.id.to_string()], vec![])
            .await
            .expect("live incremental_pack compat");
        let mut pack = Vec::new();
        while let Some(chunk) = live.next().await {
            pack.extend_from_slice(&chunk);
        }
        assert!(pack.starts_with(b"PACK"));
        assert!(pack.len() > 128 * 1024);
    }

    #[tokio::test]
    async fn reported_blob_budget_includes_queued_entries() {
        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            bounded_encoder::BlobBudget,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        // 8 blobs of 64 KiB each = 512 KiB total, aggregate cap = 256 KiB (4 blobs).
        // With encoder initially stalled, fold + queued + encoder aggregate must stay <= 256 KiB.
        let blob_len = 64 * 1024usize;
        let agg_cap = 256 * 1024usize;

        let mut backend = MockReportedBackend::new();
        let mut items = Vec::new();
        for i in 0..8usize {
            let payload = deterministic_bytes(blob_len, 1000 + i as u64);
            let blob = backend.insert_blob(payload);
            items.push(TreeItem::new(
                TreeItemMode::Blob,
                blob.id,
                format!("b{i:02}.bin"),
            ));
        }
        let tree = Tree::from_tree_items(items).unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "aggregate blob budget");
        backend.insert_commit(&commit);

        let blob_budget = BlobBudget::new(blob_len, agg_cap);
        let gate = Arc::new(tokio::sync::Notify::new());
        let hooks = ReportedPackHooks {
            blob_budget: Some(Arc::clone(&blob_budget)),
            gate_encoder_recv: Some(Arc::clone(&gate)),
            ..Default::default()
        };

        let mut limits = ReportedPackLimits::default_q6b();
        limits.max_blob_bytes = blob_len;
        limits.max_inflight_blob_bytes = agg_cap;
        limits.fold_concurrency = 4;

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            limits,
            hooks,
        );

        // Wait while encoder is stalled until queued blobs saturate the 256 KiB aggregate cap.
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
        while blob_budget.current_bytes().await < agg_cap {
            assert!(tokio::time::Instant::now() < deadline);
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
        tokio::time::sleep(std::time::Duration::from_millis(25)).await;
        assert!(
            blob_budget.peak_bytes().await <= agg_cap,
            "fold+queue+encoder peak {} must stay <= aggregate cap {agg_cap}",
            blob_budget.peak_bytes().await
        );

        gate.notify_waiters();
        let mut pack = Vec::new();
        while let Some(item) = stream.next().await {
            pack.extend_from_slice(&item.expect("chunk ok"));
        }
        assert!(pack.starts_with(b"PACK"));
        assert!(
            blob_budget.peak_bytes().await <= agg_cap,
            "aggregate peak {} never exceeds {agg_cap}",
            blob_budget.peak_bytes().await
        );
        assert_eq!(
            blob_budget.current_bytes().await,
            0,
            "all blob credits returned after encoder drops entries"
        );
    }

    #[tokio::test]
    async fn reported_oversized_blob_cancels_folds() {
        use std::sync::atomic::AtomicUsize;

        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            PackStreamError,
            bounded_encoder::BlobBudget,
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        let per_blob_cap = 64 * 1024usize;
        let mut backend = MockReportedBackend::new();
        let started = Arc::new(tokio::sync::Notify::new());
        let started_count = Arc::new(AtomicUsize::new(0));
        let (_release_tx, release_rx) = tokio::sync::watch::channel(false);

        let mut items = Vec::new();
        // 4 sibling folds blocked indefinitely + 1 oversized blob (> per_blob_cap).
        for i in 0..4usize {
            let payload = vec![i as u8; 1024];
            let blob = Blob::from_content_bytes_with_kind(HashKind::Sha1, payload.clone()).unwrap();
            backend.blobs.insert(
                blob.id.to_string(),
                MockBlobBehavior::Blocked {
                    started: Arc::clone(&started),
                    started_count: Arc::clone(&started_count),
                    release: release_rx.clone(),
                    payload,
                },
            );
            items.push(TreeItem::new(
                TreeItemMode::Blob,
                blob.id,
                format!("0_blocked_{i}.bin"),
            ));
        }

        let oversized = vec![0xABu8; per_blob_cap + 1];
        let oversized_blob =
            Blob::from_content_bytes_with_kind(HashKind::Sha1, oversized.clone()).unwrap();
        backend.blobs.insert(
            oversized_blob.id.to_string(),
            MockBlobBehavior::Chunked {
                chunks: vec![vec![0xABu8; 32 * 1024], vec![0xABu8; 32 * 1024 + 1]],
                delay_ms: 5,
            },
        );
        items.push(TreeItem::new(
            TreeItemMode::Blob,
            oversized_blob.id,
            "1_oversized.bin".into(),
        ));

        let tree = Tree::from_tree_items(items).unwrap();
        backend.insert_tree(&tree);
        let commit = Commit::from_tree_id(tree.id, vec![], "oversized blob cancels folds");
        backend.insert_commit(&commit);

        let blob_budget = BlobBudget::new(per_blob_cap, 16 * per_blob_cap);
        let hooks = ReportedPackHooks {
            blob_budget: Some(Arc::clone(&blob_budget)),
            ..Default::default()
        };

        let mut limits = ReportedPackLimits::default_q6b();
        limits.max_blob_bytes = per_blob_cap;
        limits.max_inflight_blob_bytes = 16 * per_blob_cap;

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            limits,
            hooks,
        );
        let coord = stream.take_coordinator_handle().expect("coord");

        // Never notify `release` — oversized blob error must cancel the 4 blocked sibling folds!
        let mut terminal: Option<PackStreamError> = None;
        while let Some(item) = stream.next().await {
            if let Err(err) = item {
                terminal = Some(err);
            }
        }
        assert!(
            matches!(terminal, Some(PackStreamError::Encode(ref m)) if m.contains("per-blob cap")),
            "expected per-blob Encode error, got {terminal:?}"
        );

        tokio::time::timeout(std::time::Duration::from_secs(5), coord)
            .await
            .expect("sibling folds must cancel and join promptly")
            .expect("no panic");
        assert_eq!(
            blob_budget.current_bytes().await,
            0,
            "all canceled fold credits released"
        );
    }

    #[tokio::test]
    async fn reported_blob_credit_survives_encoder_handoff() {
        use std::sync::atomic::{AtomicUsize, Ordering};

        use git_internal::hash::HashKind;

        use crate::ceres::pack::{
            bounded_encoder::{BlobBudget, PACK_MAX_BLOB_BYTES},
            monorepo::{ReportedPackHooks, ReportedPackLimits, spawn_reported_pack_stream},
        };

        // 64 MiB blob moves through fold -> entry queue -> BoundedPackEncoder:
        // credit remains 64 MiB upon entering encoder (never reset/doubled),
        // and payload pointer is not duplicated during handoff.
        let mut backend = MockReportedBackend::new();
        let payload = vec![0x42u8; PACK_MAX_BLOB_BYTES];
        let (commit, _, blob) = make_single_blob_commit(
            &mut backend,
            "max64m.bin",
            payload,
            vec![],
            "64 MiB handoff",
        );

        let blob_budget = BlobBudget::default_q6b();
        let observed_credit_in_encoder = Arc::new(AtomicUsize::new(0));
        let observed_credit_hook = Arc::clone(&observed_credit_in_encoder);
        let observed_blob_len = Arc::new(AtomicUsize::new(0));
        let observed_blob_len_hook = Arc::clone(&observed_blob_len);
        let observed_ptr = Arc::new(AtomicUsize::new(0));
        let observed_ptr_hook = Arc::clone(&observed_ptr);
        let blob_id = blob.id;

        let hooks = ReportedPackHooks {
            blob_budget: Some(Arc::clone(&blob_budget)),
            on_entry_start: Some(Arc::new(move |budgeted| {
                if budgeted.entry.hash == blob_id {
                    observed_blob_len_hook.store(budgeted.entry.data.len(), Ordering::SeqCst);
                    observed_ptr_hook
                        .store(budgeted.entry.data.as_ptr() as usize, Ordering::SeqCst);
                    let credit_bytes = budgeted
                        ._blob_credit
                        .as_ref()
                        .map(|c| c.bytes())
                        .unwrap_or(0);
                    observed_credit_hook.store(credit_bytes, Ordering::SeqCst);
                }
            })),
            ..Default::default()
        };

        let mut stream = spawn_reported_pack_stream(
            Arc::new(backend),
            HashKind::Sha1,
            vec![commit.id.to_string()],
            vec![],
            ReportedPackLimits::default_q6b(),
            hooks,
        );

        let mut total_bytes = 0usize;
        while let Some(item) = stream.next().await {
            total_bytes += item.expect("chunk ok").len();
        }
        assert!(total_bytes > 32);
        assert_eq!(
            observed_blob_len.load(Ordering::SeqCst),
            PACK_MAX_BLOB_BYTES
        );
        assert_ne!(observed_ptr.load(Ordering::SeqCst), 0);
        assert_eq!(
            observed_credit_in_encoder.load(Ordering::SeqCst),
            PACK_MAX_BLOB_BYTES,
            "64 MiB BlobCredit must stay attached until encoder drops Entry"
        );
        assert_eq!(
            blob_budget.peak_bytes().await,
            PACK_MAX_BLOB_BYTES,
            "handoff across fold -> queue -> encoder must not double-count or clone payload"
        );
        assert_eq!(
            blob_budget.current_bytes().await,
            0,
            "credit released once encoder finishes and drops Entry"
        );
    }

    #[tokio::test]
    async fn reported_cursor_have_vs_client_have() {
        let _tmp = TempDir::new().unwrap();
        let storage = test_storage(_tmp.path()).await;

        let b1 = Blob::from_content("commit-1-content");
        let b2 = Blob::from_content("commit-2-content");
        storage
            .git_service
            .save_object_from_raw(Bytes::from(b1.data.clone()))
            .await
            .expect("save b1");
        storage
            .git_service
            .save_object_from_raw(Bytes::from(b2.data.clone()))
            .await
            .expect("save b2");

        let t1 = Tree::from_tree_items(vec![TreeItem::new(
            TreeItemMode::Blob,
            b1.id,
            "a.txt".into(),
        )])
        .unwrap();
        let c1 = Commit::from_tree_id(t1.id, vec![], "base commit");
        let t2 = Tree::from_tree_items(vec![
            TreeItem::new(TreeItemMode::Blob, b1.id, "a.txt".into()),
            TreeItem::new(TreeItemMode::Blob, b2.id, "b.txt".into()),
        ])
        .unwrap();
        let c2 = Commit::from_tree_id(t2.id, vec![c1.id], "tip commit");

        storage
            .mono_storage()
            .save_mega_trees(vec![t1], c1.id, None)
            .await
            .expect("save t1");
        storage
            .mono_storage()
            .save_mega_commits(vec![c1.clone()], None)
            .await
            .expect("save c1");
        storage
            .mono_storage()
            .save_mega_trees(vec![t2], c2.id, None)
            .await
            .expect("save t2");
        storage
            .mono_storage()
            .save_mega_commits(vec![c2.clone()], None)
            .await
            .expect("save c2");

        let repo = test_monorepo(&storage, vec![], HashSet::new(), HashSet::new());

        // 1. Reported incremental with locally present cursor tip `have = [c1]` packs ONLY delta (c2, t2, b2 = 3 objects).
        let mut inc_reported = repo
            .incremental_pack_reported(vec![c2.id.to_string()], vec![c1.id.to_string()])
            .await
            .expect("reported incremental");
        let mut inc_pack = Vec::new();
        while let Some(item) = inc_reported.next().await {
            inc_pack.extend_from_slice(&item.expect("inc chunk"));
        }
        assert_eq!(
            u32::from_be_bytes(inc_pack[8..12].try_into().unwrap()),
            3,
            "incremental reported pack with present cursor tip must contain only 3 delta objects"
        );

        // 2. Reported with missing cursor tip falls back to full pack (c2, c1, t2, t1, b2, b1 = 6 objects).
        let missing_cursor = "d".repeat(40);
        let mut fallback_reported = repo
            .incremental_pack_reported(vec![c2.id.to_string()], vec![missing_cursor.clone()])
            .await
            .expect("reported missing cursor fallback");
        let mut full_pack = Vec::new();
        while let Some(item) = fallback_reported.next().await {
            full_pack.extend_from_slice(&item.expect("fallback chunk"));
        }
        assert_eq!(
            u32::from_be_bytes(full_pack[8..12].try_into().unwrap()),
            6,
            "missing cursor tip must fall back to full pack (6 objects)"
        );

        // 3. Live client negotiated unknown `have` keeps old upload-pack ACK behavior:
        //    check_commit_exist returns false (not ACKed) and live incremental_pack still succeeds without error.
        assert!(
            !repo.check_commit_exist(&missing_cursor).await,
            "unknown client have must not be ACKed"
        );
        assert!(
            repo.check_commit_exist(&c1.id.to_string()).await,
            "known client have is ACKed"
        );
        let mut live = repo
            .incremental_pack(vec![c2.id.to_string()], vec![missing_cursor])
            .await
            .expect("live incremental_pack with unknown client have succeeds");
        let mut live_pack = Vec::new();
        while let Some(chunk) = live.next().await {
            live_pack.extend_from_slice(&chunk);
        }
        assert!(live_pack.starts_with(b"PACK"));
        assert_eq!(u32::from_be_bytes(live_pack[8..12].try_into().unwrap()), 6);
    }
}
