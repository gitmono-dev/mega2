//! Disposable directory-window hints. The client expands members into
//! ordinary exact requests. No identifiers here are serving credentials.

use mst2_codec::{descriptor::METADATA_CODEC, metapage::Entry};
use serde::Serialize;

use super::{
    error::{SnapshotError, SnapshotErrorCode},
    scheduler::{MAX_BATCH_BYTES, MAX_ITEMS},
    view::{abs_view_path, hex, validate_scope_relative_path},
};

#[derive(Debug, Serialize)]
pub struct Member {
    pub path: String,
    expected_digest: String,
}

#[derive(Debug, Serialize)]
pub struct RegionHint {
    pub directory_root: String,
    pub codec: u16,
    pub build_state: &'static str,
    pub bytes: u64,
    pub members: Vec<Member>,
}

/// Small files only. Larger files still use the normal chunk-map path.
/// No traversal of children, content reads, region storage or cache keys.
pub fn catalog<'a>(
    directory: &str,
    root: &[u8; 32],
    entries: impl IntoIterator<Item = &'a Entry>,
) -> Result<Vec<RegionHint>, SnapshotError> {
    validate_scope_relative_path(directory)?;
    let mut regions: Vec<RegionHint> = Vec::new();
    for entry in entries {
        if entry.is_dir() || entry.size > 256 * 1024 {
            continue;
        }
        let invalid = || {
            SnapshotError::new(
                SnapshotErrorCode::IntegrityError,
                "invalid fixed directory member",
            )
        };
        let name = std::str::from_utf8(&entry.name).map_err(|_| invalid())?;
        if name.is_empty() || name.contains('/') {
            return Err(invalid());
        }
        let path = abs_view_path(directory, &format!("/{name}"));
        validate_scope_relative_path(&path)?;
        let hint = match regions.last_mut() {
            Some(hint)
                if hint.members.len() < MAX_ITEMS
                    && entry.size <= MAX_BATCH_BYTES as u64 - hint.bytes =>
            {
                hint
            }
            _ => {
                regions.push(RegionHint {
                    directory_root: format!("sha256:{}", hex(root)),
                    codec: METADATA_CODEC,
                    build_state: "ready",
                    bytes: 0,
                    members: Vec::new(),
                });
                regions.last_mut().ok_or_else(invalid)?
            }
        };
        hint.bytes += entry.size;
        hint.members.push(Member {
            path,
            expected_digest: format!("sha256:{}", hex(&entry.content_id)),
        });
    }
    Ok(regions)
}

#[cfg(test)]
mod tests {
    use mst2_codec::metapage::{EntryKind, Page, page_id};

    use super::*;
    use crate::{
        ceres::snapshot::{descriptor, view::SnapshotView},
        config::Mst2Config,
    };

    #[test]
    fn advisory_regions_are_fixed_bounded_and_outside_identity() {
        let entries: Vec<_> = (0..65)
            .map(|i| {
                Entry::file(
                    EntryKind::Regular,
                    format!("f{i:02}").as_bytes(),
                    256 * 1024,
                    [i; 32],
                )
            })
            .collect();
        let root = page_id(&Page::build(&entries).unwrap());
        let view = SnapshotView::from_commit("abc", "def");
        let mut config = Mst2Config {
            instance_uuid: Some(uuid::Uuid::new_v4().to_string()),
            ..Default::default()
        };
        let before = descriptor::build(&config, &view, "/", root).unwrap();
        config.region_hints_enabled = true;
        let hints = catalog("/", &root, &entries).unwrap();
        assert_eq!(hints.len(), 3);
        assert_eq!(hints[0].bytes, 8 * 1024 * 1024);
        assert_eq!(hints[0].members.len(), 32);
        assert_eq!(hints[2].members[0].path, "/f64");
        assert!(
            hints
                .iter()
                .all(|h| h.directory_root == format!("sha256:{}", hex(&root))
                    && h.build_state == "ready"
                    && h.codec == 1)
        );
        let json = serde_json::to_string(&hints).unwrap();
        assert!(!json.contains("namespace_view") && !json.contains("region_id"));
        let after = descriptor::build(&config, &view, "/", root).unwrap();
        assert_eq!(before.descriptor, after.descriptor);
        assert_eq!(before.snapshot_id, after.snapshot_id);
    }

    #[test]
    fn invalid_members_fail_closed_and_directories_are_never_expanded() {
        for name in ["..", "dir/name", ".", ""] {
            let file = Entry::file(EntryKind::Regular, name.as_bytes(), 1, [1; 32]);
            assert!(catalog("/scope", &[0; 32], &[file]).is_err());
        }
        let dir = Entry::dir(b"child", [1; 32]);
        let big = Entry::file(EntryKind::Regular, b"big", 262145, [2; 32]);
        assert!(catalog("/scope", &[0; 32], &[dir, big]).unwrap().is_empty());
    }
}
