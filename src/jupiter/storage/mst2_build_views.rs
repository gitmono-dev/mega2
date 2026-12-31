//! Read-only fixed build views in the provisional (non-publication) MST/2 profile.
//! Only named, published roots are candidates. An arbitrary object in a pack
//! is never sufficient evidence that a build may read it.

use sea_orm::{ConnectionTrait, DbBackend, Statement};

use crate::{
    ceres::snapshot::view::SnapshotView,
    common::errors::MegaError,
    jupiter::storage::{base_storage::StorageConnector, mono_storage::MonoStorage},
};

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct BuildRoot {
    pub commit: String,
    pub tree: String,
    pub scoped: bool,
}

// Bound the walk even if imported history contains a cycle. Use the indexed
// commit ID for each step and keep the complete walk in one database snapshot.
// Never follow the second parent of a review merge into an unrelated scope.
const HISTORY: &str = r#"
WITH RECURSIVE main AS (
    SELECT commit_id, tree, parents_id::jsonb ->> 0 AS parent, 0 AS depth
    FROM mega_commit WHERE commit_id = $1 AND tree = $2
    UNION ALL
    SELECT c.commit_id, c.tree, c.parents_id::jsonb ->> 0, m.depth + 1
    FROM main m JOIN mega_commit c ON c.commit_id = m.parent
    WHERE m.depth < 256
), open_heads AS (
    SELECT cl.link, cl.path, cl.head_revision, cl.to_hash, r.ref_tree_hash
    FROM mega_cl cl
    JOIN mega_refs r ON r.ref_name = 'refs/cl/' || cl.link
        AND r.path = cl.path AND r.is_cl AND r.ref_commit_hash = cl.to_hash
    WHERE $4 AND cl.status = 'open' AND cl.path = $3
), prior AS (
    SELECT h.link, e.payload_json::jsonb -> 'cl' ->> 'head_commit' AS oid
    FROM open_heads h JOIN cl_webhook_outbox e
      ON e.cl_link = h.link AND e.cl_path = h.path
    WHERE e.event_type IN ('cl.created', 'cl.updated')
      AND e.head_revision > 0 AND e.head_revision < h.head_revision
    ORDER BY e.id DESC LIMIT 256
)
SELECT commit_id, tree, false AS scoped FROM main WHERE depth > 0
UNION ALL
SELECT c.commit_id, c.tree, true FROM open_heads h
    JOIN mega_commit c ON c.commit_id = h.to_hash AND c.tree = h.ref_tree_hash
UNION ALL
SELECT c.commit_id, c.tree, true FROM prior p
    JOIN mega_cl_commits k ON k.cl_link = p.link AND k.commit_sha = p.oid
    JOIN mega_commit c ON c.commit_id = k.commit_sha
"#;

impl MonoStorage {
    pub(crate) async fn fixed_build_root(
        &self,
        main_commit: &str,
        main_tree: &str,
        scope: &str,
        view_id: &str,
        review: bool,
    ) -> Result<Option<BuildRoot>, MegaError> {
        if !valid_view_id(view_id) {
            return Ok(None);
        }
        let stmt = Statement::from_sql_and_values(
            DbBackend::Postgres,
            HISTORY,
            [
                main_commit.into(),
                main_tree.into(),
                scope.into(),
                review.into(),
            ],
        );
        let mut found = None;
        for row in self.get_connection().query_all_raw(stmt).await? {
            let candidate = BuildRoot {
                commit: row.try_get("", "commit_id")?,
                tree: row.try_get("", "tree")?,
                scoped: row.try_get("", "scoped")?,
            };
            if SnapshotView::from_commit(&candidate.commit, &candidate.tree).view_id == view_id {
                if found.as_ref().is_some_and(|old| old != &candidate) {
                    return Ok(None);
                }
                found = Some(candidate);
            }
        }
        Ok(found)
    }
}

fn valid_view_id(id: &str) -> bool {
    id.strip_prefix("sha256:").is_some_and(|hex| {
        hex.len() == 64
            && hex
                .bytes()
                .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
    })
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use super::*;
    use crate::jupiter::{
        migration::apply_migrations, storage::base_storage::BaseStorage, tests::test_db_connection,
    };

    fn id(commit: &str) -> String {
        SnapshotView::from_commit(commit, "ignored").view_id
    }

    #[test]
    fn require_a_canonical_view_id() {
        assert!(valid_view_id(&id("committed")));
        assert!(!valid_view_id("sha256:"));
        assert!(!valid_view_id(&id("committed").to_uppercase()));
        assert!(!valid_view_id(&format!("{}0", id("committed"))));
        assert!(!valid_view_id(&format!("sha256:{}", "g".repeat(64))));
    }

    #[tokio::test]
    async fn fixed_build_views_only_follow_authorized_roots() {
        let temp = tempfile::tempdir().unwrap();
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.unwrap();
        db.execute_unprepared(r#"
            INSERT INTO mega_commit (id, commit_id, tree, parents_id, created_at, pack_id, pack_offset) VALUES
              (11, 'head', 'current', '["prior","other"]', now(), '', 0),
              (12, 'prior', 'old', '[]', now(), '', 0),
              (13, 'other', 'hidden', '[]', now(), '', 0),
              (14, 'patch', 'scoped', '[]', now(), '', 0),
              (15, 'former', 'earlier', '[]', now(), '', 0);
            INSERT INTO mega_cl (id, link, title, status, path, from_hash, to_hash, created_at, updated_at,
                    username, base_branch, revision, head_revision)
              VALUES (11, 'EXAMPLE', 'example', 'open', '/repo', 'base', 'patch', now(), now(), 'user', 'main', 0, 2);
            INSERT INTO mega_refs (id, path, ref_name, ref_commit_hash, ref_tree_hash, created_at, updated_at, is_cl)
              VALUES (11, '/repo', 'refs/cl/EXAMPLE', 'patch', 'scoped', now(), now(), true);
            INSERT INTO mega_cl_commits (cl_link, commit_sha, author_name, author_email, message, created_at, updated_at)
              VALUES ('EXAMPLE', 'former', 'user', 'user@example.invalid', 'previous', now(), now());
            INSERT INTO cl_webhook_outbox (id, event_id, event_type, cl_link, cl_path, head_revision, payload_json,
                    state, next_retry_at, created_at, updated_at)
              VALUES (11, 'evt', 'cl.created', 'EXAMPLE', '/repo', 1, '{"cl":{"head_commit":"former"}}',
                       'delivered', now(), now(), now());
        "#).await.unwrap();
        let storage = MonoStorage {
            base: BaseStorage::new(Arc::new(db.clone())),
        };
        for (commit, scope, review, tree, scoped) in [
            ("prior", "/repo", false, Some("old"), false),
            ("other", "/repo", false, None, false),
            ("patch", "/repo", true, Some("scoped"), true),
            ("former", "/repo", true, Some("earlier"), true),
            ("patch", "/repo", false, None, false),
            ("patch", "/", true, None, false),
            ("former", "/repo/sub", true, None, false),
            ("absent", "/repo", true, None, false),
        ] {
            let actual = storage
                .fixed_build_root("head", "current", scope, &id(commit), review)
                .await
                .unwrap();
            assert_eq!(
                actual,
                tree.map(|tree| BuildRoot {
                    commit: commit.to_owned(),
                    tree: tree.to_owned(),
                    scoped
                })
            );
        }
        db.execute_unprepared("UPDATE mega_cl SET status='closed' WHERE link='EXAMPLE'")
            .await
            .unwrap();
        for commit in ["former", "patch"] {
            assert!(
                storage
                    .fixed_build_root("head", "current", "/repo", &id(commit), true)
                    .await
                    .unwrap()
                    .is_none()
            );
        }
    }
}
