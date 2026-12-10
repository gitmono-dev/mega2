//! Build-time validated, immutable authorization snapshot from `/.mega_cedar.json`
//! (UN-14). Single source for building user/group/repo entities; semantic errors
//! (invalid UID / attribute / parent relationship / reserved anonymous principal)
//! are rejected at build time. The Cedar `Entities` are cached so the evaluation
//! path does not rebuild entities per request.

use std::{collections::HashSet, str::FromStr};

use cedar_policy::{Entities, EntityId, EntityTypeName, EntityUid, Schema};
use serde_json::Value;
use thiserror::Error;

use crate::contract::policy::{entitystore::EntityStore, util::SaturnEUid};

/// Reserved anonymous fallback principal (ADR-UN-06 ⑤). ACL input must not
/// occupy it, otherwise an anonymous request could inherit its privileges.
pub const ANONYMOUS_RESERVED: &str = "User::\"__anonymous__\"";

#[derive(Debug, Error)]
pub enum BuilderError {
    #[error("failed to parse /.mega_cedar.json: {0}")]
    Json(#[from] serde_json::Error),
    #[error("invalid entity UID: {0}")]
    InvalidUid(String),
    #[error("invalid entity attribute: {0}")]
    InvalidAttribute(String),
    #[error("invalid parent relationship: {0}")]
    InvalidParent(String),
    #[error("reserved anonymous principal {ANONYMOUS_RESERVED} must not be occupied by ACL input")]
    ReservedAnonymous,
    #[error("ACL candidate is not valid UTF-8")]
    InvalidUtf8,
    #[error("ACL candidate has no root repository")]
    MissingRootRepository,
    #[error("ACL candidate has no effective root administrator")]
    NoRootAdmin,
    #[error("failed to evaluate Cedar policy: {0}")]
    Evaluation(String),
    #[error("failed to build Cedar entities: {0}")]
    Entities(String),
}

/// A build-time validated, immutable snapshot of the authorization entities with
/// the Cedar `Entities` cached (no per-request rebuild).
#[derive(Debug)]
pub struct EntitySnapshot {
    store: EntityStore,
    entities: Entities,
}

impl EntitySnapshot {
    pub fn store(&self) -> &EntityStore {
        &self.store
    }

    pub fn entities(&self) -> &Entities {
        &self.entities
    }

    pub fn is_root_admin(
        &self,
        username: &str,
    ) -> Result<bool, crate::common::errors::SaturnContextError> {
        if username == "__anonymous__" {
            return Ok(false);
        }
        let user_type = EntityTypeName::from_str("User")
            .map_err(|e| crate::common::errors::SaturnContextError::Request(e.to_string()))?;
        let action_type = EntityTypeName::from_str("Action")
            .map_err(|e| crate::common::errors::SaturnContextError::Request(e.to_string()))?;
        let principal = SaturnEUid::from(EntityUid::from_type_name_and_id(
            user_type,
            EntityId::new(username),
        ));
        let action = SaturnEUid::from(EntityUid::from_type_name_and_id(
            action_type,
            EntityId::new("addAdmin"),
        ));
        crate::contract::policy::context::evaluate_additive_path_action(
            self, &principal, &action, "/",
        )
    }

    pub fn effective_root_admins(&self) -> Vec<String> {
        let mut users: Vec<_> = self
            .store
            .usernames()
            .into_iter()
            .filter(|name| self.is_root_admin(name).unwrap_or(false))
            .collect();
        users.sort();
        users.dedup();
        users
    }
}

/// Reject an ACL that would leave the root without an effective administrator.
pub fn validate_cedar_acl_candidate(json_bytes: &[u8]) -> Result<EntitySnapshot, BuilderError> {
    let json = std::str::from_utf8(json_bytes).map_err(|_| BuilderError::InvalidUtf8)?;
    let snapshot = build_from_json(json)?;
    if snapshot.store().lookup_canonical_repo("/").is_none() {
        return Err(BuilderError::MissingRootRepository);
    }
    let mut has_admin = false;
    for name in snapshot.store().usernames() {
        if snapshot
            .is_root_admin(&name)
            .map_err(|e| BuilderError::Evaluation(e.to_string()))?
        {
            has_admin = true;
            break;
        }
    }
    if !has_admin {
        return Err(BuilderError::NoRootAdmin);
    }
    Ok(snapshot)
}

/// Build a validated immutable snapshot from `/.mega_cedar.json` content.
pub fn build_from_json(json: &str) -> Result<EntitySnapshot, BuilderError> {
    let value: Value = serde_json::from_str(json)?;
    validate_semantics(&value)?;
    let store: EntityStore = serde_json::from_str(json)?;
    let (schema, _) = Schema::from_cedarschema_str(include_str!("mega.cedarschema"))
        .map_err(|e| BuilderError::Entities(e.to_string()))?;
    let entities = store
        .as_entities(&schema)
        .map_err(|e| BuilderError::Entities(e.to_string()))?;
    Ok(EntitySnapshot { store, entities })
}

/// Validate a repository entity ID that starts with `/` (ADR-CPS-01).
///
/// Only `"/"` or canonical `"/<seg>[/<seg>...]"` (no trailing slash on non-root,
/// no empty segments `//`, no `.` or `..`, and no NUL/control characters) is
/// accepted.
pub(crate) fn validate_repo_config_id(id: &str) -> Result<(), BuilderError> {
    if !id.starts_with('/') {
        return Err(BuilderError::InvalidUid(format!(
            "repository path id must start with '/': {id}"
        )));
    }
    if id.chars().any(|c| c == '\0' || c.is_control()) {
        return Err(BuilderError::InvalidUid(format!(
            "repository path id contains control or NUL character: {id:?}"
        )));
    }
    if id == "/" {
        return Ok(());
    }
    if id.ends_with('/') {
        return Err(BuilderError::InvalidUid(format!(
            "non-root repository path id must not end with '/': {id}"
        )));
    }
    for segment in id[1..].split('/') {
        if segment.is_empty() || segment == "." || segment == ".." {
            return Err(BuilderError::InvalidUid(format!(
                "repository path id contains illegal segment '{segment}': {id}"
            )));
        }
    }
    Ok(())
}

/// Validate build-time semantics: UID format, required attributes, parent
/// relationships reference existing groups, and the reserved anonymous
/// principal is not occupied by ACL input.
fn validate_semantics(value: &Value) -> Result<(), BuilderError> {
    let mut groups: HashSet<String> = HashSet::new();
    if let Some(user_groups) = value.get("user_groups").and_then(Value::as_object) {
        groups.extend(user_groups.keys().cloned());
    }

    for section in [
        "users",
        "repos",
        "user_groups",
        "changelists",
        "merge_requests",
        "issues",
    ] {
        let Some(obj) = value.get(section).and_then(Value::as_object) else {
            continue;
        };
        for (key, entity) in obj {
            let parsed_key = key
                .parse::<SaturnEUid>()
                .map_err(|e| BuilderError::InvalidUid(format!("{key}: {e}")))?;
            if key == ANONYMOUS_RESERVED {
                return Err(BuilderError::ReservedAnonymous);
            }
            if section == "repos" {
                let Some(euid) = entity.get("euid").and_then(Value::as_str) else {
                    return Err(BuilderError::InvalidUid(format!(
                        "repo {key}: missing or non-string euid"
                    )));
                };
                let parsed_euid = euid
                    .parse::<SaturnEUid>()
                    .map_err(|e| BuilderError::InvalidUid(format!("{euid}: {e}")))?;
                if euid == ANONYMOUS_RESERVED {
                    return Err(BuilderError::ReservedAnonymous);
                }
                let key_id: &str = parsed_key.id().as_ref();
                let euid_id: &str = parsed_euid.id().as_ref();
                if euid_id.starts_with('/') || key_id.starts_with('/') {
                    if key != euid {
                        return Err(BuilderError::InvalidUid(format!(
                            "repo key {key} does not match euid {euid}"
                        )));
                    }
                    validate_repo_config_id(euid_id)?;
                } else {
                    tracing::warn!(
                        event = "authz_legacy_non_canonical_repo_key_ignored",
                        euid = %euid,
                        "ignoring legacy non-canonical repository EUID in path resolution index"
                    );
                }
            } else if let Some(euid) = entity.get("euid").and_then(Value::as_str) {
                euid.parse::<SaturnEUid>()
                    .map_err(|e| BuilderError::InvalidUid(format!("{euid}: {e}")))?;
                if euid == ANONYMOUS_RESERVED {
                    return Err(BuilderError::ReservedAnonymous);
                }
            }
            if let Some(parents) = entity.get("parents").and_then(Value::as_array) {
                for parent in parents {
                    let Some(parent_str) = parent.as_str() else {
                        return Err(BuilderError::InvalidParent(
                            "parent is not a string".to_string(),
                        ));
                    };
                    parent_str
                        .parse::<SaturnEUid>()
                        .map_err(|e| BuilderError::InvalidParent(format!("{parent_str}: {e}")))?;
                    if !groups.contains(parent_str) {
                        return Err(BuilderError::InvalidParent(format!(
                            "{parent_str} references unknown group"
                        )));
                    }
                }
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::policy::entitystore::generate_entity;

    fn valid_json() -> String {
        generate_entity(&["admin".to_string()], "repo").expect("generate")
    }

    #[test]
    fn candidate_requires_root_and_an_effective_root_admin() {
        let json = generate_entity(&["alice".to_owned()], "/").unwrap();
        let snapshot = validate_cedar_acl_candidate(json.as_bytes()).unwrap();
        assert!(snapshot.is_root_admin("alice").unwrap());
        assert_eq!(snapshot.effective_root_admins(), vec!["alice"]);
        assert!(matches!(
            validate_cedar_acl_candidate(&[0xff]),
            Err(BuilderError::InvalidUtf8)
        ));
        let mut value: Value = serde_json::from_str(&json).unwrap();
        value["repos"] = serde_json::json!({});
        assert!(matches!(
            validate_cedar_acl_candidate(value.to_string().as_bytes()),
            Err(BuilderError::MissingRootRepository)
        ));
        let mut value: Value = serde_json::from_str(&json).unwrap();
        value["users"] = serde_json::json!({});
        assert!(matches!(
            validate_cedar_acl_candidate(value.to_string().as_bytes()),
            Err(BuilderError::NoRootAdmin)
        ));
    }

    #[test]
    fn candidate_honors_custom_and_transitive_root_admin_group() {
        let json =
            crate::api::api_common::group_permission::test_support::custom_root_admin_acl_json();
        let snapshot = validate_cedar_acl_candidate(json.as_bytes()).unwrap();
        assert_eq!(
            snapshot.effective_root_admins(),
            vec!["root-admin", "trans-admin"]
        );
        assert!(!snapshot.is_root_admin("legacy-admin").unwrap());
    }

    #[test]
    fn builds_valid_snapshot_and_caches_entities() {
        let snapshot = build_from_json(&valid_json()).expect("build");
        assert!(
            !snapshot.entities().is_empty(),
            "cached entities should be non-empty"
        );
        assert!(!snapshot.store().is_empty());
    }

    #[test]
    fn rejects_invalid_uid() {
        let json = r#"{"users":{"not-a-uid":{"euid":"not-a-uid","parents":[]}},"repos":{},"user_groups":{},"changelists":{},"issues":{}}"#;
        let err = build_from_json(json).expect_err("invalid UID should fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));
    }

    #[test]
    fn rejects_invalid_attribute() {
        // repo missing required is_private/admins/maintainers/readers
        let json = r#"{"users":{},"repos":{"Repository::\"repo\"":{"euid":"Repository::\"repo\"","parents":[]}},"user_groups":{},"changelists":{},"issues":{}}"#;
        let err = build_from_json(json).expect_err("missing repo attribute should fail");
        assert!(matches!(err, BuilderError::Json(_)));
    }

    #[test]
    fn rejects_invalid_parent_relationship() {
        let json = r#"{"users":{"User::\"alice\"":{"euid":"User::\"alice\"","parents":["UserGroup::\"nope\""]}},"repos":{},"user_groups":{},"changelists":{},"issues":{}}"#;
        let err = build_from_json(json).expect_err("unknown parent group should fail");
        assert!(matches!(err, BuilderError::InvalidParent(_)));
    }

    #[test]
    fn rejects_reserved_anonymous_principal() {
        let json = r#"{"users":{"User::\"__anonymous__\"":{"euid":"User::\"__anonymous__\"","parents":[]}},"repos":{},"user_groups":{},"changelists":{},"issues":{}}"#;
        let err = build_from_json(json).expect_err("reserved anonymous should fail");
        assert!(matches!(err, BuilderError::ReservedAnonymous));
    }

    #[test]
    fn scale_10k_entities_within_budget() {
        // 10k users within the 1 MiB JSON budget; first build < 1s in release.
        let mut users = serde_json::Map::new();
        for i in 0..10_000 {
            users.insert(
                format!("User::\"u{i}\""),
                serde_json::json!({"euid": format!("User::\"u{i}\""), "parents": []}),
            );
        }
        let json = serde_json::json!({
            "users": users,
            "repos": {},
            "user_groups": {},
            "changelists": {},
            "issues": {},
        })
        .to_string();
        assert!(
            json.len() <= 1_048_576,
            "JSON exceeds 1 MiB: {}",
            json.len()
        );
        let start = std::time::Instant::now();
        let snapshot = build_from_json(&json).expect("build 10k entities");
        let elapsed = start.elapsed();
        if !cfg!(debug_assertions) {
            assert!(
                elapsed.as_secs_f64() < 1.0,
                "first build of 10k entities took {elapsed:?}"
            );
        }
        assert!(!snapshot.entities().is_empty());
    }

    #[test]
    fn mrcl04_builds_legacy_merge_requests_section_and_rejects_bad_changelists() {
        let legacy = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/""#: {
                    "euid": r#"Repository::"/""#,
                    "is_private": true,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"matainer""#,
                    "readers": r#"UserGroup::"reader""#,
                    "parents": []
                }
            },
            "user_groups": {
                r#"UserGroup::"admin""#: { "euid": r#"UserGroup::"admin""#, "parents": [] },
                r#"UserGroup::"matainer""#: { "euid": r#"UserGroup::"matainer""#, "parents": [] },
                r#"UserGroup::"reader""#: { "euid": r#"UserGroup::"reader""#, "parents": [] }
            },
            "merge_requests": {
                r#"MergeRequest::"cl-1""#: {
                    "euid": r#"MergeRequest::"cl-1""#,
                    "repo": r#"Repository::"/""#,
                    "parents": []
                }
            },
            "issues": {}
        })
        .to_string();
        let snap = build_from_json(&legacy).expect("legacy merge_requests must build");
        assert!(
            snap.entities()
                .get(&r#"ChangeList::"cl-1""#.parse().unwrap())
                .is_some(),
            "legacy MergeRequest:: entity must be normalized to ChangeList:: in Cedar Entities"
        );

        let bad_uid = r#"{"users":{},"repos":{},"user_groups":{},"changelists":{"not-a-uid":{"euid":"not-a-uid","repo":"Repository::\"/\"","parents":[]}},"issues":{}}"#;
        let err = build_from_json(bad_uid).expect_err("invalid UID in changelists must fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));
    }

    fn base_groups_json() -> serde_json::Value {
        serde_json::json!({
            r#"UserGroup::"admin""#: { "euid": r#"UserGroup::"admin""#, "parents": [] },
            r#"UserGroup::"matainer""#: { "euid": r#"UserGroup::"matainer""#, "parents": [] },
            r#"UserGroup::"reader""#: { "euid": r#"UserGroup::"reader""#, "parents": [] }
        })
    }

    fn repo_entry_json(euid: &str) -> serde_json::Value {
        serde_json::json!({
            "euid": euid,
            "is_private": true,
            "admins": r#"UserGroup::"admin""#,
            "maintainers": r#"UserGroup::"matainer""#,
            "readers": r#"UserGroup::"reader""#,
            "parents": []
        })
    }

    #[test]
    fn repos_canonical_slash_euid_accepted() {
        let json = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/""#: repo_entry_json(r#"Repository::"/""#),
                r#"Repository::"/project/a""#: repo_entry_json(r#"Repository::"/project/a""#),
                r#"Repository::"/a/b/c""#: repo_entry_json(r#"Repository::"/a/b/c""#),
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();

        let snap = build_from_json(&json).expect("canonical slash repo EUIDs must be accepted");
        assert!(snap.store().lookup_canonical_repo("/").is_some());
        assert!(snap.store().lookup_canonical_repo("/project/a").is_some());
        assert!(snap.store().lookup_canonical_repo("/a/b/c").is_some());
        assert_eq!(snap.store().canonical_repo_paths().len(), 3);
    }

    #[test]
    fn repos_missing_or_non_string_euid_returns_invalid_uid() {
        let missing_euid = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/""#: {
                    "is_private": true,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"matainer""#,
                    "readers": r#"UserGroup::"reader""#,
                    "parents": []
                }
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();
        let err = build_from_json(&missing_euid).expect_err("missing repo euid must fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));

        let non_string_euid = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/""#: {
                    "euid": 123,
                    "is_private": true,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"matainer""#,
                    "readers": r#"UserGroup::"reader""#,
                    "parents": []
                }
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();
        let err = build_from_json(&non_string_euid).expect_err("non-string repo euid must fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));

        let invalid_euid = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/""#: repo_entry_json("not-a-valid-euid")
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();
        let err = build_from_json(&invalid_euid).expect_err("unparseable repo euid must fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));
    }

    #[test]
    fn repos_illegal_slash_euid_returns_invalid_uid() {
        for bad_path in [
            "/project/a/",
            "//",
            "/a//b",
            "/.",
            "/a/./b",
            "/..",
            "/a/../b",
            "/a\0b",
            "/a\nb",
            "/a\x1fb",
        ] {
            let euid = format!("Repository::{bad_path:?}");
            let json = serde_json::json!({
                "users": {},
                "repos": {
                    euid.clone(): repo_entry_json(&euid)
                },
                "user_groups": base_groups_json(),
                "changelists": {},
                "issues": {}
            })
            .to_string();
            let err = build_from_json(&json)
                .expect_err(&format!("illegal slash repo path {bad_path:?} must fail"));
            assert!(
                matches!(err, BuilderError::InvalidUid(_)),
                "expected InvalidUid for {bad_path:?}, got {err:?}"
            );
        }
    }

    #[test]
    fn repos_key_euid_mismatch_returns_invalid_uid() {
        let json = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/project/a""#: repo_entry_json(r#"Repository::"/project/b""#)
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();
        let err = build_from_json(&json).expect_err("mismatched repo key and euid must fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));

        let slash_key_legacy_euid = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/project/a""#: repo_entry_json(r#"Repository::"repo""#)
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();
        let err = build_from_json(&slash_key_legacy_euid)
            .expect_err("slash repo key with legacy euid must fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));
    }

    #[test]
    fn repos_invalid_update_preserves_previous_snapshot() {
        use crate::contract::policy::entitystore::SharedEntityStore;

        let shared = SharedEntityStore::new();
        let initial = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/""#: repo_entry_json(r#"Repository::"/""#),
                r#"Repository::"/project/a""#: repo_entry_json(r#"Repository::"/project/a""#)
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();
        shared.swap(&initial).expect("initial swap must succeed");
        assert!(!shared.is_dirty());

        let invalid = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/bad/""#: repo_entry_json(r#"Repository::"/bad/""#)
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();
        let err = shared
            .swap(&invalid)
            .expect_err("invalid repo path swap must fail");
        assert!(matches!(err, BuilderError::InvalidUid(_)));
        assert!(shared.is_dirty());

        let preserved = shared
            .snapshot()
            .expect("previous valid snapshot must be preserved");
        assert!(preserved.store().lookup_canonical_repo("/").is_some());
        assert!(
            preserved
                .store()
                .lookup_canonical_repo("/project/a")
                .is_some()
        );
        assert!(preserved.store().lookup_canonical_repo("/bad").is_none());
    }

    #[test]
    fn repos_legacy_non_slash_warns() {
        use std::sync::{Arc, Mutex};

        #[derive(Clone)]
        struct BufWriter(Arc<Mutex<Vec<u8>>>);

        impl std::io::Write for BufWriter {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                self.0.lock().expect("lock").extend_from_slice(buf);
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        let buf = Arc::new(Mutex::new(Vec::new()));
        let writer_buf = Arc::clone(&buf);
        let subscriber = tracing_subscriber::fmt()
            .with_max_level(tracing::Level::WARN)
            .with_ansi(false)
            .with_writer(move || BufWriter(Arc::clone(&writer_buf)))
            .finish();

        let json = generate_entity(&["admin".to_string()], "repo").expect("generate");
        // Ensure the tracing::warn! callsite has completed one-time registration
        // before installing the scoped subscriber (avoids tracing-core's
        // concurrent REGISTERING->Interest::never() race under parallel tests).
        let _ = build_from_json(&json);
        tracing::subscriber::with_default(subscriber, || {
            tracing::callsite::rebuild_interest_cache();
            build_from_json(&json).expect("legacy non-slash repo must still build");
        });

        let output = String::from_utf8(buf.lock().expect("lock").clone()).expect("utf8");
        assert!(
            output.contains("authz_legacy_non_canonical_repo_key_ignored"),
            "expected legacy warning event in tracing output, got: {output}"
        );
    }

    #[test]
    fn repos_legacy_non_slash_skips_index() {
        let json = serde_json::json!({
            "users": {},
            "repos": {
                r#"Repository::"/""#: repo_entry_json(r#"Repository::"/""#),
                r#"Repository::"repo""#: repo_entry_json(r#"Repository::"repo""#),
                r#"Repository::"other""#: repo_entry_json(r#"Repository::"other""#)
            },
            "user_groups": base_groups_json(),
            "changelists": {},
            "issues": {}
        })
        .to_string();

        let snap = build_from_json(&json).expect("mixed root + legacy non-slash repos must build");
        let store = snap.store();
        assert!(store.contains_repository(&r#"Repository::"repo""#.parse().unwrap()));
        assert!(store.contains_repository(&r#"Repository::"other""#.parse().unwrap()));
        assert!(store.lookup_canonical_repo("/").is_some());
        assert!(store.lookup_canonical_repo("repo").is_none());
        assert!(store.lookup_canonical_repo("/repo").is_none());
        assert!(store.lookup_canonical_repo("other").is_none());
        assert_eq!(
            store.canonical_repo_paths(),
            HashSet::from(["/".to_string()])
        );
    }
}
