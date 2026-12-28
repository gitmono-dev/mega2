//! Composed-scope publication identity and binding canonicalization (Spec 09 §§2, 7).
//!
//! Decouples the publication identity key for native scopes versus composed
//! scopes (native monorepo root + ordered bound external/historical sources or
//! subpaths) so distinct compositions (`A + B` vs `A + C`) never share a
//! publication sequence even when `A`'s commit and native sequence are equal.
//! Designed alongside [`crate::ceres::snapshot::descriptor`] and
//! [`crate::ceres::snapshot::namespace`] so `#18`'s `FixedNamespaceIndex`
//! integrates without schema churn.

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::ceres::snapshot::{
    error::{SnapshotError, SnapshotErrorCode},
    namespace::{BindingPolicy, FixedBinding, SourceKind},
};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ComposedSourceKind {
    Native,
    Import,
}

impl From<SourceKind> for ComposedSourceKind {
    fn from(kind: SourceKind) -> Self {
        match kind {
            SourceKind::Native => Self::Native,
            SourceKind::Import => Self::Import,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ComposedBindingPolicy {
    Mutable,
    ImmutableRelease,
}

impl From<BindingPolicy> for ComposedBindingPolicy {
    fn from(policy: BindingPolicy) -> Self {
        match policy {
            BindingPolicy::Mutable => Self::Mutable,
            BindingPolicy::ImmutableRelease => Self::ImmutableRelease,
        }
    }
}

/// Canonical pinned source entry participating in a composed snapshot scope.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ComposedSourceBinding {
    pub mount_path: String,
    pub source_kind: ComposedSourceKind,
    pub source_id: String,
    #[serde(default)]
    pub source_subpath: String,
    pub pinned_commit: String,
    #[serde(default = "default_binding_policy")]
    pub policy: ComposedBindingPolicy,
}

fn default_binding_policy() -> ComposedBindingPolicy {
    ComposedBindingPolicy::Mutable
}

impl ComposedSourceBinding {
    /// Normalize and validate one bound source descriptor.
    pub fn normalized(mut self) -> Result<Self, SnapshotError> {
        let mount = self.mount_path.trim().trim_end_matches('/');
        if mount.is_empty()
            || !mount.starts_with('/')
            || mount.contains("..")
            || mount.contains("//")
        {
            return Err(SnapshotError::new(
                SnapshotErrorCode::ScopeInvalid,
                format!("invalid composed source mount_path {:?}", self.mount_path),
            ));
        }
        self.mount_path = mount.to_owned();
        if self.source_id.trim().is_empty() {
            return Err(SnapshotError::new(
                SnapshotErrorCode::ScopeInvalid,
                "composed source_id must not be empty",
            ));
        }
        self.source_id = self.source_id.trim().to_owned();
        let sub = self.source_subpath.trim().trim_matches('/');
        if sub.contains("..") || sub.contains("//") {
            return Err(SnapshotError::new(
                SnapshotErrorCode::ScopeInvalid,
                format!("invalid composed source_subpath {:?}", self.source_subpath),
            ));
        }
        self.source_subpath = sub.to_owned();
        if self.pinned_commit.trim().is_empty() {
            return Err(SnapshotError::new(
                SnapshotErrorCode::ScopeInvalid,
                "composed pinned_commit must not be empty",
            ));
        }
        self.pinned_commit = self.pinned_commit.trim().to_owned();
        Ok(self)
    }
}

/// Persistent publication identity for either a pure native scope or a
/// composed multi-source scope.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ScopePublicationIdentity {
    Native {
        scope: String,
        root_commit: String,
        sequence: i64,
        epoch: i64,
    },
    Composed {
        scope: String,
        native_commit: String,
        native_sequence: i64,
        bindings: Vec<ComposedSourceBinding>,
    },
}

impl ScopePublicationIdentity {
    /// Construct and canonicalize a composed-scope identity.
    pub fn new_composed(
        scope: impl Into<String>,
        native_commit: impl Into<String>,
        native_sequence: i64,
        bindings: Vec<ComposedSourceBinding>,
    ) -> Result<Self, SnapshotError> {
        let scope = scope.into();
        mst2_codec::descriptor::validate_scope(&scope)
            .map_err(|e| SnapshotError::new(SnapshotErrorCode::ScopeInvalid, e.to_string()))?;
        let native_commit = native_commit.into();
        if native_commit.trim().is_empty() || native_sequence < 0 {
            return Err(SnapshotError::new(
                SnapshotErrorCode::InvalidRequest,
                "composed native baseline must have non-empty commit and non-negative sequence",
            ));
        }
        let mut normalized = Vec::with_capacity(bindings.len());
        for binding in bindings {
            normalized.push(binding.normalized()?);
        }
        normalized.sort();
        for pair in normalized.windows(2) {
            if pair[0].mount_path == pair[1].mount_path {
                return Err(SnapshotError::new(
                    SnapshotErrorCode::Conflict,
                    format!("duplicate composed mount_path {:?}", pair[0].mount_path),
                ));
            }
        }
        Ok(Self::Composed {
            scope,
            native_commit,
            native_sequence,
            bindings: normalized,
        })
    }

    /// Adapter from `#18`'s [`FixedBinding`] slice to composed publication identity.
    pub fn from_fixed_bindings<S>(
        scope: impl Into<String>,
        native_commit: impl Into<String>,
        native_sequence: i64,
        bindings: &[FixedBinding<S>],
        mut source_identity: impl FnMut(&FixedBinding<S>) -> Result<(String, String), SnapshotError>,
    ) -> Result<Self, SnapshotError> {
        let mut mapped = Vec::with_capacity(bindings.len());
        for binding in bindings {
            let (source_id, pinned_commit) = source_identity(binding)?;
            mapped.push(ComposedSourceBinding {
                mount_path: binding.mount_path.clone(),
                source_kind: binding.source_kind.into(),
                source_id,
                source_subpath: binding.source_subpath.clone(),
                pinned_commit,
                policy: binding.policy.into(),
            });
        }
        Self::new_composed(scope, native_commit, native_sequence, mapped)
    }

    pub fn scope(&self) -> &str {
        match self {
            Self::Native { scope, .. } | Self::Composed { scope, .. } => scope,
        }
    }

    /// Deterministic domain-separated SHA-256 identity (`sha256:<64 hex>`).
    pub fn identity_digest(&self) -> String {
        let mut hash = Sha256::new();
        match self {
            Self::Native {
                scope,
                root_commit,
                sequence,
                epoch,
            } => {
                hash.update(b"mega.mst2.scope-publication-identity.native.v1\0");
                hash_field(&mut hash, scope.as_bytes());
                hash_field(&mut hash, root_commit.as_bytes());
                hash.update(sequence.to_le_bytes());
                hash.update(epoch.to_le_bytes());
            }
            Self::Composed {
                scope,
                native_commit,
                native_sequence,
                bindings,
            } => {
                hash.update(b"mega.mst2.scope-publication-identity.composed.v1\0");
                hash_field(&mut hash, scope.as_bytes());
                hash_field(&mut hash, native_commit.as_bytes());
                hash.update(native_sequence.to_le_bytes());
                hash.update((bindings.len() as u64).to_le_bytes());
                for b in bindings {
                    hash_field(&mut hash, b.mount_path.as_bytes());
                    let kind_tag: &[u8] = match b.source_kind {
                        ComposedSourceKind::Native => b"native",
                        ComposedSourceKind::Import => b"import",
                    };
                    hash_field(&mut hash, kind_tag);
                    hash_field(&mut hash, b.source_id.as_bytes());
                    hash_field(&mut hash, b.source_subpath.as_bytes());
                    hash_field(&mut hash, b.pinned_commit.as_bytes());
                    let policy_tag: &[u8] = match b.policy {
                        ComposedBindingPolicy::Mutable => b"mutable",
                        ComposedBindingPolicy::ImmutableRelease => b"immutable_release",
                    };
                    hash_field(&mut hash, policy_tag);
                }
            }
        }
        format!("sha256:{}", hex::encode(hash.finalize()))
    }

    /// Canonical serialized JSON stored alongside `composed_id` in PostgreSQL.
    pub fn canonical_composition_json(&self) -> serde_json::Value {
        match self {
            Self::Native {
                scope,
                root_commit,
                sequence,
                epoch,
            } => serde_json::json!({
                "kind": "native",
                "scope": scope,
                "root_commit": root_commit,
                "sequence": sequence,
                "epoch": epoch,
            }),
            Self::Composed {
                scope,
                native_commit,
                native_sequence,
                bindings,
            } => serde_json::json!({
                "kind": "composed",
                "scope": scope,
                "native_commit": native_commit,
                "native_sequence": native_sequence,
                "bindings": bindings,
            }),
        }
    }
}

fn hash_field(hash: &mut Sha256, bytes: &[u8]) {
    hash.update((bytes.len() as u64).to_le_bytes());
    hash.update(bytes);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn binding(mount: &str, source_id: &str, commit: &str) -> ComposedSourceBinding {
        ComposedSourceBinding {
            mount_path: mount.to_owned(),
            source_kind: ComposedSourceKind::Import,
            source_id: source_id.to_owned(),
            source_subpath: String::new(),
            pinned_commit: commit.to_owned(),
            policy: ComposedBindingPolicy::ImmutableRelease,
        }
    }

    #[test]
    fn composed_identity_canonicalizes_and_separates_ab_vs_ac() {
        let ab = ScopePublicationIdentity::new_composed(
            "/",
            "commit-a",
            7,
            vec![
                binding("/vendor/z", "repo-z", "commit-z"),
                binding("/vendor/b/", "repo-b", "commit-b"),
            ],
        )
        .unwrap();
        let ab_reordered = ScopePublicationIdentity::new_composed(
            "/",
            "commit-a",
            7,
            vec![
                binding("/vendor/b", "repo-b", "commit-b"),
                binding("/vendor/z", "repo-z", "commit-z"),
            ],
        )
        .unwrap();
        let ac = ScopePublicationIdentity::new_composed(
            "/",
            "commit-a",
            7,
            vec![
                binding("/vendor/b", "repo-c", "commit-c"),
                binding("/vendor/z", "repo-z", "commit-z"),
            ],
        )
        .unwrap();
        assert_eq!(ab.identity_digest(), ab_reordered.identity_digest());
        assert_ne!(ab.identity_digest(), ac.identity_digest());
    }

    #[test]
    fn fixed_bindings_adapter_builds_composed_identity() {
        let fixed = vec![FixedBinding {
            mount_path: "/deps/libfoo".to_owned(),
            source: ("libfoo".to_owned(), "deadbeef".to_owned()),
            source_kind: SourceKind::Import,
            source_subpath: "src".to_owned(),
            policy: BindingPolicy::ImmutableRelease,
        }];
        let composed =
            ScopePublicationIdentity::from_fixed_bindings("/", "root-1", 3, &fixed, |b| {
                Ok(b.source.clone())
            })
            .unwrap();
        assert!(composed.identity_digest().starts_with("sha256:"));
        assert_eq!(composed.scope(), "/");
    }
}
