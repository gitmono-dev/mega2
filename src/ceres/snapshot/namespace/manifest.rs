//! Derive the canonical binding radix root from the retained binding set.
//! No mutable ref or repository path participates in a fixed view identity.
use std::collections::BTreeMap;

use mst2_codec::namespace::{
    NamespaceBinding, NamespaceView, SourceSnapshot,
    radix::{
        empty_root,
        index::{IndexError, IndexResult, NodeStore, RadixIndex},
    },
};

use super::{BindingPolicy, NamespaceError};
use crate::ceres::snapshot::error::{SnapshotError, SnapshotErrorCode};

#[derive(Default)]
struct Nodes(BTreeMap<[u8; 32], Vec<u8>>);

impl NodeStore for Nodes {
    fn read(&mut self, id: &[u8; 32]) -> IndexResult<Vec<u8>> {
        self.0
            .get(id)
            .cloned()
            .ok_or_else(|| IndexError::Store("missing binding node".into()))
    }
    fn insert(&mut self, id: &[u8; 32], bytes: &[u8]) -> IndexResult<()> {
        if self.0.get(id).is_some_and(|old| old != bytes) {
            return Err(IndexError::Store("conflicting binding node".into()));
        }
        self.0.insert(*id, bytes.to_vec());
        Ok(())
    }
}

fn invalid(e: impl std::fmt::Display) -> SnapshotError {
    SnapshotError::new(SnapshotErrorCode::IntegrityError, e.to_string())
}

pub(crate) fn canonical_view(
    instance: &str,
    native: SourceSnapshot,
    bindings: &[NamespaceBinding],
) -> Result<NamespaceView, NamespaceError> {
    let mut paths = BTreeMap::new();
    for binding in bindings {
        if paths.insert(binding.mount_path(), binding.id()).is_some() {
            return Err(NamespaceError::DuplicateMount(binding.mount_path().into()));
        }
    }
    let mut nodes = Nodes::default();
    let mut index = RadixIndex::new(&mut nodes);
    let mut root = empty_root();
    for (path, id) in paths {
        root = index.update(&root, path, Some(id)).map_err(invalid)?;
    }
    Ok(NamespaceView::new(instance.to_owned(), native, root, None).map_err(invalid)?)
}

fn contains(parent: &str, path: &str) -> bool {
    parent == "/"
        || parent == path
        || path
            .strip_prefix(parent)
            .is_some_and(|suffix| suffix.starts_with('/'))
}

/// Replacing, removing or overlaying a pinned subtree changes its release.
/// Also disallow a new mutable override within a release at initial publication.
pub(crate) fn protect_releases(
    old: &[NamespaceBinding],
    new: &[NamespaceBinding],
) -> Result<(), NamespaceError> {
    for pin in old
        .iter()
        .chain(new)
        .filter(|b| b.policy() == BindingPolicy::ImmutableRelease)
    {
        let mount = pin.mount_path();
        if !new.contains(pin)
            || new
                .iter()
                .any(|b| b != pin && contains(mount, b.mount_path()))
        {
            return Err(NamespaceError::ImmutableRelease(mount.into()));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    const ID: &str = "11111111-1111-4111-8111-111111111111";
    fn source(c: &str) -> SourceSnapshot {
        SourceSnapshot::new(ID.into(), "/".into(), c.repeat(40), "b".repeat(40)).unwrap()
    }
    fn bind(path: &str, policy: BindingPolicy) -> NamespaceBinding {
        NamespaceBinding::new(path.into(), source("c"), "src".into(), policy).unwrap()
    }
    #[test]
    fn ns_01_codec_identity_is_order_independent_and_pins_policy_revision_and_mount() {
        let a = bind("/a", BindingPolicy::Mutable);
        let b = bind("/b", BindingPolicy::ImmutableRelease);
        let id =
            |bindings: &[NamespaceBinding]| canonical_view(ID, source("a"), bindings).unwrap().id();
        assert_eq!(id(&[a.clone(), b.clone()]), id(&[b.clone(), a.clone()]));
        for changed in [
            bind("/a", BindingPolicy::ImmutableRelease),
            bind("/other", BindingPolicy::Mutable),
            NamespaceBinding::new(
                "/a".into(),
                source("d"),
                "src".into(),
                BindingPolicy::Mutable,
            )
            .unwrap(),
            NamespaceBinding::new(
                "/a".into(),
                source("c"),
                "lib".into(),
                BindingPolicy::Mutable,
            )
            .unwrap(),
        ] {
            assert_ne!(id(std::slice::from_ref(&a)), id(&[changed]));
        }
        assert!(matches!(
            canonical_view(ID, source("a"), &[a.clone(), a]),
            Err(NamespaceError::DuplicateMount(_))
        ));
    }
    #[test]
    fn ns_02_release_cannot_be_removed_rebound_or_overlaid() {
        let pin = bind("/v1", BindingPolicy::ImmutableRelease);
        let old = std::slice::from_ref(&pin);
        assert!(protect_releases(old, &[]).is_err());
        assert!(protect_releases(old, &[bind("/v1", BindingPolicy::Mutable)]).is_err());
        assert!(
            protect_releases(old, &[pin.clone(), bind("/v1/x", BindingPolicy::Mutable)]).is_err()
        );
        protect_releases(old, &[pin.clone(), bind("/v10", BindingPolicy::Mutable)]).unwrap();
    }
}
