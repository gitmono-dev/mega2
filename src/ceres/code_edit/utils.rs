use std::{
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
    vec,
};

use git_internal::{
    hash::ObjectHash,
    internal::object::{
        commit::Commit,
        tree::{Tree, TreeItemMode},
    },
};

use crate::{
    callisto::mega_cl,
    ceres::{
        api_service::{ApiHandler, commit_ops, mono_api_service::MonoServiceLogic},
        model::change_list::ClDiffFile,
    },
    common::{errors::MegaError, utils::ZERO_ID},
    jupiter::storage::Storage,
};

pub async fn cl_files_list(
    old_files: Vec<(PathBuf, ObjectHash)>,
    new_files: Vec<(PathBuf, ObjectHash)>,
) -> Result<Vec<ClDiffFile>, MegaError> {
    let old_files: HashMap<PathBuf, ObjectHash> = old_files.into_iter().collect();
    let new_files: HashMap<PathBuf, ObjectHash> = new_files.into_iter().collect();
    let unions: HashSet<PathBuf> = old_files.keys().chain(new_files.keys()).cloned().collect();
    let mut res = vec![];
    for path in unions {
        let old_hash = old_files.get(&path);
        let new_hash = new_files.get(&path);
        match (old_hash, new_hash) {
            (None, None) => {}
            (None, Some(new)) => res.push(ClDiffFile::New(path, *new)),
            (Some(old), None) => res.push(ClDiffFile::Deleted(path, *old)),
            (Some(old), Some(new)) => {
                if old == new {
                    continue;
                } else {
                    res.push(ClDiffFile::Modified(path, *old, *new));
                }
            }
        }
    }

    // Sort the results
    res.sort_by(|a, b| {
        a.path()
            .cmp(b.path())
            .then_with(|| a.kind_weight().cmp(&b.kind_weight()))
    });
    Ok(res)
}

pub async fn get_repo_main_latest_commit(
    storage: &Storage,
    repo_path: &str,
) -> Result<Commit, MegaError> {
    let mono_storage = storage.mono_storage();
    let commit_hash = match mono_storage.get_main_ref(repo_path).await {
        Ok(Some(refs)) => refs.ref_commit_hash,
        _ => create_repo_commit(storage, repo_path).await?,
    };
    // Parse the tip commit under the configured object algorithm; the
    // thread-local reader panics on a SHA-256 identity.
    let kind = storage.config().monorepo.object_hash_kind()?;
    crate::jupiter::utils::converter::commit_from_mega_model_with_kind(
        mono_storage
            .get_commit_by_hash(&commit_hash)
            .await?
            .expect("can't fetch commit by hash"),
        kind,
    )
}

fn has_buck_root_markers(tree: &Tree) -> bool {
    let names: HashSet<_> = tree
        .tree_items
        .iter()
        .map(|item| item.name.as_str())
        .collect();
    let has_toolchains_dir = tree
        .tree_items
        .iter()
        .any(|item| item.mode == TreeItemMode::Tree && item.name == "toolchains");
    let has_buck_markers = names.contains(".buckroot") && names.contains(".buckconfig");
    has_toolchains_dir || has_buck_markers
}

#[cfg(test)]
fn path_has_repo_prefix(path: &str, repo_path: &str) -> bool {
    path == repo_path || path.starts_with(&format!("{repo_path}/"))
}

#[cfg(test)]
pub(crate) fn resolve_repo_root_from_repo_paths(
    path: &str,
    repo_paths: &[String],
) -> Result<Option<String>, MegaError> {
    let normalized_path = MonoServiceLogic::normalize_repo_path(path)?;
    let resolved = repo_paths
        .iter()
        .filter_map(|repo_path| {
            let normalized_repo = MonoServiceLogic::normalize_repo_path(repo_path).ok()?;
            path_has_repo_prefix(&normalized_path, &normalized_repo).then_some(normalized_repo)
        })
        .max_by_key(|repo_path| repo_path.len());
    Ok(resolved)
}

pub async fn resolve_build_repo_root(storage: &Storage, path: &str) -> Result<String, MegaError> {
    let normalized_path = MonoServiceLogic::normalize_repo_path(path)?;
    let candidates = MonoServiceLogic::repo_root_candidates(Path::new(&normalized_path));

    for candidate in &candidates {
        if storage
            .git_db_storage()
            .find_git_repo_exact_match(candidate)
            .await?
            .is_some()
        {
            return Ok(candidate.clone());
        }
    }

    // Parse the candidate trees under the configured object algorithm: a
    // thread-local SHA-1 reader panics on a SHA-256 identity, which surfaced as
    // a 500 on path provisioning.
    let kind = storage.config().monorepo.object_hash_kind()?;
    let mono_storage = storage.mono_storage();
    for candidate in candidates {
        let Some(refs) = mono_storage.get_main_ref(&candidate).await? else {
            continue;
        };
        let Some(tree_model) = mono_storage.get_tree_by_hash(&refs.ref_tree_hash).await? else {
            continue;
        };
        let tree =
            crate::jupiter::utils::converter::tree_from_mega_model_with_kind(tree_model, kind)?;
        if has_buck_root_markers(&tree) {
            return Ok(candidate);
        }
    }

    Err(MegaError::Other(format!(
        "No repository root found for path {normalized_path}"
    )))
}

/// Get list of files changed between from_hash and to_hash commits.
/// Returns paths relative to the CL root directory with forward slashes.
pub async fn get_changed_files<T: ApiHandler>(
    handler: &T,
    cl: &mega_cl::Model,
) -> Result<Vec<String>, MegaError> {
    let from_commit = handler.get_commit_by_hash(&cl.from_hash).await?;
    let to_commit = handler.get_commit_by_hash(&cl.to_hash).await?;
    let old_files = commit_ops::collect_commit_blobs(handler, &from_commit).await?;
    let new_files = commit_ops::collect_commit_blobs(handler, &to_commit).await?;
    let changed = cl_files_list(old_files, new_files).await?;

    // Normalize CL root path to use forward slashes
    let cl_root = cl.path.to_string().replace('\\', "/");
    let cl_root_normalized = cl_root.trim_start_matches('/');

    let file_paths: Vec<String> = changed
        .iter()
        .map(|f| {
            let full_path = f.path().to_string_lossy().replace('\\', "/");
            let full_path_normalized = full_path.trim_start_matches('/');

            // Strip CL root prefix to get relative path
            if let Some(rel) = full_path_normalized.strip_prefix(cl_root_normalized) {
                rel.trim_start_matches('/').to_string()
            } else {
                full_path.to_string()
            }
        })
        .collect();

    Ok(file_paths)
}

pub async fn create_repo_commit(storage: &Storage, repo_path: &str) -> Result<String, MegaError> {
    let refs = crate::ceres::pack::materialize::materialize_path_refs(storage, repo_path).await?;
    let mut head_hash = ZERO_ID.to_string();
    for git_ref in refs.iter() {
        if git_ref.ref_name == crate::common::utils::MEGA_BRANCH_NAME {
            head_hash.clone_from(&git_ref.ref_commit_hash);
        }
    }
    Ok(head_hash)
}

#[cfg(test)]
mod tests {
    use std::str::FromStr;

    use git_internal::{
        hash::ObjectHash,
        internal::object::tree::{Tree, TreeItem, TreeItemMode},
    };

    use super::{has_buck_root_markers, resolve_repo_root_from_repo_paths};

    #[test]
    fn test_resolve_repo_root_from_repo_paths_prefers_longest_registered_prefix() {
        let repo_paths = vec![
            "/project".to_string(),
            "/project/buck2_test".to_string(),
            "/project/buck2_test_extra".to_string(),
        ];

        assert_eq!(
            resolve_repo_root_from_repo_paths("/project/buck2_test/src", &repo_paths).unwrap(),
            Some("/project/buck2_test".to_string())
        );
    }

    #[test]
    fn test_resolve_repo_root_from_repo_paths_requires_path_boundary() {
        let repo_paths = vec!["/project/buck2_test".to_string()];

        assert_eq!(
            resolve_repo_root_from_repo_paths("/project/buck2_test_extra/src", &repo_paths)
                .unwrap(),
            None
        );
    }

    #[test]
    fn test_resolve_repo_root_from_repo_paths_normalizes_inputs() {
        let repo_paths = vec!["project/buck2_test".to_string()];

        assert_eq!(
            resolve_repo_root_from_repo_paths("project/buck2_test/src", &repo_paths).unwrap(),
            Some("/project/buck2_test".to_string())
        );
    }

    #[test]
    fn test_has_buck_root_markers_accepts_toolchains_or_buck_markers() {
        let buckroot = TreeItem {
            mode: TreeItemMode::Blob,
            id: ObjectHash::from_str("1111111111111111111111111111111111111111").unwrap(),
            name: ".buckroot".to_string(),
        };
        let buckconfig = TreeItem {
            mode: TreeItemMode::Blob,
            id: ObjectHash::from_str("2222222222222222222222222222222222222222").unwrap(),
            name: ".buckconfig".to_string(),
        };
        let src_dir = TreeItem {
            mode: TreeItemMode::Tree,
            id: ObjectHash::from_str("3333333333333333333333333333333333333333").unwrap(),
            name: "src".to_string(),
        };
        let toolchains_dir = TreeItem {
            mode: TreeItemMode::Tree,
            id: ObjectHash::from_str("4444444444444444444444444444444444444444").unwrap(),
            name: "toolchains".to_string(),
        };

        let root_tree =
            Tree::from_tree_items(vec![buckroot.clone(), buckconfig.clone(), src_dir.clone()])
                .unwrap();
        assert!(has_buck_root_markers(&root_tree));

        let root_with_toolchains =
            Tree::from_tree_items(vec![src_dir.clone(), toolchains_dir]).unwrap();
        assert!(has_buck_root_markers(&root_with_toolchains));

        let subtree = Tree::from_tree_items(vec![src_dir]).unwrap();
        assert!(!has_buck_root_markers(&subtree));

        let partial = Tree::from_tree_items(vec![buckroot]).unwrap();
        assert!(!has_buck_root_markers(&partial));
    }
}
