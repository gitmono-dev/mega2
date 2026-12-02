//! Request-level authorization scope narrowing primitives (ADR-CPS-02, CPS-03).
//!
//! `RequestScope` represents an optional per-request restriction (such as a
//! delegated bot grant intersecting allowed actions and canonical path
//! prefixes). All empty or malformed inputs fail closed.

use std::collections::HashSet;

use crate::contract::policy::{
    ActionEnum,
    resource::{PathNormalizeError, canonicalize_request_path},
};

/// A validated canonical repository path prefix (`"/"` or `"/<seg>[/<seg>...]"`),
/// constructed exclusively through [`canonicalize_request_path`].
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CanonicalPathPrefix(String);

impl CanonicalPathPrefix {
    /// Parse and canonicalize a path prefix (fail-closed on illegal segments or
    /// control characters).
    pub fn new(input: &str) -> Result<Self, PathNormalizeError> {
        canonicalize_request_path(input).map(Self)
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    /// Component-boundary prefix check against an already canonicalized path.
    ///
    /// `"/app"` matches `"/app"` and `"/app/foo"`, but does **not** match
    /// `"/app2"` or `"/app2/foo"`. `"/"` matches every canonical `/`-prefixed
    /// path.
    pub fn matches_canonical_path(&self, canonical_path: &str) -> bool {
        if !canonical_path.starts_with('/') {
            return false;
        }
        if self.0 == "/" {
            return true;
        }
        canonical_path == self.0
            || canonical_path
                .strip_prefix(self.0.as_str())
                .is_some_and(|rest| rest.starts_with('/'))
    }

    /// Canonicalize `path` and test whether it falls within this prefix on a
    /// component boundary. Invalid paths fail closed (`false`).
    pub fn matches_path(&self, path: &str) -> bool {
        let Ok(canonical) = canonicalize_request_path(path) else {
            return false;
        };
        self.matches_canonical_path(&canonical)
    }
}

/// Optional per-request scope restriction applied before Cedar evaluation.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum RequestScope {
    /// No request-level narrowing (standard human session / PAT path).
    #[default]
    Unconstrained,
    /// Action and path-prefix allowlist intersection (fail-closed on empty sets
    /// or non-matching component boundaries).
    Restricted {
        allowed_actions: HashSet<ActionEnum>,
        allowed_path_prefixes: Vec<CanonicalPathPrefix>,
    },
}

impl RequestScope {
    /// Construct a restricted scope from explicit allowed actions and path
    /// prefixes.
    pub fn restricted(
        allowed_actions: HashSet<ActionEnum>,
        allowed_path_prefixes: Vec<CanonicalPathPrefix>,
    ) -> Self {
        Self::Restricted {
            allowed_actions,
            allowed_path_prefixes,
        }
    }

    /// Returns `true` iff `action` on `path` is permitted by this scope.
    ///
    /// Rejects non-canonicalizable paths fail-closed even for `Unconstrained`.
    pub fn allows(&self, action: ActionEnum, path: &str) -> bool {
        let Ok(canonical) = canonicalize_request_path(path) else {
            return false;
        };
        match self {
            Self::Unconstrained => true,
            Self::Restricted {
                allowed_actions,
                allowed_path_prefixes,
            } => {
                if !allowed_actions.contains(&action) || allowed_path_prefixes.is_empty() {
                    return false;
                }
                allowed_path_prefixes
                    .iter()
                    .any(|prefix| prefix.matches_canonical_path(&canonical))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_path_prefix_validates_and_rejects_illegal_paths() {
        assert_eq!(CanonicalPathPrefix::new("/").expect("root").as_str(), "/");
        assert_eq!(
            CanonicalPathPrefix::new("/app/")
                .expect("trailing")
                .as_str(),
            "/app"
        );
        assert_eq!(
            CanonicalPathPrefix::new("app/sub")
                .expect("relative")
                .as_str(),
            "/app/sub"
        );
        for bad in ["/a//b", "/a/../b", "/a/./b", "/a\0b"] {
            assert!(
                CanonicalPathPrefix::new(bad).is_err(),
                "expected error for {bad:?}"
            );
        }
    }

    #[test]
    fn unconstrained_allows_valid_action_and_canonical_path() {
        let scope = RequestScope::Unconstrained;
        assert!(scope.allows(ActionEnum::PushRepo, "/"));
        assert!(scope.allows(ActionEnum::EditChangeList, "/project/a/src"));
        assert!(scope.allows(ActionEnum::ViewRepo, "/project/a/"));
        assert!(!scope.allows(ActionEnum::PushRepo, "/project/../escape"));
    }

    #[test]
    fn restricted_allows_matching_action_and_component_boundary_prefix() {
        let scope = RequestScope::restricted(
            HashSet::from([ActionEnum::PushRepo, ActionEnum::EditChangeList]),
            vec![CanonicalPathPrefix::new("/app").expect("prefix")],
        );
        assert!(scope.allows(ActionEnum::PushRepo, "/app"));
        assert!(scope.allows(ActionEnum::PushRepo, "/app/"));
        assert!(scope.allows(ActionEnum::EditChangeList, "/app/sub/file.rs"));
    }

    #[test]
    fn restricted_denies_app2_for_app_prefix() {
        let scope = RequestScope::restricted(
            HashSet::from([ActionEnum::PushRepo]),
            vec![CanonicalPathPrefix::new("/app").expect("prefix")],
        );
        assert!(!scope.allows(ActionEnum::PushRepo, "/app2"));
        assert!(!scope.allows(ActionEnum::PushRepo, "/app2/foo"));
        assert!(!scope.allows(ActionEnum::PushRepo, "/"));
    }

    #[test]
    fn restricted_denies_unlisted_action() {
        let scope = RequestScope::restricted(
            HashSet::from([ActionEnum::ViewRepo]),
            vec![CanonicalPathPrefix::new("/").expect("root")],
        );
        assert!(scope.allows(ActionEnum::ViewRepo, "/project/a"));
        assert!(!scope.allows(ActionEnum::PushRepo, "/project/a"));
        assert!(!scope.allows(ActionEnum::ApproveChangeList, "/project/a"));
    }

    #[test]
    fn restricted_empty_prefix_set_fails_closed() {
        let scope = RequestScope::restricted(HashSet::from([ActionEnum::ViewRepo]), vec![]);
        assert!(!scope.allows(ActionEnum::ViewRepo, "/"));
        assert!(!scope.allows(ActionEnum::ViewRepo, "/project/a"));
    }

    #[test]
    fn restricted_empty_action_set_fails_closed() {
        let scope = RequestScope::restricted(
            HashSet::new(),
            vec![CanonicalPathPrefix::new("/").expect("root")],
        );
        assert!(!scope.allows(ActionEnum::ViewRepo, "/"));
    }
}
