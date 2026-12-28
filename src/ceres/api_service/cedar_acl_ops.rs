//! Transactional management of the root Cedar ACL.
use std::{collections::HashSet, str::FromStr, sync::Arc};

use cedar_policy::{EntityId, EntityTypeName, EntityUid};
use git_internal::{
    hash::ObjectHash,
    internal::object::{
        blob::Blob,
        commit::Commit,
        signature::{Signature, SignatureType},
    },
};
use sea_orm::TransactionTrait;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use thiserror::Error;
use utoipa::ToSchema;

use crate::{
    ceres::api_service::mono_api_service::{MonoApiService, MonoServiceLogic},
    common::errors::MegaError,
    contract::policy::{
        builder::{BuilderError, build_from_json, validate_cedar_acl_candidate},
        notify::{authz_blob_id, replay_authz_outbox_best_effort},
        resource::canonicalize_request_path,
        util::SaturnEUid,
    },
    jupiter::{
        storage::{base_storage::StorageConnector, push_queue_storage::PushQueueStorage},
        utils::converter::tree_from_mega_model_with_kind,
    },
};

#[derive(Debug, Clone, Serialize, Deserialize, ToSchema)]
pub struct CedarUser {
    pub username: String,
    pub groups: Vec<String>,
}
#[derive(Debug, Clone, Serialize, Deserialize, ToSchema)]
pub struct CedarGroup {
    pub name: String,
    pub parents: Vec<String>,
}
#[derive(Debug, Clone, Serialize, Deserialize, ToSchema)]
pub struct CedarRepo {
    pub path: String,
    pub is_private: bool,
    pub admins: String,
    pub maintainers: String,
    pub readers: String,
}
#[derive(Debug, Clone, Serialize, Deserialize, ToSchema)]
pub struct CedarAclSnapshotResponse {
    pub revision: String,
    pub enforcement: String,
    pub dirty: bool,
    pub root_admins: Vec<String>,
    pub users: Vec<CedarUser>,
    pub user_groups: Vec<CedarGroup>,
    pub repos: Vec<CedarRepo>,
}
#[derive(Debug, Deserialize, ToSchema)]
pub struct ReplaceAcl {
    pub expected_revision: Option<String>,
    pub users: Vec<CedarUser>,
    pub user_groups: Vec<CedarGroup>,
    pub repos: Vec<CedarRepo>,
    pub commit_message: Option<String>,
}
#[derive(Debug, Deserialize, ToSchema)]
pub struct RootAdminRequest {
    pub username: String,
    pub expected_revision: Option<String>,
}
#[derive(Debug, Deserialize, ToSchema)]
pub struct GroupRequest {
    pub parents: Vec<String>,
    pub members: Vec<String>,
    pub expected_revision: Option<String>,
}
#[derive(Debug, Deserialize, ToSchema)]
pub struct RepoRequest {
    pub path: String,
    pub is_private: bool,
    pub admins: String,
    pub maintainers: String,
    pub readers: String,
    pub expected_revision: Option<String>,
}
#[derive(Debug, Default, Deserialize, ToSchema)]
pub struct DeleteRequest {
    pub path: Option<String>,
    pub expected_revision: Option<String>,
}

pub enum AclMutation {
    Replace(ReplaceAcl),
    AddAdmin(RootAdminRequest),
    RemoveAdmin(String),
    PutGroup(String, GroupRequest),
    DeleteGroup(String),
    PutRepo(RepoRequest),
    DeleteRepo(String),
}
#[derive(Debug, Error)]
pub enum AclError {
    #[error("{0}")]
    BadRequest(String),
    #[error("{0}")]
    Conflict(String),
    #[error("administrator access required")]
    Forbidden,
    #[error("{0}")]
    NotFound(String),
    #[error("{0}")]
    Internal(String),
}
impl From<MegaError> for AclError {
    fn from(e: MegaError) -> Self {
        Self::Internal(e.to_string())
    }
}

fn uid(kind: &str, input: &str) -> Result<String, AclError> {
    let input = input.trim();
    let raw = if input.starts_with("User::\"")
        || input.starts_with("UserGroup::\"")
        || input.starts_with("Repository::\"")
    {
        let parsed = SaturnEUid::from_str(input)
            .map_err(|_| AclError::BadRequest("invalid entity name".into()))?;
        if parsed.type_name().to_string() != kind {
            return Err(AclError::BadRequest("incorrect entity type".into()));
        }
        let id: &str = parsed.id().as_ref();
        id.to_owned()
    } else {
        input.to_owned()
    };
    if raw.is_empty()
        || raw.chars().any(char::is_control)
        || (kind == "User" && raw == "__anonymous__")
    {
        return Err(AclError::BadRequest("invalid entity name".into()));
    }
    let raw = if kind == "Repository" {
        canonicalize_request_path(&raw).map_err(|e| AclError::BadRequest(e.to_string()))?
    } else {
        raw
    };
    let entity_type =
        EntityTypeName::from_str(kind).map_err(|e| AclError::Internal(e.to_string()))?;
    Ok(EntityUid::from_type_name_and_id(entity_type, EntityId::new(raw)).to_string())
}
fn clean(kind: &str, value: &str) -> Result<String, AclError> {
    let parsed = SaturnEUid::from_str(value).map_err(|e| AclError::Internal(e.to_string()))?;
    if parsed.type_name().to_string() != kind {
        return Err(AclError::Internal("invalid entity type in ACL".into()));
    }
    let id: &str = parsed.id().as_ref();
    Ok(id.to_owned())
}
fn section<'a>(value: &'a Value, name: &str) -> Result<&'a Map<String, Value>, AclError> {
    value
        .get(name)
        .and_then(Value::as_object)
        .ok_or_else(|| AclError::BadRequest(format!("missing {name} section")))
}
fn section_mut<'a>(
    value: &'a mut Value,
    name: &str,
) -> Result<&'a mut Map<String, Value>, AclError> {
    value
        .get_mut(name)
        .and_then(Value::as_object_mut)
        .ok_or_else(|| AclError::BadRequest(format!("missing {name} section")))
}
fn parent_names(value: &Value) -> Result<Vec<String>, AclError> {
    let mut result = value
        .get("parents")
        .and_then(Value::as_array)
        .ok_or_else(|| AclError::BadRequest("invalid parents".into()))?
        .iter()
        .map(|p| {
            clean(
                "UserGroup",
                p.as_str()
                    .ok_or_else(|| AclError::BadRequest("invalid parent".into()))?,
            )
        })
        .collect::<Result<Vec<_>, _>>()?;
    result.sort();
    result.dedup();
    Ok(result)
}
fn expected(mutation: &AclMutation) -> Option<&str> {
    match mutation {
        AclMutation::Replace(v) => v.expected_revision.as_deref(),
        AclMutation::AddAdmin(v) => v.expected_revision.as_deref(),
        AclMutation::PutGroup(_, v) => v.expected_revision.as_deref(),
        AclMutation::PutRepo(v) => v.expected_revision.as_deref(),
        _ => None,
    }
}
fn group_refs(repo: &CedarRepo) -> Result<[String; 3], AclError> {
    Ok([
        uid("UserGroup", &repo.admins)?,
        uid("UserGroup", &repo.maintainers)?,
        uid("UserGroup", &repo.readers)?,
    ])
}
fn upsert_repo(value: &mut Value, repo: CedarRepo) -> Result<(), AclError> {
    let id = uid("Repository", &repo.path)?;
    let refs = group_refs(&repo)?;
    let groups = section(value, "user_groups")?;
    if refs.iter().any(|group| !groups.contains_key(group)) {
        return Err(AclError::BadRequest(
            "repository references an unknown group".into(),
        ));
    }
    let repos = section_mut(value, "repos")?;
    let parents = repos
        .get(&id)
        .and_then(|r| r.get("parents"))
        .cloned()
        .unwrap_or_else(|| json!([]));
    repos.insert(id.clone(), json!({"euid":id,"is_private":repo.is_private,"admins":refs[0],"maintainers":refs[1],"readers":refs[2],"parents":parents}));
    Ok(())
}
fn inherits_root_admin(start: &str, target: &str, groups: &Map<String, Value>) -> bool {
    let mut seen = HashSet::new();
    let mut pending = vec![start.to_owned()];
    while let Some(group) = pending.pop() {
        if group == target {
            return true;
        }
        if seen.insert(group.clone())
            && let Some(parents) = groups
                .get(&group)
                .and_then(|g| g.get("parents"))
                .and_then(Value::as_array)
        {
            pending.extend(parents.iter().filter_map(|p| p.as_str().map(str::to_owned)));
        }
    }
    false
}

fn apply(value: &mut Value, mutation: AclMutation) -> Result<Option<String>, AclError> {
    match mutation {
        AclMutation::Replace(req) => {
            let mut groups = Map::new();
            for group in req.user_groups {
                let id = uid("UserGroup", &group.name)?;
                let parents = group
                    .parents
                    .iter()
                    .map(|p| uid("UserGroup", p))
                    .collect::<Result<Vec<_>, _>>()?;
                if groups
                    .insert(id.clone(), json!({"euid":id,"parents":parents}))
                    .is_some()
                {
                    return Err(AclError::BadRequest("duplicate group".into()));
                }
            }
            let mut users = Map::new();
            for user in req.users {
                let id = uid("User", &user.username)?;
                let parents = user
                    .groups
                    .iter()
                    .map(|p| uid("UserGroup", p))
                    .collect::<Result<Vec<_>, _>>()?;
                if users
                    .insert(id.clone(), json!({"euid":id,"parents":parents}))
                    .is_some()
                {
                    return Err(AclError::BadRequest("duplicate user".into()));
                }
            }
            *section_mut(value, "user_groups")? = groups;
            *section_mut(value, "users")? = users;
            let old_repos = section(value, "repos")?.clone();
            *section_mut(value, "repos")? = Map::new();
            for repo in req.repos {
                let id = uid("Repository", &repo.path)?;
                if section(value, "repos")?.contains_key(&id) {
                    return Err(AclError::BadRequest("duplicate repository".into()));
                }
                upsert_repo(value, repo)?;
                if let Some(parents) = old_repos.get(&id).and_then(|r| r.get("parents")) {
                    section_mut(value, "repos")?
                        .get_mut(&id)
                        .and_then(Value::as_object_mut)
                        .ok_or_else(|| AclError::Internal("repo missing".into()))?
                        .insert("parents".into(), parents.clone());
                }
            }
            Ok(req.commit_message)
        }
        AclMutation::AddAdmin(req) => {
            let group = section(value, "repos")?
                .get("Repository::\"/\"")
                .and_then(|r| r.get("admins"))
                .and_then(Value::as_str)
                .ok_or_else(|| AclError::Conflict("root repository missing".into()))?
                .to_owned();
            let id = uid("User", &req.username)?;
            let users = section_mut(value, "users")?;
            let user = users
                .entry(id.clone())
                .or_insert_with(|| json!({"euid":id,"parents":[]}));
            let parents = user
                .get_mut("parents")
                .and_then(Value::as_array_mut)
                .ok_or_else(|| AclError::BadRequest("invalid user parents".into()))?;
            if !parents.iter().any(|p| p.as_str() == Some(&group)) {
                parents.push(group.into());
            }
            Ok(None)
        }
        AclMutation::RemoveAdmin(name) => {
            let group = section(value, "repos")?
                .get("Repository::\"/\"")
                .and_then(|r| r.get("admins"))
                .and_then(Value::as_str)
                .ok_or_else(|| AclError::Conflict("root repository missing".into()))?
                .to_owned();
            let groups = section(value, "user_groups")?.clone();
            let id = uid("User", &name)?;
            let user = section_mut(value, "users")?
                .get_mut(&id)
                .ok_or_else(|| AclError::NotFound("user not found".into()))?;
            let parents = user
                .get_mut("parents")
                .and_then(Value::as_array_mut)
                .ok_or_else(|| AclError::BadRequest("invalid user parents".into()))?;
            parents.retain(|p| {
                p.as_str()
                    .is_none_or(|p| !inherits_root_admin(p, &group, &groups))
            });
            Ok(None)
        }
        AclMutation::PutGroup(name, req) => {
            let group = uid("UserGroup", &name)?;
            let parents = req
                .parents
                .iter()
                .map(|p| uid("UserGroup", p))
                .collect::<Result<Vec<_>, _>>()?;
            let members = req
                .members
                .iter()
                .map(|u| uid("User", u))
                .collect::<Result<HashSet<_>, _>>()?;
            section_mut(value, "user_groups")?
                .insert(group.clone(), json!({"euid":group,"parents":parents}));
            let users = section_mut(value, "users")?;
            for (id, user) in users.iter_mut() {
                let parents = user
                    .get_mut("parents")
                    .and_then(Value::as_array_mut)
                    .ok_or_else(|| AclError::BadRequest("invalid user parents".into()))?;
                parents.retain(|p| p.as_str() != Some(&group));
                if members.contains(id) {
                    parents.push(group.clone().into());
                }
            }
            for id in members {
                users
                    .entry(id.clone())
                    .or_insert_with(|| json!({"euid":id,"parents":[group.clone()]}));
            }
            Ok(None)
        }
        AclMutation::DeleteGroup(name) => {
            let group = uid("UserGroup", &name)?;
            for repo in section(value, "repos")?.values() {
                if ["admins", "maintainers", "readers"]
                    .iter()
                    .any(|k| repo.get(k).and_then(Value::as_str) == Some(&group))
                {
                    return Err(AclError::Conflict(
                        "group is referenced by a repository".into(),
                    ));
                }
            }
            for (id, g) in section(value, "user_groups")? {
                if id != &group
                    && g.get("parents")
                        .and_then(Value::as_array)
                        .is_some_and(|p| p.iter().any(|p| p.as_str() == Some(&group)))
                {
                    return Err(AclError::Conflict(
                        "group is referenced by another group".into(),
                    ));
                }
            }
            if section_mut(value, "user_groups")?.remove(&group).is_none() {
                return Err(AclError::NotFound("group not found".into()));
            }
            for user in section_mut(value, "users")?.values_mut() {
                if let Some(parents) = user.get_mut("parents").and_then(Value::as_array_mut) {
                    parents.retain(|p| p.as_str() != Some(&group));
                }
            }
            Ok(None)
        }
        AclMutation::PutRepo(req) => {
            upsert_repo(
                value,
                CedarRepo {
                    path: req.path,
                    is_private: req.is_private,
                    admins: req.admins,
                    maintainers: req.maintainers,
                    readers: req.readers,
                },
            )?;
            Ok(None)
        }
        AclMutation::DeleteRepo(path) => {
            let id = uid("Repository", &path)?;
            if id == "Repository::\"/\"" {
                return Err(AclError::Conflict(
                    "cannot delete the root repository".into(),
                ));
            }
            if section_mut(value, "repos")?.remove(&id).is_none() {
                return Err(AclError::NotFound("repository not found".into()));
            }
            Ok(None)
        }
    }
}
fn validate_identities(value: &Value) -> Result<(), AclError> {
    for name in ["users", "user_groups", "repos"] {
        for (id, entity) in section(value, name)? {
            if entity.get("euid").and_then(Value::as_str) != Some(id.as_str()) {
                return Err(AclError::BadRequest(format!(
                    "{name} key does not match entity ID"
                )));
            }
        }
    }
    Ok(())
}

fn response(
    value: &Value,
    revision: String,
    enforcement: String,
    dirty: bool,
) -> Result<CedarAclSnapshotResponse, AclError> {
    validate_identities(value)?;
    let json = serde_json::to_string(value).map_err(|e| AclError::Internal(e.to_string()))?;
    let snapshot = build_from_json(&json).map_err(|e| AclError::Internal(e.to_string()))?;
    let mut users = section(value, "users")?
        .iter()
        .map(|(id, u)| {
            Ok(CedarUser {
                username: clean("User", id)?,
                groups: parent_names(u)?,
            })
        })
        .collect::<Result<Vec<_>, AclError>>()?;
    users.sort_by(|a, b| a.username.cmp(&b.username));
    let mut groups = section(value, "user_groups")?
        .iter()
        .map(|(id, g)| {
            Ok(CedarGroup {
                name: clean("UserGroup", id)?,
                parents: parent_names(g)?,
            })
        })
        .collect::<Result<Vec<_>, AclError>>()?;
    groups.sort_by(|a, b| a.name.cmp(&b.name));
    let mut repos = Vec::new();
    for (id, r) in section(value, "repos")? {
        let field = |key: &str| -> Result<String, AclError> {
            clean(
                "UserGroup",
                r.get(key)
                    .and_then(Value::as_str)
                    .ok_or_else(|| AclError::Internal(format!("invalid {key}")))?,
            )
        };
        repos.push(CedarRepo {
            path: clean("Repository", id)?,
            is_private: r
                .get("is_private")
                .and_then(Value::as_bool)
                .ok_or_else(|| AclError::Internal("invalid privacy".into()))?,
            admins: field("admins")?,
            maintainers: field("maintainers")?,
            readers: field("readers")?,
        });
    }
    repos.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(CedarAclSnapshotResponse {
        revision,
        enforcement,
        dirty,
        root_admins: snapshot.effective_root_admins(),
        users,
        user_groups: groups,
        repos,
    })
}
impl MonoApiService {
    pub async fn read_cedar_acl(&self) -> Result<CedarAclSnapshotResponse, AclError> {
        let storage = &self.storage;
        let mono = storage.mono_storage();
        let root = mono
            .get_main_ref("/")
            .await?
            .ok_or_else(|| AclError::Internal("root ref missing".into()))?;
        let model = mono
            .get_tree_by_hash(&root.ref_tree_hash)
            .await?
            .ok_or_else(|| AclError::Internal("root tree missing".into()))?;
        let tree =
            tree_from_mega_model_with_kind(model, storage.config().monorepo.object_hash_kind()?)?;
        let blob =
            authz_blob_id(&tree).ok_or_else(|| AclError::Internal("root ACL missing".into()))?;
        let bytes = storage.git_service.get_object_as_bytes(&blob).await?;
        let value: Value =
            serde_json::from_slice(&bytes).map_err(|e| AclError::Internal(e.to_string()))?;
        response(
            &value,
            root.ref_commit_hash,
            storage.config().cedar.enforcement.clone(),
            storage.entity_store().is_dirty(),
        )
    }
    pub async fn mutate_cedar_acl(
        &self,
        actor: &str,
        expected_revision: Option<&str>,
        mutation: AclMutation,
    ) -> Result<CedarAclSnapshotResponse, AclError> {
        self.mutate_cedar_acl_with_maintenance(actor, expected_revision, mutation, None)
            .await
    }

    pub async fn mutate_cedar_acl_with_maintenance(
        &self,
        actor: &str,
        expected_revision: Option<&str>,
        mutation: AclMutation,
        maintenance_epoch: Option<u64>,
    ) -> Result<CedarAclSnapshotResponse, AclError> {
        let storage = &self.storage;
        let mono = storage.mono_storage();
        let publication_enabled = storage.config().mst2.publication_enabled;
        let maintenance_epoch = if publication_enabled {
            let epoch = maintenance_epoch.ok_or_else(|| AclError::Conflict(
                "MST2_ADMIN_BYPASS_BLOCKED: mutate_cedar_acl cannot mutate root while mst2.publication_enabled is true without explicit maintenance epoch".into(),
            ))?;
            Some(
                i64::try_from(epoch)
                    .ok()
                    .filter(|epoch| *epoch > 0)
                    .ok_or_else(|| AclError::Conflict("invalid maintenance epoch".into()))?,
            )
        } else {
            None
        };
        let txn = mono
            .get_connection()
            .begin()
            .await
            .map_err(|e| AclError::Internal(e.to_string()))?;
        PushQueueStorage::acquire_mono_write_lock(&txn).await?;
        let root = mono
            .get_main_ref_in_txn("/", &txn)
            .await?
            .ok_or_else(|| AclError::Internal("root ref missing".into()))?;
        let kind = storage.config().monorepo.object_hash_kind()?;
        let model = mono
            .get_tree_by_hash_in_txn(&root.ref_tree_hash, &txn)
            .await?
            .ok_or_else(|| AclError::Internal("root tree missing".into()))?;
        let tree = tree_from_mega_model_with_kind(model, kind)?;
        let old_blob =
            authz_blob_id(&tree).ok_or_else(|| AclError::Internal("root ACL missing".into()))?;
        let bytes = storage.git_service.get_object_as_bytes(&old_blob).await?;
        let source = std::str::from_utf8(&bytes).map_err(|e| AclError::Internal(e.to_string()))?;
        let current = build_from_json(source).map_err(|e| AclError::Internal(e.to_string()))?;
        if !current
            .is_root_admin(actor)
            .map_err(|e| AclError::Internal(e.to_string()))?
        {
            return Err(AclError::Forbidden);
        }
        if expected_revision
            .or_else(|| expected(&mutation))
            .is_some_and(|rev| rev != root.ref_commit_hash)
        {
            return Err(AclError::Conflict("ACL revision has changed".into()));
        }
        let mut value: Value =
            serde_json::from_str(source).map_err(|e| AclError::Internal(e.to_string()))?;
        validate_identities(&value)?;
        let message = apply(&mut value, mutation)?.unwrap_or_else(|| "Update Cedar ACL".to_owned());
        if message.trim().is_empty() || message.chars().any(|c| c == '\0' || c == '\r') {
            return Err(AclError::BadRequest("invalid commit message".into()));
        }
        let json =
            serde_json::to_string_pretty(&value).map_err(|e| AclError::Internal(e.to_string()))?;
        validate_cedar_acl_candidate(json.as_bytes()).map_err(|e| match e {
            BuilderError::NoRootAdmin | BuilderError::MissingRootRepository => {
                AclError::Conflict(e.to_string())
            }
            _ => AclError::BadRequest(e.to_string()),
        })?;
        let blob = Blob::from_content_with_kind(kind, &json)
            .map_err(|e| AclError::Internal(e.to_string()))?;
        let tree = MonoServiceLogic::update_tree_hash(Arc::new(tree), ".mega_cedar.json", blob.id)
            .map_err(|e| AclError::Internal(e.to_string()))?;
        if actor.is_empty()
            || actor
                .chars()
                .any(|c| c.is_control() || matches!(c, '<' | '>' | '\n' | '\r'))
        {
            return Err(AclError::BadRequest("invalid actor name".into()));
        }
        let parent = ObjectHash::from_hex_for_kind(kind, &root.ref_commit_hash)
            .map_err(|e| AclError::Internal(e.to_string()))?;
        let author = Signature::new(SignatureType::Author, actor.to_owned(), String::new());
        let committer = Signature::new(SignatureType::Committer, actor.to_owned(), String::new());
        let commit =
            Commit::new_with_kind(kind, author, committer, tree.id, vec![parent], &message)
                .map_err(|e| AclError::Internal(e.to_string()))?;
        let revision = commit.id.to_string();
        let new_tree_id = tree.id.to_string();
        let prepared_pub = if let Some(epoch_i64) = maintenance_epoch {
            let old_root = crate::jupiter::storage::native_publication_storage::NativeRoot {
                commit: root.ref_commit_hash.clone(),
                tree: root.ref_tree_hash.clone(),
            };
            let new_root = crate::jupiter::storage::native_publication_storage::NativeRoot {
                commit: revision.clone(),
                tree: new_tree_id,
            };
            let op_id = format!(
                "mst2:maintenance:cedar-acl:{actor}:{}:{}",
                old_root.commit, revision
            );
            Some(
                mono.begin_maintenance_root_mutation_in_txn(
                    &txn,
                    &op_id,
                    &old_root,
                    &new_root,
                    storage.config().mst2.instance_uuid.as_deref(),
                    epoch_i64,
                )
                .await
                .map_err(|e| AclError::Conflict(e.to_string()))?,
            )
        } else {
            None
        };
        storage
            .mono_service
            .save_blobs_with_txn(&revision, vec![blob], Some(&txn))
            .await?;
        mono.attach_to_monorepo_parent_in_txn(
            &txn,
            root.id,
            &root.ref_commit_hash,
            &root.ref_tree_hash,
            commit,
            vec![tree],
        )
        .await?;
        if let Some(prepared) = prepared_pub {
            mono.finish_maintenance_root_mutation_in_txn(&txn, prepared)
                .await
                .map_err(|e| AclError::Conflict(e.to_string()))?;
        }
        PushQueueStorage::insert_authz_outbox(&txn, None, true).await?;
        txn.commit()
            .await
            .map_err(|e| AclError::Internal(e.to_string()))?;
        storage.entity_store().mark_dirty();
        replay_authz_outbox_best_effort(storage).await;
        self.invalidate_admin_cache().await;
        response(
            &value,
            revision,
            storage.config().cedar.enforcement.clone(),
            storage.entity_store().is_dirty(),
        )
    }
}
