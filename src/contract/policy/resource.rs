//! Single-source resource normalization for the single-monorepo model
//! (ADR-UN-05). Every request path in the monorepo normalizes to the root
//! repository entity, whose ACL governs all paths. A missing root repository
//! entity is treated as fail-closed: `enforce` denies, `shadow` records.

use cedar_policy::ParseErrors;
use thiserror::Error;

use crate::contract::policy::{
    enforcement::{Enforcement, EnforcementDecision, decide},
    entitystore::EntityStore,
    util::SaturnEUid,
};

/// Root repository entity identifier (ADR-UN-05). Every request path resolves
/// to this single repository, whose ACL governs all paths.
pub const ROOT_REPOSITORY: &str = "Repository::\"/\"";

/// Errors produced when canonicalizing an incoming request path (ADR-CPS-01).
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum PathNormalizeError {
    #[error("request path contains NUL or control character")]
    ControlChar,
    #[error("request path contains empty segment ('//')")]
    EmptySegment,
    #[error("request path contains '.' or '..' traversal segment")]
    DotSegment,
}

/// Canonicalize a runtime request path to `"/"` or `"/<seg>[/<seg>...]"` without
/// a trailing slash (ADR-CPS-01).
///
/// Rejects `//`, `.`, `..`, NUL, and control characters fail-closed.
pub fn canonicalize_request_path(input: &str) -> Result<String, PathNormalizeError> {
    if input.chars().any(|c| c == '\0' || c.is_control()) {
        return Err(PathNormalizeError::ControlChar);
    }
    if input.contains("//") {
        return Err(PathNormalizeError::EmptySegment);
    }
    if input.is_empty() || input == "/" {
        return Ok("/".to_owned());
    }
    let trimmed = input
        .strip_prefix('/')
        .unwrap_or(input)
        .strip_suffix('/')
        .unwrap_or_else(|| input.strip_prefix('/').unwrap_or(input));
    if trimmed.is_empty() {
        return Ok("/".to_owned());
    }
    for segment in trimmed.split('/') {
        if segment.is_empty() {
            return Err(PathNormalizeError::EmptySegment);
        }
        if segment == "." || segment == ".." {
            return Err(PathNormalizeError::DotSegment);
        }
    }
    Ok(format!("/{trimmed}"))
}

/// Result of resolving a request path to its matching ancestor chain of
/// canonical repository entities, ordered from longest prefix down to root
/// `Repository::"/"` (ADR-CPS-01).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AncestorResolution {
    /// Canonical repository chain from longest matching prefix down to root.
    Resolved(Vec<SaturnEUid>),
    /// Request path is invalid or root `Repository::"/"` is absent (fail-closed).
    Missing,
}

impl AncestorResolution {
    pub fn is_resolvable(&self) -> bool {
        matches!(self, Self::Resolved(_))
    }

    pub fn would_deny(&self) -> bool {
        !self.is_resolvable()
    }

    pub fn resources(&self) -> Option<&[SaturnEUid]> {
        match self {
            Self::Resolved(chain) => Some(chain.as_slice()),
            Self::Missing => None,
        }
    }
}

fn resolve_ancestor_resources_counted(
    path: &str,
    store: &EntityStore,
) -> (AncestorResolution, usize) {
    let Ok(canonical) = canonicalize_request_path(path) else {
        return (AncestorResolution::Missing, 0);
    };

    let mut chain = Vec::new();
    let mut probes = 0usize;

    if canonical != "/" {
        let mut cursor: &str = &canonical;
        while !cursor.is_empty() && cursor != "/" {
            probes += 1;
            if let Some(euid) = store.lookup_canonical_repo(cursor) {
                chain.push(euid);
            }
            match cursor.rfind('/') {
                Some(0) | None => break,
                Some(idx) => cursor = &cursor[..idx],
            }
        }
    }

    probes += 1;
    let Some(root) = store.lookup_canonical_repo("/") else {
        return (AncestorResolution::Missing, probes);
    };
    chain.push(root);

    (AncestorResolution::Resolved(chain), probes)
}

/// Resolve a request path to all matching canonical repository entities along
/// its ancestor chain from longest prefix to root `Repository::"/"` (ADR-CPS-01).
///
/// Performs at most `depth + 1` O(1) hash probes along path component
/// boundaries and fails closed (`Missing`) when the path is invalid or the root
/// repository entity is absent from `store`.
pub fn resolve_ancestor_resources(path: &str, store: &EntityStore) -> AncestorResolution {
    resolve_ancestor_resources_counted(path, store).0
}

/// Normalize a request path to the root repository entity identifier.
///
/// Pure O(1) mapping (ADR-UN-05): any legal request path (e.g. `/project`)
/// resolves to the single monorepo root repository `Repository::"/"`.
pub fn normalize_resource(_path: &str) -> Result<SaturnEUid, Box<ParseErrors>> {
    ROOT_REPOSITORY.parse().map_err(Box::new)
}

/// Whether the store contains the root repository entity.
pub fn root_repository_present(store: &EntityStore) -> bool {
    normalize_resource("/")
        .map(|root| store.contains_repository(&root))
        .unwrap_or(false)
}

/// Result of resolving a request path against the store (ADR-UN-05).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ResourceResolution {
    /// Root repository entity present; the normalized resource identifier.
    Resolved(SaturnEUid),
    /// Root repository entity absent from the store (fail-closed).
    Missing,
}

impl ResourceResolution {
    /// Whether the resource is resolvable (root repository present).
    pub fn is_resolvable(&self) -> bool {
        matches!(self, Self::Resolved(_))
    }

    /// Whether this resolution would deny (missing root repository).
    pub fn would_deny(&self) -> bool {
        !self.is_resolvable()
    }

    /// The normalized resource identifier, if resolvable.
    pub fn resource(&self) -> Option<&SaturnEUid> {
        match self {
            Self::Resolved(euid) => Some(euid),
            Self::Missing => None,
        }
    }
}

/// Resolve a request path to the root repository, checking presence in the store.
pub fn resolve_resource(path: &str, store: &EntityStore) -> ResourceResolution {
    match normalize_resource(path) {
        Ok(root) if store.contains_repository(&root) => ResourceResolution::Resolved(root),
        _ => ResourceResolution::Missing,
    }
}

/// Outcome of a resource enforcement decision, including whether a would-deny
/// record should be produced (ADR-UN-05).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ResourceDecision {
    /// The enforcement decision for the request.
    pub decision: EnforcementDecision,
    /// Whether the caller should record a would-deny log entry (shadow path).
    pub record_would_deny: bool,
}

/// Decide enforcement for a resource resolution (ADR-UN-05 fail-closed).
///
/// A missing root repository entity is treated as would-deny: `enforce` denies,
/// `shadow` allows but records, `off` allows.
pub fn decide_resource(
    enforcement: Enforcement,
    resolution: &ResourceResolution,
) -> ResourceDecision {
    let would_deny = resolution.would_deny();
    let decision = decide(enforcement, would_deny, false);
    let record_would_deny = enforcement.records_would_deny() && would_deny;
    ResourceDecision {
        decision,
        record_would_deny,
    }
}

#[cfg(test)]
mod tests {
    use cedar_policy::Context;

    use super::*;
    use crate::contract::policy::{
        context::CedarContext,
        entitystore::{EntityStore, generate_entity},
    };

    /// Default init product: unmodified `generate_entity` output for the root
    /// repository (matches `src/jupiter/utils/converter.rs` init path).
    fn default_store() -> EntityStore {
        let json = generate_entity(&["admin".to_string()], "/").expect("generate");
        serde_json::from_str(&json).expect("deserialize")
    }

    #[test]
    fn normalizes_request_path_to_root_repository() {
        let store = default_store();
        let resource = normalize_resource("/project").expect("normalize");
        assert_eq!(resource.to_string(), ROOT_REPOSITORY);
        assert!(root_repository_present(&store));
        assert!(matches!(
            resolve_resource("/project", &store),
            ResourceResolution::Resolved(_)
        ));
    }

    #[test]
    fn root_repository_attributes_complete() {
        let store = default_store();
        let value = serde_json::to_value(&store).expect("serialize");
        let repo = &value["repos"][ROOT_REPOSITORY];
        assert_eq!(repo["euid"], serde_json::json!(ROOT_REPOSITORY));
        assert_eq!(repo["is_private"], serde_json::json!(true));
        assert_eq!(repo["admins"], serde_json::json!("UserGroup::\"admin\""));
        assert_eq!(
            repo["maintainers"],
            serde_json::json!("UserGroup::\"matainer\"")
        );
        assert_eq!(repo["readers"], serde_json::json!("UserGroup::\"reader\""));
        assert_eq!(repo["parents"], serde_json::json!([]));
    }

    #[test]
    fn init_admin_allowed_on_root_repository() {
        let store = default_store();
        let context = CedarContext::new(store).expect("context");
        let admin: SaturnEUid = r#"User::"admin""#.parse().expect("admin");
        let resource = normalize_resource("/project").expect("normalize");
        assert!(
            context
                .is_authorized(
                    &admin,
                    r#"Action::"viewRepo""#.parse::<SaturnEUid>().unwrap(),
                    &resource,
                    Context::empty()
                )
                .is_ok()
        );
    }

    #[test]
    fn no_membership_principal_denied_on_private_root() {
        let store = default_store();
        let context = CedarContext::new(store).expect("context");
        let nobody: SaturnEUid = r#"User::"nobody""#.parse().expect("nobody");
        let resource = normalize_resource("/project").expect("normalize");
        assert!(
            context
                .is_authorized(
                    &nobody,
                    r#"Action::"viewRepo""#.parse::<SaturnEUid>().unwrap(),
                    &resource,
                    Context::empty()
                )
                .is_err()
        );
    }

    #[test]
    fn missing_root_repository_is_fail_closed() {
        let store = EntityStore::new();
        assert!(!root_repository_present(&store));
        let resolution = resolve_resource("/project", &store);
        assert!(matches!(resolution, ResourceResolution::Missing));
        assert!(resolution.would_deny());

        let enforce = decide_resource(Enforcement::Enforce, &resolution);
        assert_eq!(enforce.decision, EnforcementDecision::Deny);
        assert!(!enforce.record_would_deny);

        let shadow = decide_resource(Enforcement::Shadow, &resolution);
        assert_eq!(shadow.decision, EnforcementDecision::Allow);
        assert!(shadow.record_would_deny, "shadow must record would-deny");

        let off = decide_resource(Enforcement::Off, &resolution);
        assert_eq!(off.decision, EnforcementDecision::Allow);
        assert!(!off.record_would_deny);
    }

    fn store_with_repos(repo_paths: &[&str]) -> EntityStore {
        let mut repos = serde_json::Map::new();
        for p in repo_paths {
            let euid = format!("Repository::{p:?}");
            repos.insert(
                euid.clone(),
                serde_json::json!({
                    "euid": euid,
                    "is_private": true,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"matainer""#,
                    "readers": r#"UserGroup::"reader""#,
                    "parents": []
                }),
            );
        }
        let json = serde_json::json!({
            "users": {},
            "repos": repos,
            "user_groups": {
                r#"UserGroup::"admin""#: { "euid": r#"UserGroup::"admin""#, "parents": [] },
                r#"UserGroup::"matainer""#: { "euid": r#"UserGroup::"matainer""#, "parents": [] },
                r#"UserGroup::"reader""#: { "euid": r#"UserGroup::"reader""#, "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string();
        serde_json::from_str(&json).expect("deserialize store")
    }

    #[test]
    fn canonicalize_valid_paths() {
        assert_eq!(canonicalize_request_path("").expect("empty"), "/");
        assert_eq!(canonicalize_request_path("/").expect("root"), "/");
        assert_eq!(
            canonicalize_request_path("/project/a").expect("canonical"),
            "/project/a"
        );
        assert_eq!(
            canonicalize_request_path("/project/a/").expect("trailing slash"),
            "/project/a"
        );
        assert_eq!(
            canonicalize_request_path("project/a").expect("no leading slash"),
            "/project/a"
        );
        assert_eq!(
            canonicalize_request_path("project/a/").expect("no leading with trailing"),
            "/project/a"
        );
        assert_eq!(
            canonicalize_request_path("/a/b/c").expect("nested"),
            "/a/b/c"
        );
    }

    #[test]
    fn canonicalize_rejects_traversal_and_control_chars() {
        for bad in [
            "//",
            "/a//b",
            "a//b",
            "/project/a//",
            ".",
            "/.",
            "/a/./b",
            "..",
            "/..",
            "/a/../b",
            "../secret",
            "/a\0b",
            "/a\nb",
            "/a\rb",
            "/a\x1fb",
        ] {
            assert!(
                canonicalize_request_path(bad).is_err(),
                "expected PathNormalizeError for {bad:?}"
            );
        }
    }

    #[test]
    fn resolve_ancestor_chain_order() {
        let store = store_with_repos(&["/", "/a", "/a/b/c"]);
        let resolved = resolve_ancestor_resources("/a/b/c/d/file.rs", &store);
        let chain: Vec<String> = resolved
            .resources()
            .expect("resolved chain")
            .iter()
            .map(ToString::to_string)
            .collect();
        assert_eq!(
            chain,
            vec![
                r#"Repository::"/a/b/c""#.to_owned(),
                r#"Repository::"/a""#.to_owned(),
                r#"Repository::"/""#.to_owned(),
            ]
        );
    }

    #[test]
    fn resolve_ancestor_respects_component_boundary_app2() {
        let store = store_with_repos(&["/", "/app"]);
        let resolved = resolve_ancestor_resources("/app2/foo", &store);
        let chain: Vec<String> = resolved
            .resources()
            .expect("resolved chain")
            .iter()
            .map(ToString::to_string)
            .collect();
        assert_eq!(chain, vec![r#"Repository::"/""#.to_owned()]);
    }

    #[test]
    fn resolve_ancestor_64_depth_bounded_probes() {
        let store = store_with_repos(&["/", "/s1", "/s1/s2/s3"]);
        let depth = 64usize;
        let deep_path = format!(
            "/{}",
            (1..=depth)
                .map(|i| format!("s{i}"))
                .collect::<Vec<_>>()
                .join("/")
        );
        let (resolution, probes) = resolve_ancestor_resources_counted(&deep_path, &store);
        assert!(resolution.is_resolvable());
        assert!(
            probes <= depth + 1,
            "expected at most {} hash probes for depth {depth}, got {probes}",
            depth + 1
        );
        let chain: Vec<String> = resolution
            .resources()
            .expect("resolved chain")
            .iter()
            .map(ToString::to_string)
            .collect();
        assert_eq!(
            chain,
            vec![
                r#"Repository::"/s1/s2/s3""#.to_owned(),
                r#"Repository::"/s1""#.to_owned(),
                r#"Repository::"/""#.to_owned(),
            ]
        );
    }

    #[test]
    fn resolve_ancestor_invalid_path_missing() {
        let store = store_with_repos(&["/", "/project"]);
        for bad in ["/project/../etc", "/a//b", "/a/./b", "/a\0b"] {
            let res = resolve_ancestor_resources(bad, &store);
            assert_eq!(res, AncestorResolution::Missing, "input {bad:?}");
            assert!(res.would_deny());
        }
    }

    #[test]
    fn resolve_ancestor_missing_root_fail_closed() {
        let store = store_with_repos(&["/project/a"]);
        let res = resolve_ancestor_resources("/project/a/file.rs", &store);
        assert_eq!(res, AncestorResolution::Missing);
        assert!(res.would_deny());
        assert!(res.resources().is_none());
    }
}
