//! ServingDescriptor construction via the shared `mst2-codec` (spec 03).

use mst2_codec::descriptor::ServingDescriptor;
use uuid::Uuid;

use crate::{
    ceres::snapshot::{
        error::{SnapshotError, SnapshotErrorCode},
        view::SnapshotView,
    },
    config::Mst2Config,
};

/// A codec-built descriptor plus its derived snapshot id, ready to serve.
#[derive(Debug, Clone)]
pub struct BuiltDescriptor {
    /// Canonical byte-level descriptor (snapshot_id is derived from these).
    pub descriptor: ServingDescriptor,
    /// JSON form per spec 03 §2 (instance_id as UUID string).
    pub instance_id: String,
    pub snapshot_id: String,
    pub metadata_root: String,
}

/// Build the descriptor for `view` limited to `scope` (which must be a
/// directory of the view). `metadata_root` is the MTP2 page id of the scope
/// root directory (built from the fixed tree by the caller).
pub fn build(
    cfg: &Mst2Config,
    view: &SnapshotView,
    scope: &str,
    metadata_root: [u8; 32],
) -> Result<BuiltDescriptor, SnapshotError> {
    let instance_str = cfg.instance_uuid.as_deref().ok_or_else(|| {
        SnapshotError::new(
            SnapshotErrorCode::Internal,
            "[mst2].instance_uuid is required when mst2 is enabled",
        )
    })?;
    let uuid = Uuid::parse_str(instance_str).map_err(|e| {
        SnapshotError::new(
            SnapshotErrorCode::Internal,
            format!("[mst2].instance_uuid is not a valid UUID: {e}"),
        )
    })?;
    // view_id "sha256:<hex>" -> 32 bytes for the descriptor digest field.
    let view_hex = view.view_id.strip_prefix("sha256:").ok_or_else(|| {
        SnapshotError::new(SnapshotErrorCode::Internal, "view_id must be sha256:<hex>")
    })?;
    let mut view_digest = [0u8; 32];
    for i in 0..32 {
        view_digest[i] = u8::from_str_radix(&view_hex[2 * i..2 * i + 2], 16).map_err(|e| {
            SnapshotError::new(SnapshotErrorCode::Internal, format!("view_id hex: {e}"))
        })?;
    }
    let descriptor = ServingDescriptor {
        instance_uuid: *uuid.as_bytes(),
        namespace_view_id: view_digest,
        scope: scope.to_string(),
        metadata_root,
    };
    let snapshot_id = descriptor.snapshot_id().map_err(|e| {
        SnapshotError::new(
            SnapshotErrorCode::Internal,
            format!("descriptor encode failed: {e}"),
        )
    })?;
    Ok(BuiltDescriptor {
        descriptor,
        instance_id: instance_str.to_string(),
        snapshot_id: format!("sha256:{}", crate::ceres::snapshot::view::hex(&snapshot_id)),
        metadata_root: format!(
            "sha256:{}",
            crate::ceres::snapshot::view::hex(&metadata_root)
        ),
    })
}

/// Internal attestation, intentionally absent from the closed capabilities JSON.
/// A canonical view without its verified binding set is not serviceable.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct NamespaceReadiness {
    pub bindings: bool,
    pub immutable_release: bool,
}

pub(crate) fn build_composite(
    cfg: &Mst2Config,
    view: &mst2_codec::namespace::NamespaceView,
    scope: &str,
    metadata_root: [u8; 32],
    readiness: NamespaceReadiness,
) -> Result<BuiltDescriptor, SnapshotError> {
    if !readiness.bindings
        || !readiness.immutable_release
        || view.overrides_root().is_some()
        || cfg.instance_uuid.as_deref() != Some(view.instance_id())
    {
        return Err(SnapshotError::new(
            SnapshotErrorCode::SnapshotNotReady,
            "namespace attestation incomplete",
        ));
    }
    let fixed = SnapshotView {
        view_id: format!("sha256:{}", hex::encode(view.id())),
        commit_oid: view.native().commit_oid().into(),
        root_tree_oid: view.native().root_tree_oid().into(),
    };
    build(cfg, &fixed, scope, metadata_root)
}

#[cfg(test)]
mod tests {
    use mst2_codec::namespace::{NamespaceView, SourceSnapshot};

    use super::*;

    #[test]
    fn ns_02_only_fully_attested_composite_descriptors_are_servable() {
        let instance = "11111111-1111-4111-8111-111111111111";
        let cfg = Mst2Config {
            instance_uuid: Some(instance.into()),
            ..Default::default()
        };
        let source =
            SourceSnapshot::new(instance.into(), "/".into(), "a".repeat(40), "b".repeat(40))
                .unwrap();
        let view = NamespaceView::new(instance.into(), source, [1; 32], None).unwrap();
        for bindings in [true, false] {
            for immutable_release in [true, false] {
                let gates = NamespaceReadiness {
                    bindings,
                    immutable_release,
                };
                let result = build_composite(&cfg, &view, "/scope", [2; 32], gates);
                if bindings && immutable_release {
                    let descriptor = result.unwrap();
                    assert_eq!(descriptor.descriptor.namespace_view_id, view.id());
                    assert_ne!(
                        descriptor.snapshot_id,
                        build_composite(&cfg, &view, "/", [2; 32], gates)
                            .unwrap()
                            .snapshot_id
                    );
                } else {
                    assert_eq!(
                        result.unwrap_err().code,
                        SnapshotErrorCode::SnapshotNotReady
                    );
                }
            }
        }
    }
}
