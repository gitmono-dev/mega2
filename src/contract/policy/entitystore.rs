use std::{
    collections::{HashMap, HashSet},
    str::FromStr,
    sync::{Arc, RwLock},
};

use cedar_policy::{Entities, EntityTypeName, EntityUid, Schema};
use serde::{Deserialize, Deserializer, Serialize, Serializer, de::Error as DeError};
use serde_json::{json, to_string_pretty};

use crate::{
    common::errors::SaturnContextError,
    contract::policy::{
        builder::{BuilderError, EntitySnapshot, build_from_json, validate_repo_config_id},
        objects::{ChangeList, Issue, Repo, User, UserGroup},
        util::SaturnEUid,
    },
};

const LEGACY_MR_TYPE: &str = "MergeRequest";
const CHANGELIST_TYPE: &str = "ChangeList";

/// An in-memory store for entities used in Cedar policies.
///
/// Internal state is shared behind `Arc<RwLock<Inner>>`; `clone` shares the
/// same state (no deep copy). `new()` semantics and all existing construction
/// points are unchanged (UN-12).
#[derive(Debug, Default)]
pub struct EntityStore {
    inner: Arc<RwLock<Inner>>,
}

#[derive(Debug, Default, Serialize)]
struct Inner {
    users: HashMap<SaturnEUid, User>,
    repos: HashMap<SaturnEUid, Repo>,
    #[serde(skip)]
    canonical_repo_paths: HashMap<String, SaturnEUid>,
    changelists: HashMap<SaturnEUid, ChangeList>,
    issues: HashMap<SaturnEUid, Issue>,
    user_groups: HashMap<SaturnEUid, UserGroup>,
}

fn build_canonical_repo_index(repos: &HashMap<SaturnEUid, Repo>) -> HashMap<String, SaturnEUid> {
    let mut index = HashMap::new();
    for euid in repos.keys() {
        let id: &str = euid.id().as_ref();
        if id.starts_with('/') && validate_repo_config_id(id).is_ok() {
            index.insert(id.to_owned(), euid.clone());
        }
    }
    index
}

/// Distinguish an omitted field (`None`) from an explicit JSON `null`
/// (`Some(Value::Null)`), so `null` is rejected as an invalid section rather
/// than treated as absent.
fn deserialize_present<'de, D>(deserializer: D) -> Result<Option<serde_json::Value>, D::Error>
where
    D: Deserializer<'de>,
{
    serde_json::Value::deserialize(deserializer).map(Some)
}

#[derive(Deserialize)]
struct RawInner {
    users: HashMap<SaturnEUid, User>,
    repos: HashMap<SaturnEUid, Repo>,
    #[serde(default, deserialize_with = "deserialize_present")]
    changelists: Option<serde_json::Value>,
    #[serde(default, deserialize_with = "deserialize_present")]
    merge_requests: Option<serde_json::Value>,
    issues: HashMap<SaturnEUid, Issue>,
    user_groups: HashMap<SaturnEUid, UserGroup>,
}

fn is_legacy_mr_uid(s: &str) -> bool {
    s.parse::<SaturnEUid>()
        .is_ok_and(|uid| uid.type_name().to_string() == LEGACY_MR_TYPE)
        || s.starts_with("MergeRequest::")
}

fn normalize_legacy_mr_uid(uid: SaturnEUid) -> Result<SaturnEUid, String> {
    if uid.type_name().to_string() != LEGACY_MR_TYPE {
        return Ok(uid);
    }
    let cl_type = EntityTypeName::from_str(CHANGELIST_TYPE)
        .map_err(|e| format!("failed to build ChangeList entity type: {e}"))?;
    Ok(EntityUid::from_type_name_and_id(cl_type, uid.id().clone()).into())
}

fn rewrite_legacy_mr_uid(s: &str) -> Result<String, String> {
    let Ok(uid) = s.parse::<SaturnEUid>() else {
        return Ok(s.to_owned());
    };
    Ok(normalize_legacy_mr_uid(uid)?.to_string())
}

fn value_contains_legacy_mr_uid(value: &serde_json::Value) -> bool {
    match value {
        serde_json::Value::String(s) => is_legacy_mr_uid(s),
        serde_json::Value::Array(items) => items.iter().any(value_contains_legacy_mr_uid),
        serde_json::Value::Object(map) => map
            .iter()
            .any(|(k, v)| is_legacy_mr_uid(k) || value_contains_legacy_mr_uid(v)),
        _ => false,
    }
}

fn rewrite_legacy_changelist_section<E: DeError>(
    value: serde_json::Value,
) -> Result<HashMap<SaturnEUid, ChangeList>, E> {
    let serde_json::Value::Object(map) = value else {
        return Err(E::custom(
            "changelists/merge_requests section must be a JSON object",
        ));
    };
    let mut result = HashMap::with_capacity(map.len());
    for (key, mut entry) in map {
        let parsed_key: SaturnEUid = key.parse().map_err(E::custom)?;
        let normalized_key = normalize_legacy_mr_uid(parsed_key).map_err(E::custom)?;
        if result.contains_key(&normalized_key) {
            return Err(E::custom(
                "duplicate entity UID after normalizing legacy MergeRequest:: prefix",
            ));
        }
        if let serde_json::Value::Object(ref mut obj) = entry {
            if let Some(serde_json::Value::String(euid)) = obj.get_mut("euid") {
                *euid = rewrite_legacy_mr_uid(euid).map_err(E::custom)?;
            }
            // Rewrite `repo` uniformly; Cedar schema validation still requires `Repository`.
            if let Some(serde_json::Value::String(repo)) = obj.get_mut("repo") {
                *repo = rewrite_legacy_mr_uid(repo).map_err(E::custom)?;
            }
            if let Some(serde_json::Value::Array(parents)) = obj.get_mut("parents") {
                for parent in parents {
                    if let serde_json::Value::String(p) = parent {
                        *p = rewrite_legacy_mr_uid(p).map_err(E::custom)?;
                    }
                }
            }
        }
        let changelist: ChangeList = serde_json::from_value(entry).map_err(E::custom)?;
        result.insert(normalized_key, changelist);
    }
    Ok(result)
}

fn parse_changelists_only_section<E: DeError>(
    value: serde_json::Value,
) -> Result<HashMap<SaturnEUid, ChangeList>, E> {
    let serde_json::Value::Object(map) = value else {
        return Err(E::custom("changelists section must be a JSON object"));
    };
    if map
        .iter()
        .any(|(k, v)| is_legacy_mr_uid(k) || value_contains_legacy_mr_uid(v))
    {
        return Err(E::custom(
            "changelists section must not contain legacy MergeRequest:: entity UIDs",
        ));
    }
    let mut result = HashMap::with_capacity(map.len());
    for (key, entry) in map {
        let parsed_key: SaturnEUid = key.parse().map_err(E::custom)?;
        if result.contains_key(&parsed_key) {
            return Err(E::custom("duplicate entity UID in changelists section"));
        }
        let changelist: ChangeList = serde_json::from_value(entry).map_err(E::custom)?;
        result.insert(parsed_key, changelist);
    }
    Ok(result)
}

impl<'de> Deserialize<'de> for Inner {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let raw = RawInner::deserialize(deserializer)?;
        let changelists = match (raw.changelists, raw.merge_requests) {
            (Some(cl), Some(mr)) => {
                if cl != mr {
                    return Err(D::Error::custom(
                        "conflicting `changelists` and `merge_requests` sections",
                    ));
                }
                rewrite_legacy_changelist_section(cl)?
            }
            (None, Some(mr)) => rewrite_legacy_changelist_section(mr)?,
            (Some(cl), None) => parse_changelists_only_section(cl)?,
            (None, None) => return Err(D::Error::missing_field("changelists")),
        };

        let canonical_repo_paths = build_canonical_repo_index(&raw.repos);
        Ok(Self {
            users: raw.users,
            repos: raw.repos,
            canonical_repo_paths,
            changelists,
            issues: raw.issues,
            user_groups: raw.user_groups,
        })
    }
}

impl Clone for EntityStore {
    fn clone(&self) -> Self {
        Self {
            inner: Arc::clone(&self.inner),
        }
    }
}

impl<'de> Deserialize<'de> for EntityStore {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let inner = Inner::deserialize(deserializer)?;
        Ok(Self {
            inner: Arc::new(RwLock::new(inner)),
        })
    }
}

impl Serialize for EntityStore {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        let inner = self.inner.read().unwrap();
        inner.serialize(serializer)
    }
}

impl EntityStore {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(RwLock::new(Inner::default())),
        }
    }

    pub fn as_entities(&self, schema: &Schema) -> Result<Entities, SaturnContextError> {
        let inner = self.inner.read().unwrap();
        let users = inner.users.values().map(|user| user.clone().into());
        let repos = inner.repos.values().map(|repo| repo.clone().into());
        let changelists = inner.changelists.values().map(|cl| cl.clone().into());
        let issues = inner.issues.values().map(|issue| issue.clone().into());
        let user_groups = inner.user_groups.values().map(|group| group.clone().into());
        let all = users
            .chain(repos)
            .chain(user_groups)
            .chain(changelists)
            .chain(issues);
        Entities::from_entities(all, Some(schema))
            .map_err(|e| SaturnContextError::Entities(e.to_string()))
    }

    pub fn merge(&mut self, other: EntityStore) {
        if Arc::ptr_eq(&self.inner, &other.inner) {
            return;
        }
        let mut self_inner = self.inner.write().unwrap();
        let other_inner = other.inner.read().unwrap();
        self_inner.users.extend(other_inner.users.clone());
        self_inner.repos.extend(other_inner.repos.clone());
        self_inner
            .canonical_repo_paths
            .extend(other_inner.canonical_repo_paths.clone());
        self_inner
            .changelists
            .extend(other_inner.changelists.clone());
        self_inner.issues.extend(other_inner.issues.clone());
        self_inner
            .user_groups
            .extend(other_inner.user_groups.clone());
    }

    /// Whether the store contains a repository with the given entity UID.
    pub fn contains_repository(&self, euid: &SaturnEUid) -> bool {
        let inner = self.inner.read().unwrap();
        inner.repos.contains_key(euid)
    }

    /// Look up a canonical `/`-prefixed repository entity UID in the path
    /// resolution index (ADR-CPS-01). Legacy non-`/` repository keys are
    /// intentionally absent from this index.
    pub fn lookup_canonical_repo(&self, canonical_path: &str) -> Option<SaturnEUid> {
        let Ok(inner) = self.inner.read() else {
            return None;
        };
        inner.canonical_repo_paths.get(canonical_path).cloned()
    }

    /// Return the set of canonical `/`-prefixed repository paths indexed for
    /// path-scoped resolution. Legacy non-`/` repository keys are skipped.
    pub fn canonical_repo_paths(&self) -> HashSet<String> {
        let Ok(inner) = self.inner.read() else {
            return HashSet::new();
        };
        inner.canonical_repo_paths.keys().cloned().collect()
    }

    pub fn is_empty(&self) -> bool {
        let inner = self.inner.read().unwrap();
        inner.users.is_empty()
            && inner.repos.is_empty()
            && inner.changelists.is_empty()
            && inner.issues.is_empty()
            && inner.user_groups.is_empty()
    }

    pub fn usernames(&self) -> Vec<String> {
        let Ok(inner) = self.inner.read() else {
            return Vec::new();
        };
        inner
            .users
            .values()
            .map(|user| {
                let id: &str = user.euid().id().as_ref();
                id.to_owned()
            })
            .collect()
    }

    pub fn extract_admin_usernames(&self) -> HashSet<String> {
        const ADMIN_GROUP: &str = "UserGroup::\"admin\"";

        let inner = self.inner.read().unwrap();
        let mut admins = HashSet::new();
        for user in inner.users.values() {
            let is_admin = user.parents().iter().any(|p| p.to_string() == ADMIN_GROUP);
            if is_admin {
                let username: &str = user.euid().id().as_ref();
                admins.insert(username.to_string());
            }
        }
        admins
    }
}

/// Path of the in-repo authorization data source (ADR-UN-02).
pub const MEGA_CEDAR_PATH: &str = "/.mega_cedar.json";

/// Runtime holder for the shared authorization snapshot (UN-15): build-then-swap
/// under a write lock, consistent read view, dirty flag on rebuild failure, and
/// idempotent first build.
pub struct SharedEntityStore {
    inner: RwLock<SharedInner>,
}

#[derive(Default)]
struct SharedInner {
    snapshot: Option<Arc<EntitySnapshot>>,
    dirty: bool,
    /// Process-local copy of `queue_control.published_version` after a
    /// successful publish or catch-up rebuild (TP-22).
    published_version: i64,
}

impl Default for SharedEntityStore {
    fn default() -> Self {
        Self::new()
    }
}

impl SharedEntityStore {
    pub fn new() -> Self {
        Self {
            inner: RwLock::new(SharedInner::default()),
        }
    }

    /// Idempotent first build: if a snapshot already exists, no-op.
    pub fn ensure(&self, json: &str) -> Result<(), BuilderError> {
        if self.inner.read().unwrap().snapshot.is_some() {
            return Ok(());
        }
        self.swap(json)
    }

    /// Build-then-swap: build a new snapshot; on success replace under a write
    /// lock; on failure keep the old snapshot, set dirty, and log
    /// `event=authz_rebuild_failed`.
    pub fn swap(&self, json: &str) -> Result<(), BuilderError> {
        self.swap_inner(json, None)
    }

    /// Like [`Self::swap`], then record the CAS-won `published_version`.
    pub fn swap_at_version(&self, json: &str, version: i64) -> Result<(), BuilderError> {
        self.swap_inner(json, Some(version))
    }

    /// Unversioned content refresh whose watermark check and install share the
    /// write lock. Returns `false` when `published_version` moved off
    /// `expected` (a versioned publish won); the caller must reload rather than
    /// clobber the newer snapshot.
    pub fn swap_if_watermark_eq(&self, json: &str, expected: i64) -> Result<bool, BuilderError> {
        let new_snapshot = match build_from_json(json) {
            Ok(snapshot) => snapshot,
            Err(error) => {
                self.fail_rebuild(&error);
                return Err(error);
            }
        };
        let mut inner = self.inner.write().unwrap();
        if inner.published_version != expected {
            tracing::info!(
                event = "authz_dirty_refresh_skipped",
                expected,
                local_version = inner.published_version,
                "dirty authz refresh skipped; a versioned publish advanced the watermark"
            );
            return Ok(false);
        }
        inner.snapshot = Some(Arc::new(new_snapshot));
        inner.dirty = false;
        Ok(true)
    }

    fn swap_inner(&self, json: &str, version: Option<i64>) -> Result<(), BuilderError> {
        let new_snapshot = match build_from_json(json) {
            Ok(snapshot) => snapshot,
            Err(error) => {
                self.fail_rebuild(&error);
                return Err(error);
            }
        };
        let mut inner = self.inner.write().unwrap();
        if let Some(version) = version
            && inner.published_version >= version
        {
            tracing::info!(
                event = "authz_publish_rejected",
                version,
                local_version = inner.published_version,
                "stale authz snapshot publish lost to a newer local watermark"
            );
            return Ok(());
        }
        inner.snapshot = Some(Arc::new(new_snapshot));
        inner.dirty = false;
        if let Some(version) = version {
            inner.published_version = version;
        }
        Ok(())
    }

    fn fail_rebuild(&self, error: &BuilderError) {
        let mut inner = self.inner.write().unwrap();
        inner.dirty = true;
        tracing::error!(
            event = "authz_rebuild_failed",
            path = MEGA_CEDAR_PATH,
            error = %error,
            "authorization snapshot rebuild failed; keeping previous snapshot"
        );
    }

    pub fn is_dirty(&self) -> bool {
        self.inner.read().unwrap().dirty
    }

    /// Process-local watermark of the last snapshot this instance published
    /// or caught up to. Compared with DB `published_version` at the UN-19
    /// read barrier (TP-22).
    pub fn local_published_version(&self) -> i64 {
        self.inner.read().unwrap().published_version
    }

    /// Catch-up: this process rebuilt from the latest root to match `version`
    /// already stored in DB (no CAS).
    pub fn adopt_published_version(&self, version: i64) {
        self.inner.write().unwrap().published_version = version;
    }

    /// Mark the shared snapshot dirty (fail-closed) without attempting a
    /// rebuild. Used when the source of truth changed in a way that cannot be
    /// rebuilt (e.g. `/.mega_cedar.json` was deleted from main, or a write
    /// path advanced the main ref but a subsequent step failed). `enforce` +
    /// dirty = protected decisions all reject (ADR-UN-01).
    pub fn mark_dirty(&self) {
        self.inner.write().unwrap().dirty = true;
    }

    /// Consistent read view: returns a shared handle to the current immutable
    /// snapshot (or `None` if not yet built).
    pub fn snapshot(&self) -> Option<Arc<EntitySnapshot>> {
        self.inner.read().unwrap().snapshot.clone()
    }
}

pub fn generate_entity(
    admins: &[String],
    repo: &str,
) -> Result<String, Box<dyn std::error::Error>> {
    let mut json_data = json!({
        "users": {
        },
        "repos": {
        },
        "user_groups": {
            "UserGroup::\"admin\"": {
                "euid": "UserGroup::\"admin\"",
                "parents": [
                    "UserGroup::\"matainer\""
                ]
            },
            "UserGroup::\"matainer\"": {
                "euid": "UserGroup::\"matainer\"",
                "parents": [
                    "UserGroup::\"reader\""
                ]
            },
            "UserGroup::\"reader\"": {
                "euid": "UserGroup::\"reader\"",
                "parents": []
            }
        },
        "changelists": {
        },
        "issues": {
        }
    });

    // Add all admin users to the admin group
    if let Some(users) = json_data.get_mut("users")
        && let Some(users_map) = users.as_object_mut()
    {
        for user in admins {
            users_map.insert(
                format!("User::\"{user}\""),
                json!({
                        "euid": format!("User::\"{user}\""),
                        "parents": [
                            "UserGroup::\"admin\""
                        ]
                }),
            );
        }
    }

    if let Some(repos) = json_data.get_mut("repos")
        && let Some(repos_map) = repos.as_object_mut()
    {
        repos_map.insert(
            format!("Repository::\"{repo}\""),
            json!({
                    "euid": format!("Repository::\"{repo}\""),
                    "is_private": true,
                    "admins": "UserGroup::\"admin\"",
                    "maintainers": "UserGroup::\"matainer\"",
                    "readers": "UserGroup::\"reader\"",
                    "parents": []
            }),
        );
    }
    Ok(to_string_pretty(&json_data)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clone_shares_same_state() {
        let store = EntityStore::new();
        let clone = store.clone();
        // `clone` shares the same underlying state (no deep copy).
        assert!(Arc::ptr_eq(&store.inner, &clone.inner));
        assert!(store.is_empty());
        assert!(clone.is_empty());
    }

    #[test]
    fn as_entities_returns_result() {
        let store = EntityStore::new();
        let (schema, _) =
            Schema::from_cedarschema_str(include_str!("mega.cedarschema")).expect("schema");
        let result = store.as_entities(&schema);
        assert!(result.is_ok(), "empty store should build entities");
    }

    #[test]
    fn deserialize_wraps_shared_state() {
        let json = r#"{"users":{},"repos":{},"merge_requests":{},"issues":{},"user_groups":{}}"#;
        let store: EntityStore = serde_json::from_str(json).expect("deserialize");
        assert!(store.is_empty());
        let clone = store.clone();
        assert!(Arc::ptr_eq(&store.inner, &clone.inner));
    }

    #[test]
    fn serde_round_trip_preserves_entities() {
        let json = generate_entity(&["admin".to_string()], "repo").expect("generate");
        let store: EntityStore = serde_json::from_str(&json).expect("deserialize");
        let serialized = serde_json::to_string(&store).expect("serialize");
        let store2: EntityStore = serde_json::from_str(&serialized).expect("re-deserialize");
        assert!(!store2.is_empty(), "round-trip should preserve entities");
        let clone = store2.clone();
        assert!(Arc::ptr_eq(&store2.inner, &clone.inner));
    }

    #[test]
    fn shared_store_swap_replaces_snapshot() {
        let store = SharedEntityStore::new();
        assert!(store.snapshot().is_none());
        store
            .swap(&generate_entity(&["admin".to_string()], "repo").expect("generate"))
            .expect("first swap");
        assert!(store.snapshot().is_some());
        assert!(!store.is_dirty());
        // Second swap with a different repo replaces the snapshot.
        store
            .swap(&generate_entity(&["admin".to_string()], "other").expect("generate"))
            .expect("second swap");
        assert!(store.snapshot().is_some());
    }

    #[test]
    fn shared_store_rebuild_failure_keeps_old_and_sets_dirty() {
        let store = SharedEntityStore::new();
        store
            .swap(&generate_entity(&["admin".to_string()], "repo").expect("generate"))
            .expect("first swap");
        let before = store.snapshot().expect("snapshot");
        // Invalid JSON: rebuild fails, old snapshot retained, dirty set.
        let err = store
            .swap("not-json")
            .expect_err("invalid json should fail");
        assert!(matches!(err, BuilderError::Json(_)));
        assert!(store.is_dirty());
        let after = store.snapshot().expect("snapshot");
        assert!(Arc::ptr_eq(&before, &after), "old snapshot retained");
    }

    #[test]
    fn shared_store_ensure_is_idempotent() {
        let store = SharedEntityStore::new();
        let json = generate_entity(&["admin".to_string()], "repo").expect("generate");
        store.ensure(&json).expect("first ensure");
        let first = store.snapshot().expect("snapshot");
        // Second ensure is a no-op (does not rebuild).
        store.ensure(&json).expect("second ensure");
        let second = store.snapshot().expect("snapshot");
        assert!(Arc::ptr_eq(&first, &second), "ensure must not rebuild");
    }

    #[test]
    fn shared_store_consistent_read_view() {
        let store = SharedEntityStore::new();
        let json = generate_entity(&["admin".to_string()], "repo").expect("generate");
        store.ensure(&json).expect("ensure");
        // Two reads return the same immutable snapshot handle (consistent view).
        let a = store.snapshot().expect("a");
        let b = store.snapshot().expect("b");
        assert!(Arc::ptr_eq(&a, &b));
    }

    #[test]
    fn shared_store_swap_at_version_records_watermark() {
        let store = SharedEntityStore::new();
        assert_eq!(store.local_published_version(), 0);
        store
            .swap_at_version(
                &generate_entity(&["admin".to_string()], "repo").expect("generate"),
                7,
            )
            .expect("swap");
        assert_eq!(store.local_published_version(), 7);
        assert!(!store.is_dirty());
    }

    #[test]
    fn shared_store_swap_at_version_rejects_stale_publish() {
        let store = SharedEntityStore::new();
        let json_new = generate_entity(&["admin".to_string()], "new").expect("generate");
        let json_old = generate_entity(&["admin".to_string()], "old").expect("generate");
        store.swap_at_version(&json_new, 10).expect("newer");
        let first = store.snapshot().expect("snapshot");
        store
            .swap_at_version(&json_old, 5)
            .expect("stale publish is Ok");
        let after = store.snapshot().expect("snapshot");
        assert!(
            Arc::ptr_eq(&first, &after),
            "older id finishing later must not replace the snapshot"
        );
        assert_eq!(store.local_published_version(), 10);
    }

    #[test]
    fn shared_store_unversioned_swap_refreshes_but_keeps_watermark() {
        let store = SharedEntityStore::new();
        let json_new = generate_entity(&["admin".to_string()], "new").expect("generate");
        let json_refresh = generate_entity(&["admin".to_string()], "refresh").expect("generate");
        store.swap_at_version(&json_new, 10).expect("versioned");
        store.swap(&json_refresh).expect("legacy/dirty refresh");
        assert_eq!(store.local_published_version(), 10);
        let snap = store.snapshot().expect("snapshot");
        assert!(
            snap.store()
                .contains_repository(&r#"Repository::"refresh""#.parse().unwrap()),
            "unversioned notify must still install new ACL content"
        );
    }

    #[test]
    fn shared_store_dirty_refresh_does_not_clobber_newer_versioned() {
        let store = SharedEntityStore::new();
        let json_v10 = generate_entity(&["admin".to_string()], "v10").expect("generate");
        let json_v11 = generate_entity(&["admin".to_string()], "v11").expect("generate");
        let json_stale = generate_entity(&["admin".to_string()], "stale").expect("generate");
        store.swap_at_version(&json_v10, 10).expect("v10");
        store.swap_at_version(&json_v11, 11).expect("v11 wins");
        let applied = store
            .swap_if_watermark_eq(&json_stale, 10)
            .expect("skip is Ok");
        assert!(!applied, "stale dirty refresh must not install");
        assert_eq!(store.local_published_version(), 11);
        let snap = store.snapshot().expect("snapshot");
        assert!(
            snap.store()
                .contains_repository(&r#"Repository::"v11""#.parse().unwrap()),
            "versioned snapshot content must survive a racing dirty refresh"
        );
        assert!(
            !snap
                .store()
                .contains_repository(&r#"Repository::"stale""#.parse().unwrap()),
            "stale dirty tree must not replace the newer snapshot"
        );
    }

    #[test]
    fn shared_store_dirty_refresh_applies_when_watermark_holds() {
        let store = SharedEntityStore::new();
        let json_v10 = generate_entity(&["admin".to_string()], "v10").expect("generate");
        let json_delete = generate_entity(&["admin".to_string()], "deleted-acl").expect("generate");
        store.swap_at_version(&json_v10, 10).expect("v10");
        let applied = store.swap_if_watermark_eq(&json_delete, 10).expect("apply");
        assert!(applied);
        assert_eq!(store.local_published_version(), 10);
        let snap = store.snapshot().expect("snapshot");
        assert!(
            snap.store()
                .contains_repository(&r#"Repository::"deleted-acl""#.parse().unwrap()),
            "dirty refresh must install latest ACL when no versioned publish raced"
        );
    }

    fn seeded_acl_with_sections(sections: serde_json::Map<String, serde_json::Value>) -> String {
        let mut root = serde_json::json!({
            "users": {
                r#"User::"admin""#: {
                    "euid": r#"User::"admin""#,
                    "parents": [r#"UserGroup::"admin""#]
                }
            },
            "repos": {
                r#"Repository::"repo""#: {
                    "euid": r#"Repository::"repo""#,
                    "is_private": true,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"matainer""#,
                    "readers": r#"UserGroup::"reader""#,
                    "parents": []
                }
            },
            "user_groups": {
                r#"UserGroup::"admin""#: {
                    "euid": r#"UserGroup::"admin""#,
                    "parents": [r#"UserGroup::"matainer""#]
                },
                r#"UserGroup::"matainer""#: {
                    "euid": r#"UserGroup::"matainer""#,
                    "parents": [r#"UserGroup::"reader""#]
                },
                r#"UserGroup::"reader""#: {
                    "euid": r#"UserGroup::"reader""#,
                    "parents": []
                }
            },
            "issues": {}
        });
        let obj = root.as_object_mut().expect("root object");
        for (k, v) in sections {
            obj.insert(k, v);
        }
        root.to_string()
    }

    fn legacy_mr_section() -> serde_json::Value {
        serde_json::json!({
            r#"MergeRequest::"cl-1""#: {
                "euid": r#"MergeRequest::"cl-1""#,
                "repo": r#"Repository::"repo""#,
                "parents": []
            }
        })
    }

    fn new_cl_section() -> serde_json::Value {
        serde_json::json!({
            r#"ChangeList::"cl-1""#: {
                "euid": r#"ChangeList::"cl-1""#,
                "repo": r#"Repository::"repo""#,
                "parents": []
            }
        })
    }

    #[test]
    fn mrcl04_ac1_reads_seeded_json_with_only_merge_requests() {
        let mut sections = serde_json::Map::new();
        sections.insert("merge_requests".to_string(), json!({}));
        let json = seeded_acl_with_sections(sections);

        let store: EntityStore = serde_json::from_str(&json).expect("legacy merge_requests JSON");
        assert!(!store.is_empty());
        assert!(store.contains_repository(&r#"Repository::"repo""#.parse().unwrap()));
    }

    #[test]
    fn mrcl04_ac2_reads_json_with_only_changelists() {
        let mut sections = serde_json::Map::new();
        sections.insert("changelists".to_string(), new_cl_section());
        let json = seeded_acl_with_sections(sections);

        let store: EntityStore = serde_json::from_str(&json).expect("new changelists JSON");
        let inner = store.inner.read().unwrap();
        let expected_uid: SaturnEUid = r#"ChangeList::"cl-1""#.parse().unwrap();
        let cl = inner
            .changelists
            .get(&expected_uid)
            .expect("changelist entry");
        assert_eq!(cl.euid(), &expected_uid);
    }

    #[test]
    fn mrcl04_ac3_equal_changelists_and_merge_requests_succeed_including_legacy_uids() {
        // Both empty
        let mut empty_sections = serde_json::Map::new();
        empty_sections.insert("changelists".to_string(), json!({}));
        empty_sections.insert("merge_requests".to_string(), json!({}));
        let empty_json = seeded_acl_with_sections(empty_sections);
        let empty_store: EntityStore =
            serde_json::from_str(&empty_json).expect("equal empty sections must succeed");
        assert!(empty_store.inner.read().unwrap().changelists.is_empty());

        // Both identical and both containing legacy MergeRequest:: UIDs
        let mut legacy_sections = serde_json::Map::new();
        legacy_sections.insert("changelists".to_string(), legacy_mr_section());
        legacy_sections.insert("merge_requests".to_string(), legacy_mr_section());
        let legacy_json = seeded_acl_with_sections(legacy_sections);
        let store: EntityStore = serde_json::from_str(&legacy_json)
            .expect("equal sections with legacy MergeRequest:: UIDs must succeed");

        let expected_uid: SaturnEUid = r#"ChangeList::"cl-1""#.parse().unwrap();
        {
            let inner = store.inner.read().unwrap();
            assert_eq!(inner.changelists.len(), 1);
            let cl = inner
                .changelists
                .get(&expected_uid)
                .expect("normalized ChangeList key");
            assert_eq!(cl.euid(), &expected_uid);
        }
        let (schema, _) =
            Schema::from_cedarschema_str(include_str!("mega.cedarschema")).expect("schema");
        let entities = store
            .as_entities(&schema)
            .expect("normalized entities must satisfy ChangeList schema");
        assert!(entities.get(expected_uid.as_ref()).is_some());
    }

    #[test]
    fn mrcl04_ac4_unequal_changelists_and_merge_requests_fail_and_mark_shared_store_dirty() {
        // Different raw JSON: one has ChangeList::, the other has MergeRequest::
        let mut mismatch_prefix = serde_json::Map::new();
        mismatch_prefix.insert("changelists".to_string(), new_cl_section());
        mismatch_prefix.insert("merge_requests".to_string(), legacy_mr_section());
        let mismatch_prefix_json = seeded_acl_with_sections(mismatch_prefix);
        assert!(
            serde_json::from_str::<EntityStore>(&mismatch_prefix_json).is_err(),
            "different raw JSON between changelists and merge_requests must fail"
        );

        // Different raw JSON: empty vs populated
        let mut mismatch_content = serde_json::Map::new();
        mismatch_content.insert("changelists".to_string(), json!({}));
        mismatch_content.insert("merge_requests".to_string(), legacy_mr_section());
        let mismatch_content_json = seeded_acl_with_sections(mismatch_content);
        assert!(serde_json::from_str::<EntityStore>(&mismatch_content_json).is_err());

        // SharedEntityStore swap must fail-closed, preserve old snapshot, and set dirty=true
        let shared = SharedEntityStore::new();
        let valid = generate_entity(&["admin".to_string()], "repo").expect("generate");
        shared.swap(&valid).expect("seed valid snapshot");
        let before = shared.snapshot().expect("before snapshot");

        let err = shared
            .swap(&mismatch_content_json)
            .expect_err("conflicting sections must fail rebuild");
        assert!(matches!(err, BuilderError::Json(_)));
        let err_msg = err.to_string();
        assert!(
            !err_msg.contains("cl-1") && !err_msg.contains("Repository::"),
            "rebuild error must not echo ACL body: {err_msg}"
        );
        assert!(shared.is_dirty(), "rebuild failure must set dirty=true");
        let after = shared.snapshot().expect("after snapshot");
        assert!(Arc::ptr_eq(&before, &after), "previous snapshot preserved");
    }

    #[test]
    fn mrcl04_ac5_legacy_merge_requests_prefix_rewrites_to_changelist() {
        let mut sections = serde_json::Map::new();
        sections.insert("merge_requests".to_string(), legacy_mr_section());
        let json = seeded_acl_with_sections(sections);

        let store: EntityStore =
            serde_json::from_str(&json).expect("legacy merge_requests with MergeRequest:: UID");
        let expected_uid: SaturnEUid = r#"ChangeList::"cl-1""#.parse().unwrap();
        let legacy_uid: SaturnEUid = r#"MergeRequest::"cl-1""#.parse().unwrap();
        {
            let inner = store.inner.read().unwrap();
            assert!(!inner.changelists.contains_key(&legacy_uid));
            let cl = inner.changelists.get(&expected_uid).expect("rewritten key");
            assert_eq!(cl.euid(), &expected_uid);
        }

        // Serialized form uses only `changelists` and `ChangeList::`
        let serialized = serde_json::to_value(&store).expect("serialize");
        assert!(serialized.get("merge_requests").is_none());
        let cl_obj = serialized["changelists"]
            .as_object()
            .expect("changelists object");
        assert!(cl_obj.contains_key(r#"ChangeList::"cl-1""#));
        assert_eq!(
            cl_obj[r#"ChangeList::"cl-1""#]["euid"],
            r#"ChangeList::"cl-1""#
        );

        // Cedar schema validation succeeds against `entity ChangeList`
        let (schema, _) =
            Schema::from_cedarschema_str(include_str!("mega.cedarschema")).expect("schema");
        let entities = store.as_entities(&schema).expect("as_entities");
        assert!(entities.get(expected_uid.as_ref()).is_some());
    }

    #[test]
    fn mrcl04_ac6_changelists_only_with_legacy_merge_request_uid_fails() {
        // Legacy key + legacy euid in changelists-only section
        let mut sections = serde_json::Map::new();
        sections.insert("changelists".to_string(), legacy_mr_section());
        let json = seeded_acl_with_sections(sections);
        assert!(
            serde_json::from_str::<EntityStore>(&json).is_err(),
            "changelists-only containing MergeRequest:: must fail"
        );

        // New key but legacy euid in changelists-only section
        let mut mixed_euid = serde_json::Map::new();
        mixed_euid.insert(
            "changelists".to_string(),
            json!({
                r#"ChangeList::"cl-1""#: {
                    "euid": r#"MergeRequest::"cl-1""#,
                    "repo": r#"Repository::"repo""#,
                    "parents": []
                }
            }),
        );
        let mixed_json = seeded_acl_with_sections(mixed_euid);
        assert!(
            serde_json::from_str::<EntityStore>(&mixed_json).is_err(),
            "changelists-only with legacy MergeRequest:: euid must fail"
        );

        // Cedar whitespace variant `MergeRequest :: "cl-1"` must also be rejected
        let mut spaced = serde_json::Map::new();
        spaced.insert(
            "changelists".to_string(),
            json!({
                r#"MergeRequest :: "cl-1""#: {
                    "euid": r#"MergeRequest :: "cl-1""#,
                    "repo": r#"Repository::"repo""#,
                    "parents": []
                }
            }),
        );
        let spaced_json = seeded_acl_with_sections(spaced);
        assert!(
            serde_json::from_str::<EntityStore>(&spaced_json).is_err(),
            "changelists-only with whitespace-separated MergeRequest :: UID must fail"
        );
    }

    #[test]
    fn mrcl04_ac7_generate_entity_outputs_only_empty_changelists_fixture() {
        let generated = generate_entity(&["admin".to_string()], "repo").expect("generate");
        let parsed: serde_json::Value = serde_json::from_str(&generated).expect("valid json");

        let mut expected_sections = serde_json::Map::new();
        expected_sections.insert("changelists".to_string(), json!({}));
        let expected: serde_json::Value =
            serde_json::from_str(&seeded_acl_with_sections(expected_sections))
                .expect("expected fixture");

        assert_eq!(parsed, expected);
        assert!(
            parsed.get("merge_requests").is_none(),
            "generate_entity must not emit merge_requests"
        );
        assert!(
            !generated.contains("merge_requests"),
            "raw output must not contain merge_requests"
        );
    }

    #[test]
    fn mrcl04_rejects_missing_section_null_section_and_rewrite_collision() {
        // Missing both sections
        let missing = seeded_acl_with_sections(serde_json::Map::new());
        assert!(serde_json::from_str::<EntityStore>(&missing).is_err());

        // Explicit JSON null for changelists, merge_requests, or both
        for null_sections in [
            vec![("changelists", serde_json::Value::Null)],
            vec![("merge_requests", serde_json::Value::Null)],
            vec![
                ("changelists", serde_json::Value::Null),
                ("merge_requests", serde_json::Value::Null),
            ],
        ] {
            let mut map = serde_json::Map::new();
            for (k, v) in null_sections {
                map.insert(k.to_string(), v);
            }
            assert!(serde_json::from_str::<EntityStore>(&seeded_acl_with_sections(map)).is_err());
        }

        // Non-object section values must be rejected
        for bad_section in [
            ("merge_requests", json!([])),
            ("changelists", json!("not-an-object")),
        ] {
            let mut map = serde_json::Map::new();
            map.insert(bad_section.0.to_string(), bad_section.1);
            assert!(serde_json::from_str::<EntityStore>(&seeded_acl_with_sections(map)).is_err());
        }

        // Valid ChangeList ID containing the substring "MergeRequest::" must still be accepted
        let mut literal_id = serde_json::Map::new();
        literal_id.insert(
            "changelists".to_string(),
            json!({
                r#"ChangeList::"MergeRequest::x""#: {
                    "euid": r#"ChangeList::"MergeRequest::x""#,
                    "repo": r#"Repository::"repo""#,
                    "parents": []
                }
            }),
        );
        let literal_store: EntityStore =
            serde_json::from_str(&seeded_acl_with_sections(literal_id))
                .expect("ChangeList ID containing substring MergeRequest:: must succeed");
        assert!(
            literal_store
                .inner
                .read()
                .unwrap()
                .changelists
                .contains_key(&r#"ChangeList::"MergeRequest::x""#.parse().unwrap())
        );

        // Collision when merge_requests contains both MergeRequest::"cl-1" and ChangeList::"cl-1"
        let mut collision = serde_json::Map::new();
        collision.insert(
            "merge_requests".to_string(),
            json!({
                r#"MergeRequest::"cl-1""#: {
                    "euid": r#"MergeRequest::"cl-1""#,
                    "repo": r#"Repository::"repo""#,
                    "parents": []
                },
                r#"ChangeList::"cl-1""#: {
                    "euid": r#"ChangeList::"cl-1""#,
                    "repo": r#"Repository::"repo""#,
                    "parents": []
                }
            }),
        );
        assert!(
            serde_json::from_str::<EntityStore>(&seeded_acl_with_sections(collision)).is_err(),
            "rewriting colliding MergeRequest:: and ChangeList:: keys must fail"
        );

        // Semantic collision with whitespace-formatted non-legacy key and different entity contents
        let mut spaced_collision = serde_json::Map::new();
        spaced_collision.insert(
            "merge_requests".to_string(),
            json!({
                r#"MergeRequest::"cl-1""#: {
                    "euid": r#"MergeRequest::"cl-1""#,
                    "repo": r#"Repository::"repo""#,
                    "parents": []
                },
                r#"ChangeList :: "cl-1""#: {
                    "euid": r#"ChangeList :: "cl-1""#,
                    "repo": r#"Repository::"other""#,
                    "parents": []
                }
            }),
        );
        assert!(
            serde_json::from_str::<EntityStore>(&seeded_acl_with_sections(spaced_collision))
                .is_err(),
            "whitespace-formatted ChangeList key colliding with normalized MergeRequest key must fail"
        );

        // Semantic collision inside changelists-only section
        let mut spaced_cl_only = serde_json::Map::new();
        spaced_cl_only.insert(
            "changelists".to_string(),
            json!({
                r#"ChangeList::"cl-1""#: {
                    "euid": r#"ChangeList::"cl-1""#,
                    "repo": r#"Repository::"repo""#,
                    "parents": []
                },
                r#"ChangeList :: "cl-1""#: {
                    "euid": r#"ChangeList :: "cl-1""#,
                    "repo": r#"Repository::"other""#,
                    "parents": []
                }
            }),
        );
        assert!(
            serde_json::from_str::<EntityStore>(&seeded_acl_with_sections(spaced_cl_only)).is_err(),
            "whitespace-formatted duplicate keys in changelists-only section must fail"
        );
    }
}
