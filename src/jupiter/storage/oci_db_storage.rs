use std::ops::Deref;

use sea_orm::{
    ActiveModelTrait, ColumnTrait, ConnectionTrait, EntityTrait, IntoActiveModel, QueryFilter,
    QueryOrder, QuerySelect, Set, Statement, Value,
    sea_query::{Expr, OnConflict},
};

use crate::{
    callisto::{oci_blob_ref, oci_manifest, oci_tag, oci_upload},
    common::errors::MegaError,
    jupiter::storage::base_storage::{BaseStorage, StorageConnector},
};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct OciRepositorySummary {
    pub repo_name: String,
    pub latest_tag: Option<String>,
    pub last_pushed_at: chrono::DateTime<chrono::FixedOffset>,
    pub tag_count: i64,
    pub repository_size_bytes: i64,
}

#[derive(Clone)]
pub struct OciDbStorage {
    pub base: BaseStorage,
}

impl Deref for OciDbStorage {
    type Target = BaseStorage;

    fn deref(&self) -> &Self::Target {
        &self.base
    }
}

impl OciDbStorage {
    /// List repositories with manifests using a stable name cursor.
    pub async fn list_repositories(
        &self,
        after: Option<&str>,
        search: Option<&str>,
        limit: u64,
    ) -> Result<Vec<String>, MegaError> {
        let mut query = oci_manifest::Entity::find()
            .select_only()
            .column(oci_manifest::Column::RepoName)
            .distinct()
            .order_by_asc(oci_manifest::Column::RepoName)
            .limit(limit);
        if let Some(after) = after {
            query = query.filter(oci_manifest::Column::RepoName.gt(after));
        }
        if let Some(search) = search.filter(|value| !value.is_empty()) {
            query = query.filter(oci_manifest::Column::RepoName.contains(search));
        }
        Ok(query
            .into_tuple::<String>()
            .all(self.get_connection())
            .await?)
    }

    /// Paginated repository summaries sorted by `last_pushed_at DESC, repo_name ASC`.
    pub async fn list_repository_summaries(
        &self,
        search: Option<&str>,
        page: u64,
        per_page: u64,
    ) -> Result<(Vec<OciRepositorySummary>, u64), MegaError> {
        let conn = self.get_connection();
        let backend = conn.get_database_backend();
        let search_filter = search.map(str::trim).filter(|s| !s.is_empty());
        let page = page.max(1);
        let per_page = per_page.clamp(1, 100);
        let offset = (page - 1).saturating_mul(per_page);

        let (count_sql, count_values): (&str, Vec<Value>) = if let Some(q) = search_filter {
            (
                "SELECT COUNT(DISTINCT repo_name)::bigint AS total \
                 FROM oci_manifest \
                 WHERE strpos(lower(repo_name), lower($1)) > 0",
                vec![q.into()],
            )
        } else {
            (
                "SELECT COUNT(DISTINCT repo_name)::bigint AS total FROM oci_manifest",
                Vec::new(),
            )
        };
        let total_row = conn
            .query_one_raw(Statement::from_sql_and_values(
                backend,
                count_sql,
                count_values,
            ))
            .await?;
        let total = total_row
            .and_then(|row| row.try_get::<i64>("", "total").ok())
            .unwrap_or(0)
            .max(0) as u64;
        if total == 0 || offset >= total {
            return Ok((Vec::new(), total));
        }

        let (list_sql, list_values): (&str, Vec<Value>) = if let Some(q) = search_filter {
            (
                "WITH repos AS ( \
                   SELECT repo_name, MAX(created_at) AS last_manifest_at \
                   FROM oci_manifest \
                   WHERE strpos(lower(repo_name), lower($1)) > 0 \
                   GROUP BY repo_name \
                 ), \
                 tag_stats AS ( \
                   SELECT repo_name, COUNT(*)::bigint AS tag_count, MAX(updated_at) AS last_tag_at \
                   FROM oci_tag \
                   GROUP BY repo_name \
                 ), \
                 latest_tags AS ( \
                   SELECT DISTINCT ON (repo_name) repo_name, tag AS latest_tag \
                   FROM oci_tag \
                   ORDER BY repo_name, updated_at DESC, tag ASC \
                 ), \
                 blob_stats AS ( \
                   SELECT repo_name, COALESCE(SUM(size), 0)::bigint AS repo_size_bytes \
                   FROM oci_blob_ref \
                   GROUP BY repo_name \
                 ) \
                 SELECT r.repo_name, \
                        lt.latest_tag, \
                        GREATEST(r.last_manifest_at, COALESCE(ts.last_tag_at, r.last_manifest_at)) AS last_pushed_at, \
                        COALESCE(ts.tag_count, 0)::bigint AS tag_count, \
                        COALESCE(bs.repo_size_bytes, 0)::bigint AS repo_size_bytes \
                 FROM repos r \
                 LEFT JOIN tag_stats ts ON ts.repo_name = r.repo_name \
                 LEFT JOIN latest_tags lt ON lt.repo_name = r.repo_name \
                 LEFT JOIN blob_stats bs ON bs.repo_name = r.repo_name \
                 ORDER BY last_pushed_at DESC, r.repo_name ASC \
                 LIMIT $2 OFFSET $3",
                vec![q.into(), (per_page as i64).into(), (offset as i64).into()],
            )
        } else {
            (
                "WITH repos AS ( \
                   SELECT repo_name, MAX(created_at) AS last_manifest_at \
                   FROM oci_manifest \
                   GROUP BY repo_name \
                 ), \
                 tag_stats AS ( \
                   SELECT repo_name, COUNT(*)::bigint AS tag_count, MAX(updated_at) AS last_tag_at \
                   FROM oci_tag \
                   GROUP BY repo_name \
                 ), \
                 latest_tags AS ( \
                   SELECT DISTINCT ON (repo_name) repo_name, tag AS latest_tag \
                   FROM oci_tag \
                   ORDER BY repo_name, updated_at DESC, tag ASC \
                 ), \
                 blob_stats AS ( \
                   SELECT repo_name, COALESCE(SUM(size), 0)::bigint AS repo_size_bytes \
                   FROM oci_blob_ref \
                   GROUP BY repo_name \
                 ) \
                 SELECT r.repo_name, \
                        lt.latest_tag, \
                        GREATEST(r.last_manifest_at, COALESCE(ts.last_tag_at, r.last_manifest_at)) AS last_pushed_at, \
                        COALESCE(ts.tag_count, 0)::bigint AS tag_count, \
                        COALESCE(bs.repo_size_bytes, 0)::bigint AS repo_size_bytes \
                 FROM repos r \
                 LEFT JOIN tag_stats ts ON ts.repo_name = r.repo_name \
                 LEFT JOIN latest_tags lt ON lt.repo_name = r.repo_name \
                 LEFT JOIN blob_stats bs ON bs.repo_name = r.repo_name \
                 ORDER BY last_pushed_at DESC, r.repo_name ASC \
                 LIMIT $1 OFFSET $2",
                vec![(per_page as i64).into(), (offset as i64).into()],
            )
        };

        let rows = conn
            .query_all_raw(Statement::from_sql_and_values(
                backend,
                list_sql,
                list_values,
            ))
            .await?;
        let mut items = Vec::with_capacity(rows.len());
        for row in rows {
            items.push(OciRepositorySummary {
                repo_name: row.try_get("", "repo_name")?,
                latest_tag: row.try_get("", "latest_tag")?,
                last_pushed_at: row.try_get("", "last_pushed_at")?,
                tag_count: row.try_get::<i64>("", "tag_count")?.max(0),
                repository_size_bytes: row.try_get::<i64>("", "repo_size_bytes")?.max(0),
            });
        }
        Ok((items, total))
    }

    /// Summary metadata for a single OCI repository (`None` if no manifest exists).
    pub async fn get_repository_summary(
        &self,
        repo_name: &str,
    ) -> Result<Option<OciRepositorySummary>, MegaError> {
        let conn = self.get_connection();
        let backend = conn.get_database_backend();
        let sql = "WITH repo AS ( \
                     SELECT repo_name, MAX(created_at) AS last_manifest_at \
                     FROM oci_manifest \
                     WHERE repo_name = $1 \
                     GROUP BY repo_name \
                   ), \
                   tag_stats AS ( \
                     SELECT COUNT(*)::bigint AS tag_count, MAX(updated_at) AS last_tag_at \
                     FROM oci_tag \
                     WHERE repo_name = $1 \
                   ), \
                   latest_tag AS ( \
                     SELECT tag AS latest_tag \
                     FROM oci_tag \
                     WHERE repo_name = $1 \
                     ORDER BY updated_at DESC, tag ASC \
                     LIMIT 1 \
                   ), \
                   blob_stats AS ( \
                     SELECT COALESCE(SUM(size), 0)::bigint AS repo_size_bytes \
                     FROM oci_blob_ref \
                     WHERE repo_name = $1 \
                   ) \
                   SELECT r.repo_name, \
                          (SELECT latest_tag FROM latest_tag) AS latest_tag, \
                          GREATEST(r.last_manifest_at, COALESCE((SELECT last_tag_at FROM tag_stats), r.last_manifest_at)) AS last_pushed_at, \
                          COALESCE((SELECT tag_count FROM tag_stats), 0)::bigint AS tag_count, \
                          COALESCE((SELECT repo_size_bytes FROM blob_stats), 0)::bigint AS repo_size_bytes \
                   FROM repo r";
        let Some(row) = conn
            .query_one_raw(Statement::from_sql_and_values(
                backend,
                sql,
                vec![repo_name.into()],
            ))
            .await?
        else {
            return Ok(None);
        };
        Ok(Some(OciRepositorySummary {
            repo_name: row.try_get("", "repo_name")?,
            latest_tag: row.try_get("", "latest_tag")?,
            last_pushed_at: row.try_get("", "last_pushed_at")?,
            tag_count: row.try_get::<i64>("", "tag_count")?.max(0),
            repository_size_bytes: row.try_get::<i64>("", "repo_size_bytes")?.max(0),
        }))
    }

    /// Paginated tags for a repository ordered by `updated_at DESC, tag ASC`.
    pub async fn list_tags_by_pushed(
        &self,
        repo_name: &str,
        search: Option<&str>,
        page: u64,
        per_page: u64,
    ) -> Result<(Vec<oci_tag::Model>, u64), MegaError> {
        let conn = self.get_connection();
        let backend = conn.get_database_backend();
        let search_filter = search.map(str::trim).filter(|s| !s.is_empty());
        let page = page.max(1);
        let per_page = per_page.clamp(1, 100);
        let offset = (page - 1).saturating_mul(per_page);

        let (count_sql, count_values): (&str, Vec<Value>) = if let Some(q) = search_filter {
            (
                "SELECT COUNT(*)::bigint AS total \
                 FROM oci_tag \
                 WHERE repo_name = $1 AND strpos(lower(tag), lower($2)) > 0",
                vec![repo_name.into(), q.into()],
            )
        } else {
            (
                "SELECT COUNT(*)::bigint AS total FROM oci_tag WHERE repo_name = $1",
                vec![repo_name.into()],
            )
        };
        let total_row = conn
            .query_one_raw(Statement::from_sql_and_values(
                backend,
                count_sql,
                count_values,
            ))
            .await?;
        let total = total_row
            .and_then(|row| row.try_get::<i64>("", "total").ok())
            .unwrap_or(0)
            .max(0) as u64;
        if total == 0 || offset >= total {
            return Ok((Vec::new(), total));
        }

        let (list_sql, list_values): (&str, Vec<Value>) = if let Some(q) = search_filter {
            (
                "SELECT repo_name, tag, digest, updated_at \
                 FROM oci_tag \
                 WHERE repo_name = $1 AND strpos(lower(tag), lower($2)) > 0 \
                 ORDER BY updated_at DESC, tag ASC \
                 LIMIT $3 OFFSET $4",
                vec![
                    repo_name.into(),
                    q.into(),
                    (per_page as i64).into(),
                    (offset as i64).into(),
                ],
            )
        } else {
            (
                "SELECT repo_name, tag, digest, updated_at \
                 FROM oci_tag \
                 WHERE repo_name = $1 \
                 ORDER BY updated_at DESC, tag ASC \
                 LIMIT $2 OFFSET $3",
                vec![
                    repo_name.into(),
                    (per_page as i64).into(),
                    (offset as i64).into(),
                ],
            )
        };
        let rows = conn
            .query_all_raw(Statement::from_sql_and_values(
                backend,
                list_sql,
                list_values,
            ))
            .await?;
        let mut tags = Vec::with_capacity(rows.len());
        for row in rows {
            tags.push(oci_tag::Model {
                repo_name: row.try_get("", "repo_name")?,
                tag: row.try_get("", "tag")?,
                digest: row.try_get("", "digest")?,
                updated_at: row.try_get("", "updated_at")?,
            });
        }
        Ok((tags, total))
    }

    pub async fn upsert_tag(
        &self,
        repo_name: &str,
        tag: &str,
        digest: &str,
    ) -> Result<(), MegaError> {
        let now = chrono::Utc::now().fixed_offset();
        oci_tag::Entity::insert(oci_tag::ActiveModel {
            repo_name: Set(repo_name.to_owned()),
            tag: Set(tag.to_owned()),
            digest: Set(digest.to_owned()),
            updated_at: Set(now),
        })
        .on_conflict(
            OnConflict::columns([oci_tag::Column::RepoName, oci_tag::Column::Tag])
                .update_columns([oci_tag::Column::Digest, oci_tag::Column::UpdatedAt])
                .to_owned(),
        )
        .exec(self.get_connection())
        .await?;
        Ok(())
    }

    pub async fn get_tag(
        &self,
        repo_name: &str,
        tag: &str,
    ) -> Result<Option<oci_tag::Model>, MegaError> {
        Ok(
            oci_tag::Entity::find_by_id((repo_name.to_owned(), tag.to_owned()))
                .one(self.get_connection())
                .await?,
        )
    }

    pub async fn list_tags(
        &self,
        repo_name: &str,
        after_tag: Option<&str>,
        limit: u64,
    ) -> Result<Vec<oci_tag::Model>, MegaError> {
        let mut query = oci_tag::Entity::find()
            .filter(oci_tag::Column::RepoName.eq(repo_name))
            .order_by_asc(oci_tag::Column::Tag)
            .limit(limit);
        if let Some(after_tag) = after_tag {
            query = query.filter(oci_tag::Column::Tag.gt(after_tag));
        }
        Ok(query.all(self.get_connection()).await?)
    }

    pub async fn put_manifest(
        &self,
        repo_name: &str,
        digest: &str,
        media_type: &str,
        size: i64,
    ) -> Result<(), MegaError> {
        let now = chrono::Utc::now().fixed_offset();
        oci_manifest::Entity::insert(oci_manifest::ActiveModel {
            repo_name: Set(repo_name.to_owned()),
            digest: Set(digest.to_owned()),
            media_type: Set(media_type.to_owned()),
            size: Set(size),
            created_at: Set(now),
        })
        .on_conflict(
            OnConflict::columns([oci_manifest::Column::RepoName, oci_manifest::Column::Digest])
                .update_columns([oci_manifest::Column::MediaType, oci_manifest::Column::Size])
                .to_owned(),
        )
        .exec(self.get_connection())
        .await?;
        Ok(())
    }

    pub async fn get_manifest(
        &self,
        repo_name: &str,
        digest: &str,
    ) -> Result<Option<oci_manifest::Model>, MegaError> {
        Ok(
            oci_manifest::Entity::find_by_id((repo_name.to_owned(), digest.to_owned()))
                .one(self.get_connection())
                .await?,
        )
    }

    pub async fn put_blob_ref(
        &self,
        repo_name: &str,
        digest: &str,
        size: i64,
    ) -> Result<(), MegaError> {
        let now = chrono::Utc::now().fixed_offset();
        oci_blob_ref::Entity::insert(oci_blob_ref::ActiveModel {
            repo_name: Set(repo_name.to_owned()),
            digest: Set(digest.to_owned()),
            size: Set(size),
            created_at: Set(now),
        })
        .on_conflict(
            OnConflict::columns([oci_blob_ref::Column::RepoName, oci_blob_ref::Column::Digest])
                .update_column(oci_blob_ref::Column::Size)
                .to_owned(),
        )
        .exec(self.get_connection())
        .await?;
        Ok(())
    }

    pub async fn get_blob_ref(
        &self,
        repo_name: &str,
        digest: &str,
    ) -> Result<Option<oci_blob_ref::Model>, MegaError> {
        Ok(
            oci_blob_ref::Entity::find_by_id((repo_name.to_owned(), digest.to_owned()))
                .one(self.get_connection())
                .await?,
        )
    }

    pub async fn blob_ref_exists(&self, repo_name: &str, digest: &str) -> Result<bool, MegaError> {
        Ok(self.get_blob_ref(repo_name, digest).await?.is_some())
    }

    /// True when the repo has at least one `oci_manifest` row (ADR-DR-03
    /// `NAME_UNKNOWN` for tags/list).
    pub async fn manifest_exists(&self, repo_name: &str) -> Result<bool, MegaError> {
        Ok(oci_manifest::Entity::find()
            .filter(oci_manifest::Column::RepoName.eq(repo_name))
            .limit(1)
            .one(self.get_connection())
            .await?
            .is_some())
    }

    /// Repository existence without an `oci_repository` table (ADR-DR-03):
    /// any tag, manifest, or blob_ref row for `repo_name`.
    pub async fn repo_exists(&self, repo_name: &str) -> Result<bool, MegaError> {
        if oci_tag::Entity::find()
            .filter(oci_tag::Column::RepoName.eq(repo_name))
            .limit(1)
            .one(self.get_connection())
            .await?
            .is_some()
        {
            return Ok(true);
        }
        if oci_manifest::Entity::find()
            .filter(oci_manifest::Column::RepoName.eq(repo_name))
            .limit(1)
            .one(self.get_connection())
            .await?
            .is_some()
        {
            return Ok(true);
        }
        Ok(oci_blob_ref::Entity::find()
            .filter(oci_blob_ref::Column::RepoName.eq(repo_name))
            .limit(1)
            .one(self.get_connection())
            .await?
            .is_some())
    }

    pub async fn insert_upload(&self, uuid: &str, repo_name: &str) -> Result<(), MegaError> {
        let now = chrono::Utc::now().fixed_offset();
        oci_upload::Entity::insert(oci_upload::ActiveModel {
            uuid: Set(uuid.to_owned()),
            repo_name: Set(repo_name.to_owned()),
            offset: Set(0),
            chunks: Set(0),
            started_at: Set(now),
            updated_at: Set(now),
        })
        .exec(self.get_connection())
        .await?;
        Ok(())
    }

    pub async fn get_upload(&self, uuid: &str) -> Result<Option<oci_upload::Model>, MegaError> {
        Ok(oci_upload::Entity::find_by_id(uuid.to_owned())
            .one(self.get_connection())
            .await?)
    }

    pub async fn update_upload_offset_and_chunks(
        &self,
        uuid: &str,
        offset: i64,
        chunks: i64,
    ) -> Result<Option<oci_upload::Model>, MegaError> {
        let Some(upload) = self.get_upload(uuid).await? else {
            return Ok(None);
        };
        let mut upload = upload.into_active_model();
        upload.offset = Set(offset);
        upload.chunks = Set(chunks);
        upload.updated_at = Set(chrono::Utc::now().fixed_offset());
        Ok(Some(upload.update(self.get_connection()).await?))
    }

    /// Conditional update: succeeds only when the row's `offset` and `chunks`
    /// still equal the expected values. Returns `true` when exactly one row
    /// was updated.
    pub async fn cas_update_upload_offset_and_chunks(
        &self,
        uuid: &str,
        expected_offset: i64,
        expected_chunks: i64,
        offset: i64,
        chunks: i64,
    ) -> Result<bool, MegaError> {
        let now = chrono::Utc::now().fixed_offset();
        let result = oci_upload::Entity::update_many()
            .col_expr(oci_upload::Column::Offset, Expr::value(offset))
            .col_expr(oci_upload::Column::Chunks, Expr::value(chunks))
            .col_expr(oci_upload::Column::UpdatedAt, Expr::value(now))
            .filter(oci_upload::Column::Uuid.eq(uuid))
            .filter(oci_upload::Column::Offset.eq(expected_offset))
            .filter(oci_upload::Column::Chunks.eq(expected_chunks))
            .exec(self.get_connection())
            .await?;
        Ok(result.rows_affected == 1)
    }

    pub async fn delete_upload(&self, uuid: &str) -> Result<(), MegaError> {
        oci_upload::Entity::delete_by_id(uuid.to_owned())
            .exec(self.get_connection())
            .await?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::jupiter::{migration::apply_migrations, tests::test_db_connection};

    async fn storage() -> (tempfile::TempDir, OciDbStorage) {
        let temp_dir = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp_dir.path()).await;
        apply_migrations(&db, true)
            .await
            .expect("migrations should apply");
        (
            temp_dir,
            OciDbStorage {
                base: BaseStorage::new(std::sync::Arc::new(db)),
            },
        )
    }

    #[tokio::test]
    async fn repository_catalog_deduplicates_and_paginates() {
        let (_temp_dir, storage) = storage().await;
        for (repo, digest) in [
            ("team/a", "sha256:one"),
            ("team/a", "sha256:two"),
            ("team/b", "sha256:three"),
        ] {
            storage
                .put_manifest(
                    repo,
                    digest,
                    "application/vnd.oci.image.manifest.v1+json",
                    1,
                )
                .await
                .unwrap();
        }
        assert_eq!(
            storage.list_repositories(None, None, 1).await.unwrap(),
            ["team/a"]
        );
        assert_eq!(
            storage
                .list_repositories(Some("team/a"), None, 10)
                .await
                .unwrap(),
            ["team/b"]
        );
        assert_eq!(
            storage
                .list_repositories(None, Some("/b"), 10)
                .await
                .unwrap(),
            ["team/b"]
        );
    }

    #[tokio::test]
    async fn tag_upsert_read_roundtrip() {
        let (_temp_dir, storage) = storage().await;

        storage
            .upsert_tag("team/image", "v1", "sha256:first")
            .await
            .expect("insert tag");
        storage
            .upsert_tag("team/image", "v1", "sha256:second")
            .await
            .expect("upsert tag");
        storage
            .upsert_tag("team/image", "v2", "sha256:third")
            .await
            .expect("insert second tag");

        let tag = storage
            .get_tag("team/image", "v1")
            .await
            .expect("read tag")
            .expect("tag exists");
        assert_eq!(tag.digest, "sha256:second");

        let tags = storage
            .list_tags("team/image", Some("v1"), 10)
            .await
            .expect("list tags");
        assert_eq!(
            tags.into_iter().map(|tag| tag.tag).collect::<Vec<_>>(),
            ["v2"]
        );
    }

    #[tokio::test]
    async fn manifest_put_read_roundtrip() {
        let (_temp_dir, storage) = storage().await;

        storage
            .put_manifest(
                "team/image",
                "sha256:manifest",
                "application/vnd.oci.image.manifest.v1+json",
                123,
            )
            .await
            .expect("put manifest");

        let manifest = storage
            .get_manifest("team/image", "sha256:manifest")
            .await
            .expect("read manifest")
            .expect("manifest exists");
        assert_eq!(
            manifest.media_type,
            "application/vnd.oci.image.manifest.v1+json"
        );
        assert_eq!(manifest.size, 123);
    }

    #[tokio::test]
    async fn blob_ref_put_read_exists_roundtrip() {
        let (_temp_dir, storage) = storage().await;

        storage
            .put_blob_ref("team/image", "sha256:blob", 456)
            .await
            .expect("put blob reference");

        let blob_ref = storage
            .get_blob_ref("team/image", "sha256:blob")
            .await
            .expect("read blob reference")
            .expect("blob reference exists");
        assert_eq!(blob_ref.size, 456);
        assert!(
            storage
                .blob_ref_exists("team/image", "sha256:blob")
                .await
                .expect("check blob reference")
        );
        assert!(
            !storage
                .blob_ref_exists("team/image", "sha256:missing")
                .await
                .expect("check missing blob reference")
        );
    }

    #[tokio::test]
    async fn upload_update_roundtrip() {
        let (_temp_dir, storage) = storage().await;

        storage
            .insert_upload("upload-1", "team/image")
            .await
            .expect("insert upload");
        let upload = storage
            .update_upload_offset_and_chunks("upload-1", 1024, 2)
            .await
            .expect("update upload")
            .expect("upload exists");
        assert_eq!((upload.offset, upload.chunks), (1024, 2));

        storage
            .delete_upload("upload-1")
            .await
            .expect("delete upload");
        assert!(
            storage
                .get_upload("upload-1")
                .await
                .expect("read deleted upload")
                .is_none()
        );
    }

    #[tokio::test]
    async fn cas_upload_requires_matching_offset_and_chunks() {
        let (_temp_dir, storage) = storage().await;
        storage
            .insert_upload("upload-cas", "team/image")
            .await
            .expect("insert");

        assert!(
            storage
                .cas_update_upload_offset_and_chunks("upload-cas", 0, 0, 4, 1)
                .await
                .expect("first claim")
        );
        // Stale claim on (0,0) must miss after a successful advance.
        assert!(
            !storage
                .cas_update_upload_offset_and_chunks("upload-cas", 0, 0, 8, 2)
                .await
                .expect("stale claim")
        );
        // Empty-body style advance: offset unchanged, chunks increments.
        assert!(
            storage
                .cas_update_upload_offset_and_chunks("upload-cas", 4, 1, 4, 2)
                .await
                .expect("empty claim")
        );
        assert!(
            !storage
                .cas_update_upload_offset_and_chunks("upload-cas", 4, 1, 4, 3)
                .await
                .expect("stale empty claim")
        );
        let upload = storage
            .get_upload("upload-cas")
            .await
            .expect("read")
            .expect("exists");
        assert_eq!((upload.offset, upload.chunks), (4, 2));
    }

    #[tokio::test]
    async fn repository_summaries_order_search_and_paginate() {
        let (_temp_dir, storage) = storage().await;

        storage
            .put_manifest(
                "local/alpha",
                "sha256:alpha1",
                "application/vnd.oci.image.manifest.v1+json",
                120,
            )
            .await
            .unwrap();
        storage
            .put_blob_ref("local/alpha", "sha256:blob_a1", 1_000)
            .await
            .unwrap();
        storage
            .put_blob_ref("local/alpha", "sha256:blob_a2", 2_500)
            .await
            .unwrap();
        storage
            .upsert_tag("local/alpha", "v1", "sha256:alpha1")
            .await
            .unwrap();
        tokio::time::sleep(std::time::Duration::from_millis(15)).await;
        storage
            .upsert_tag("local/alpha", "latest", "sha256:alpha1")
            .await
            .unwrap();

        tokio::time::sleep(std::time::Duration::from_millis(15)).await;
        storage
            .put_manifest(
                "local/beta",
                "sha256:beta1",
                "application/vnd.oci.image.manifest.v1+json",
                80,
            )
            .await
            .unwrap();
        storage
            .put_blob_ref("local/beta", "sha256:blob_b1", 5_000)
            .await
            .unwrap();
        storage
            .upsert_tag("local/beta", "2.0", "sha256:beta1")
            .await
            .unwrap();

        tokio::time::sleep(std::time::Duration::from_millis(15)).await;
        storage
            .put_manifest(
                "local/untagged",
                "sha256:untagged1",
                "application/vnd.oci.image.manifest.v1+json",
                50,
            )
            .await
            .unwrap();

        let (page1, total) = storage.list_repository_summaries(None, 1, 2).await.unwrap();
        assert_eq!(total, 3);
        assert_eq!(page1.len(), 2);
        assert_eq!(page1[0].repo_name, "local/untagged");
        assert_eq!(page1[0].latest_tag, None);
        assert_eq!(page1[0].tag_count, 0);
        assert_eq!(page1[1].repo_name, "local/beta");
        assert_eq!(page1[1].latest_tag.as_deref(), Some("2.0"));
        assert_eq!(page1[1].tag_count, 1);
        assert_eq!(page1[1].repository_size_bytes, 5_000);

        let (page2, total2) = storage.list_repository_summaries(None, 2, 2).await.unwrap();
        assert_eq!(total2, 3);
        assert_eq!(page2.len(), 1);
        assert_eq!(page2[0].repo_name, "local/alpha");
        assert_eq!(page2[0].latest_tag.as_deref(), Some("latest"));
        assert_eq!(page2[0].tag_count, 2);
        assert_eq!(page2[0].repository_size_bytes, 3_500);

        let (filtered, filtered_total) = storage
            .list_repository_summaries(Some("ALPHA"), 1, 10)
            .await
            .unwrap();
        assert_eq!(filtered_total, 1);
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].repo_name, "local/alpha");

        let (out_of_range, total3) = storage.list_repository_summaries(None, 5, 2).await.unwrap();
        assert_eq!(total3, 3);
        assert!(out_of_range.is_empty());

        let summary = storage
            .get_repository_summary("local/alpha")
            .await
            .unwrap()
            .expect("summary exists");
        assert_eq!(summary.latest_tag.as_deref(), Some("latest"));
        assert_eq!(summary.tag_count, 2);
        assert_eq!(summary.repository_size_bytes, 3_500);
        assert!(
            storage
                .get_repository_summary("local/missing")
                .await
                .unwrap()
                .is_none()
        );

        let (tags_p1, tags_total) = storage
            .list_tags_by_pushed("local/alpha", None, 1, 1)
            .await
            .unwrap();
        assert_eq!(tags_total, 2);
        assert_eq!(tags_p1.len(), 1);
        assert_eq!(tags_p1[0].tag, "latest");

        let (tags_filtered, tags_filtered_total) = storage
            .list_tags_by_pushed("local/alpha", Some("V1"), 1, 10)
            .await
            .unwrap();
        assert_eq!(tags_filtered_total, 1);
        assert_eq!(tags_filtered.len(), 1);
        assert_eq!(tags_filtered[0].tag, "v1");
    }
}
