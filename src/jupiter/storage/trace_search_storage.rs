//! Literal keyword search over the stored fragment index (MTR-41, MTR-19).
//!
//! The query is always bound as a parameter and its `LIKE` pattern is
//! escaped, so a caller can never inject SQL or change the match semantics.

use sea_orm::{
    ConnectionTrait, DatabaseBackend, DatabaseConnection, QueryResult, Statement, TransactionTrait,
};

use crate::{
    ceres::traces::{
        cursor::{QuerySnapshot, SnapshotBinding, decode_cursor, encode_cursor},
        query::{LiteralQuery, like_pattern},
    },
    common::errors::{MegaError, TracesError},
    config::TracesProtocolLimits,
};

/// One matched fragment row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LiteralMatch {
    pub fragment_id: String,
    pub stream_id: String,
    pub checkpoint_id: String,
    pub session_id: String,
    pub resource_id: String,
    pub content_digest: String,
    pub body: String,
    pub byte_start: i64,
    pub byte_end: i64,
    pub occurrence_count: u64,
}

/// How one candidate set was produced.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SearchPlan {
    /// The pattern has an extractable trigram, so the GIN index answers it.
    IndexedTrigram,
    /// The pattern has no extractable trigram, so a keyset scan was used.
    BoundedScan,
}

/// One bounded keyword search result.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LiteralSearchResult {
    pub snapshot: crate::ceres::traces::cursor::QuerySnapshot,
    /// The matched fragments.
    pub matches: Vec<LiteralMatch>,
    /// Which plan produced the candidates.
    pub plan: SearchPlan,
    /// Bytes of fragment body the bounded scan read.
    pub scanned_bytes: u64,
    /// Whether the candidate cap stopped the search.
    pub truncated: bool,
    pub next_cursor: Option<String>,
}

/// The search budget for one query, taken from the protocol limits.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SearchBudget {
    /// Largest number of candidate fragments one query may return.
    pub candidate_limit: u64,
    /// Largest number of fragment body bytes one query may read.
    pub scan_bytes_max: u64,
    /// Statement timeout in milliseconds.
    pub timeout_ms: u64,
}

impl SearchBudget {
    /// The fixed protocol budget.
    pub fn from_protocol_limits() -> Self {
        Self {
            candidate_limit: TracesProtocolLimits::CANDIDATE_FRAGMENTS_MAX,
            scan_bytes_max: TracesProtocolLimits::SCAN_BYTES_MAX,
            timeout_ms: TracesProtocolLimits::QUERY_TIMEOUT_MS,
        }
    }
}

/// The rank order doubles as a deterministic keyset. Negating nonnegative
/// capture seconds keeps null (unknown) times last in ascending tuple order.
type Position = (i64, String, i64, String);

/// Rank only eligible memberships at W, before applying the keyset or page size.
/// A fragment may belong to many checkpoints. Keep its newest representative
/// and count the other owners without returning their bodies. An extra row of
/// metadata distinguishes end of stream from a full page. Short queries run
/// the literal comparison only on the bounded prefix, never a full-table LIKE.
fn candidates_statement(
    query: &LiteralQuery,
    stream: &str,
    watermark: i64,
    after: Option<Position>,
    budget: SearchBudget,
) -> Statement {
    let (time, checkpoint, start, fragment) =
        after.unwrap_or((i64::MIN, String::new(), 0, String::new()));
    let pattern = pattern_is_index_selective(query).then(|| like_pattern(query));
    let sql = r"WITH eligible AS (
        SELECT f.id AS fragment_id, f.stream_id, f.content_digest,
               s.session_id, s.checkpoint_id, s.resource_id,
               COALESCE(-s.capture_time, 9223372036854775807::bigint) AS sort_time,
               m.byte_start, octet_length(f.body) AS size
          FROM trace_fragment f
          JOIN trace_fragment_membership m ON m.fragment_id=f.id AND m.stream_id=f.stream_id
          JOIN trace_snapshot_head h ON h.stream_id=f.stream_id
          JOIN trace_snapshot s ON s.stream_id=h.stream_id AND s.generation=h.generation
               AND s.checkpoint_id=m.checkpoint_id AND s.resource_id=m.resource_id
         WHERE f.stream_id=$1 AND f.index_version=1 AND s.first_seq <= LEAST(h.indexed_seq,$3)
           AND s.status='complete' AND s.redacted
           AND m.byte_start >= 0 AND m.byte_start <= s.byte_len - octet_length(f.body)
           AND ($2::text IS NULL OR f.ascii_fold LIKE $2 ESCAPE E'\\')
    ), ranked AS (
        SELECT *, count(*) OVER (PARTITION BY fragment_id) AS occurrences,
               row_number() OVER (PARTITION BY fragment_id ORDER BY sort_time,checkpoint_id,byte_start,resource_id) AS rank
          FROM eligible
    ), candidates AS (
        SELECT * FROM ranked WHERE rank=1
           AND (sort_time,checkpoint_id,byte_start,fragment_id) > ($4,$5,$6,$7)
         ORDER BY sort_time,checkpoint_id,byte_start,fragment_id LIMIT $8
    ), bounded AS (
        SELECT *, sum(size) OVER w AS scanned, row_number() OVER w AS ordinal
          FROM candidates WINDOW w AS (ORDER BY sort_time,checkpoint_id,byte_start,fragment_id)
    )
    SELECT b.*, b.byte_start+b.size AS byte_end, f.body
      FROM bounded b LEFT JOIN trace_fragment f
        ON f.id=b.fragment_id AND b.scanned <= $9 AND b.ordinal < $8
     ORDER BY sort_time,checkpoint_id,byte_start,fragment_id";
    Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        sql,
        [
            stream.into(),
            pattern.into(),
            watermark.into(),
            time.into(),
            checkpoint.into(),
            start.into(),
            fragment.into(),
            (budget
                .candidate_limit
                .min(TracesProtocolLimits::CANDIDATE_FRAGMENTS_MAX) as i64
                + 1)
            .into(),
            (budget
                .scan_bytes_max
                .min(TracesProtocolLimits::SCAN_BYTES_MAX) as i64)
                .into(),
        ],
    )
}

/// A standalone first page, primarily used by the literal matching tests.
pub fn literal_search_statement(
    query: &LiteralQuery,
    stream_id: &str,
    candidate_limit: u64,
) -> Statement {
    candidates_statement(
        query,
        stream_id,
        i64::MAX,
        None,
        SearchBudget {
            candidate_limit,
            ..SearchBudget::from_protocol_limits()
        },
    )
}

/// The shortest literal run the trigram index can use.
///
/// `pg_trgm` builds trigrams from three consecutive characters. A `LIKE`
/// pattern whose literal run is shorter than that cannot narrow the index:
/// the scan returns every row and drops them again in the recheck.
pub const TRIGRAM_MIN_RUN_CHARS: usize = 3;

/// Whether the pattern can use the trigram index.
///
/// The query is literal, so the whole folded query is one literal run. A run
/// of at least three characters yields trigrams; a shorter pattern degenerates
/// into a full index scan.
pub fn pattern_is_index_selective(query: &LiteralQuery) -> bool {
    query.folded.chars().count() >= TRIGRAM_MIN_RUN_CHARS
}

/// Whether the deployed locale can extract trigrams from CJK text.
///
/// The answer depends on the deployment locale, so it is read from the live
/// database instead of being assumed.
pub async fn locale_extracts_cjk_trigrams(db: &impl ConnectionTrait) -> Result<bool, MegaError> {
    let statement = Statement::from_sql_and_values(
        DatabaseBackend::Postgres,
        "SELECT cardinality(mega2_extensions.show_trgm($1)) > 0 AS has_cjk_trigram",
        ["中文測".into()],
    );
    let rows = db.query_all_raw(statement).await?;
    let Some(row) = rows.first() else {
        return Ok(false);
    };
    Ok(row.try_get::<bool>("", "has_cjk_trigram").unwrap_or(false))
}

/// Run one literal keyword search and return the matched fragments.
pub async fn literal_search(
    db: &DatabaseConnection,
    query: &LiteralQuery,
    stream_id: &str,
    candidate_limit: u64,
) -> Result<Vec<LiteralMatch>, MegaError> {
    let statement = literal_search_statement(query, stream_id, candidate_limit);
    let rows = db.query_all_raw(statement).await?;
    let snapshot = QuerySnapshot::new(0, 0, 1);
    let binding = SnapshotBinding {
        scope: stream_id.to_owned(),
        filters: query.raw.clone(),
        index_version: 1,
    };
    Ok(collect_page(rows, query, snapshot, &binding, candidate_limit)?.matches)
}

/// Whether the error is a PostgreSQL statement timeout or lock timeout.
pub fn is_timeout_error(error: &MegaError) -> bool {
    let sqlx_error = match error {
        MegaError::Db(sea_orm::DbErr::Query(sea_orm::RuntimeErr::SqlxError(sqlx_error)))
        | MegaError::Db(sea_orm::DbErr::Exec(sea_orm::RuntimeErr::SqlxError(sqlx_error))) => {
            sqlx_error
        }
        _ => return false,
    };
    sqlx_error
        .as_database_error()
        .and_then(|database| database.code())
        .is_some_and(|code| matches!(code.as_ref(), "57014" | "55P03"))
}

/// Run one bounded first page with a caller-selected candidate budget.
pub async fn bounded_literal_search(
    db: &DatabaseConnection,
    query: &LiteralQuery,
    stream_id: &str,
    budget: SearchBudget,
) -> Result<LiteralSearchResult, MegaError> {
    search_page(db, query, stream_id, budget, None, budget.candidate_limit).await
}

pub(crate) async fn search_page(
    db: &DatabaseConnection,
    query: &LiteralQuery,
    stream_id: &str,
    budget: SearchBudget,
    cursor: Option<&str>,
    limit: u64,
) -> Result<LiteralSearchResult, MegaError> {
    let timeout_ms = budget
        .timeout_ms
        .min(TracesProtocolLimits::QUERY_TIMEOUT_MS);
    tokio::time::timeout(std::time::Duration::from_millis(timeout_ms), async {
        let txn = db.begin_with_config(Some(sea_orm::IsolationLevel::RepeatableRead), None).await?;
        txn.execute_unprepared(&format!("SET LOCAL statement_timeout = '{timeout_ms}ms'")).await?;
        let row = txn.query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT COALESCE((SELECT max(ref_sequence) FROM trace_ref_update WHERE stream_id=t.id),0) AS accepted,
                    COALESCE(h.indexed_seq,0) AS indexed, t.tip_oid IS NOT NULL AS published,
                    COALESCE(h.generation,0) AS generation
               FROM trace_stream t LEFT JOIN trace_snapshot_head h ON h.stream_id=t.id
              WHERE t.id=$1", [stream_id.into()]
        )).await?.ok_or(TracesError::UnknownScope)?;
        let accepted: i64 = row.try_get("", "accepted")?;
        let indexed: i64 = row.try_get("", "indexed")?;
        let generation: i64 = row.try_get("", "generation")?;
        if indexed == 0 && (accepted > 0 || row.try_get::<bool>("", "published")?) {
            return Err(TracesError::IndexPending.into());
        }
        let current = QuerySnapshot::new(accepted as u64, indexed as u64, crate::jupiter::service::trace_query_service::INDEX_VERSION);
        let binding = SnapshotBinding {
            scope: format!("search-v2:{stream_id}:{generation}"),
            filters: query.raw.clone(),
            index_version: current.index_version,
        };
        let (snapshot, after) = resume(cursor, &binding, current)?;
        // A selective LIKE has already excluded nonmatches. The fallback
        // instead budgets unique fragments inspected, including nonmatches.
        let budget = if pattern_is_index_selective(query) {
            SearchBudget { candidate_limit: budget.candidate_limit.min(limit), ..budget }
        } else { budget };
        let stmt = candidates_statement(query, stream_id, snapshot.indexed_seq as i64, after, budget);
        let rows=txn.query_all_raw(stmt).await?;
        let result=collect_page(rows, query, snapshot, &binding, limit)?;
        txn.commit().await?;
        Ok(result)
    }).await.map_err(|_|MegaError::from(TracesError::QueryTimeout))?
}

fn resume(
    cursor: Option<&str>,
    binding: &SnapshotBinding,
    current: QuerySnapshot,
) -> Result<(QuerySnapshot, Option<Position>), TracesError> {
    let Some(cursor) = cursor else {
        return Ok((current, None));
    };
    let decoded = decode_cursor(cursor, binding)?;
    let snapshot = decoded.snapshot;
    let after: Position = serde_json::from_slice(
        &hex::decode(&decoded.after_key).map_err(|_| TracesError::InvalidCursor)?,
    )
    .map_err(|_| TracesError::InvalidCursor)?;
    if snapshot.indexed_seq == 0
        || snapshot.indexed_seq > snapshot.accepted_seq
        || snapshot.indexed_seq > current.indexed_seq
        || snapshot.accepted_seq > current.accepted_seq
        || after.1.is_empty()
        || after.1.contains('\0')
        || after.2 < 0
        || after.3.is_empty()
        || after.3.contains('\0')
        || encode_cursor(binding, &snapshot, &decoded.after_key) != cursor
    {
        return Err(TracesError::InvalidCursor);
    }
    Ok((snapshot, Some(after)))
}

fn collect_page(
    rows: Vec<QueryResult>,
    query: &LiteralQuery,
    snapshot: QuerySnapshot,
    binding: &SnapshotBinding,
    limit: u64,
) -> Result<LiteralSearchResult, MegaError> {
    let mut matches = Vec::new();
    let mut scanned_bytes = 0;
    let mut last = None;
    let mut truncated = false;
    for row in rows {
        let body: Option<String> = row.try_get("", "body")?;
        let Some(body) = body else {
            truncated = true;
            break;
        };
        let matched = crate::ceres::traces::fragments::ascii_fold(&body).contains(&query.folded);
        scanned_bytes += body.len() as u64;
        // Resume at the last inspected row. Never skip the next unreturned
        // match, even when nonmatching fragments fill a bounded scan page.
        if matched && matches.len() as u64 == limit {
            truncated = true;
            break;
        }
        let position = (
            read_i64(&row, "sort_time")?,
            read_text(&row, "checkpoint_id")?,
            read_i64(&row, "byte_start")?,
            read_text(&row, "fragment_id")?,
        );
        if matched {
            matches.push(LiteralMatch {
                fragment_id: position.3.clone(),
                stream_id: read_text(&row, "stream_id")?,
                session_id: read_text(&row, "session_id")?,
                checkpoint_id: position.1.clone(),
                resource_id: read_text(&row, "resource_id")?,
                content_digest: read_text(&row, "content_digest")?,
                body,
                byte_start: position.2,
                byte_end: read_i64(&row, "byte_end")?,
                occurrence_count: read_i64(&row, "occurrences")? as u64,
            });
        }
        last = Some(position);
    }
    let next_cursor = last.filter(|_| truncated).map(|position| {
        let key = hex::encode(serde_json::json!(position).to_string());
        encode_cursor(binding, &snapshot, &key)
    });
    Ok(LiteralSearchResult {
        snapshot,
        matches,
        plan: if pattern_is_index_selective(query) {
            SearchPlan::IndexedTrigram
        } else {
            SearchPlan::BoundedScan
        },
        scanned_bytes,
        truncated,
        next_cursor,
    })
}

fn read_text(row: &QueryResult, column: &str) -> Result<String, MegaError> {
    row.try_get::<String>("", column)
        .map_err(|err| MegaError::Other(format!("literal search column {column}: {err}")))
}

fn read_i64(row: &QueryResult, column: &str) -> Result<i64, MegaError> {
    row.try_get::<i64>("", column)
        .map_err(|err| MegaError::Other(format!("literal search column {column}: {err}")))
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn publish(db: &DatabaseConnection, stream: &str, checkpoint: &str, resource: &str) {
        db.execute_unprepared(&format!(
          "INSERT INTO trace_snapshot_head(stream_id,generation,indexed_seq) VALUES ('{stream}',1,1);
           INSERT INTO trace_snapshot_session VALUES ('{stream}','sample','sample-id');
           INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state,attempt_count)
           VALUES ('{stream}','{stream}',1,'test','abc','indexed',1);
           INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,redacted,status,resource_id,byte_len,content_digest)
           VALUES ('{stream}',1,'{checkpoint}',1,'sample-id','sample',true,'complete','{resource}',64,repeat('a',64))"
        )).await.expect("publish search fixture");
    }

    /// A migrated test database with the reviewed `pg_trgm` extension.
    ///
    /// The cloned test database does not copy the server's shared extension,
    /// so it is installed here. The shared `pg_trgm` is never dropped.
    async fn search_test_db(temp_dir: &std::path::Path) -> DatabaseConnection {
        let db = crate::jupiter::tests::test_db_connection(temp_dir).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .expect("migrations");
        for sql in [
            "CREATE SCHEMA IF NOT EXISTS mega2_extensions AUTHORIZATION mega2_traces_ext_owner",
            "CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA mega2_extensions VERSION '1.6'",
        ] {
            db.execute_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                sql.to_owned(),
            ))
            .await
            .unwrap_or_else(|error| panic!("{sql}: {error}"));
        }
        db
    }

    #[tokio::test]
    async fn traces_snapshot_search_pins_unique_evidence_and_exact_utf8_ranges() {
        use crate::jupiter::service::{
            trace_query_service::{SearchRequest, read_search_page},
            trace_search_index_service::IndexState,
        };
        let dir = tempfile::tempdir().unwrap();
        let db = search_test_db(dir.path()).await;
        let stream = uuid::Uuid::new_v4().to_string();
        let [early, latest, added, a, b, c, d] =
            std::array::from_fn(|_| uuid::Uuid::new_v4().to_string());
        db.execute_unprepared(&format!("
            INSERT INTO trace_principal(id) VALUES ('{stream}');
            INSERT INTO trace_target(id,target_kind,project_path,active) VALUES ('{stream}','native','/search',true);
            INSERT INTO trace_stream(id,principal_id,target_id,source_repo_id,epoch_id,hash_kind,tip_oid)
                VALUES ('{stream}','{stream}','{stream}','test','{stream}','sha1','abc');
            INSERT INTO trace_checkpoint(id,stream_id,checkpoint_key,original_tree)
                SELECT c,'{stream}',c,'tree' FROM unnest(ARRAY['{early}','{latest}','{added}']) AS keys(c);
            INSERT INTO trace_resource(id,stream_id,checkpoint_id,ordinal,byte_start,byte_end)
                SELECT id,stream_id,id,0,0,120 FROM trace_checkpoint WHERE stream_id='{stream}';
        ")).await.unwrap();
        publish(&db, &stream, &early, &early).await;
        db.execute_unprepared(&format!("
            INSERT INTO trace_snapshot_session VALUES ('{stream}','libra:later','later');
            INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,capture_time,
                redacted,status,resource_id,byte_len,content_digest)
                VALUES ('{stream}',1,'{latest}',1,'later','sample',20,true,'complete','{latest}',120,repeat('b',64));
            INSERT INTO trace_fragment(id,stream_id,content_digest,index_version,body,ascii_fold)
                VALUES ('{a}','{stream}','a',1,'needle中','needle中'),('{b}','{stream}','b',1,'needle tail','needle tail'),
                       ('{c}','{stream}','c',1,'needle old','needle old'),('{d}','{stream}','d',1,'needle bad','needle bad');
            INSERT INTO trace_fragment_membership(id,stream_id,fragment_id,checkpoint_id,resource_id,byte_start)
                VALUES (gen_random_uuid()::text,'{stream}','{a}','{early}','{early}',0),(gen_random_uuid()::text,'{stream}','{a}','{latest}','{latest}',33),
                       (gen_random_uuid()::text,'{stream}','{b}','{early}','{early}',22),(gen_random_uuid()::text,'{stream}','{c}','{latest}','{latest}',NULL),
                       (gen_random_uuid()::text,'{stream}','{d}','{latest}','{latest}',119);
        ")).await.unwrap();
        let request = |q: &str, cursor: Option<String>| SearchRequest {
            stream_id: stream.clone(),
            query: LiteralQuery::new(q).unwrap(),
            limit: 1,
            cursor,
        };
        let first = read_search_page(&db, &IndexState::Ready, &request("needle", None))
            .await
            .unwrap();
        assert_eq!(first.items.len(), 1);
        let hit = &first.items[0];
        assert_eq!(hit.fragment_id, a);
        assert_eq!(hit.occurrence_count, 2);
        assert_eq!(hit.session_id, "later");
        assert_eq!(hit.checkpoint_id, latest);
        assert_eq!((hit.byte_start, hit.byte_end), (33, 42));
        let cursor = first.next_cursor.unwrap();
        assert!(matches!(
            read_search_page(
                &db,
                &IndexState::Ready,
                &request("other", Some(cursor.clone()))
            )
            .await,
            Err(TracesError::InvalidCursor)
        ));
        // Catch-up adds a new representative of the second fragment. The old
        // traversal must retain the earlier owner, range, and occurrence count.
        db.execute_unprepared(&format!("
            INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state)
                VALUES (gen_random_uuid()::text,'{stream}',2,'two','xyz','indexed');
            UPDATE trace_snapshot_head SET indexed_seq=2 WHERE stream_id='{stream}';
            INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,capture_time,
                redacted,status,resource_id,byte_len,content_digest)
                VALUES ('{stream}',1,'{added}',2,'later','sample',30,true,'complete','{added}',120,repeat('c',64));
            INSERT INTO trace_fragment_membership(id,stream_id,fragment_id,checkpoint_id,resource_id,byte_start)
                VALUES (gen_random_uuid()::text,'{stream}','{b}','{added}','{added}',80);
        ")).await.unwrap();
        let next = request("needle", Some(cursor));
        let last = read_search_page(&db, &IndexState::Ready, &next)
            .await
            .unwrap();
        assert_eq!(last.snapshot, first.snapshot);
        assert_eq!(last.items.len(), 1);
        assert_eq!(last.items[0].checkpoint_id, early);
        assert_eq!(last.items[0].occurrence_count, 1);
        assert_eq!((last.items[0].byte_start, last.items[0].byte_end), (22, 33));
        assert!(last.next_cursor.is_none());
        let fresh = read_search_page(&db, &IndexState::Ready, &request("needle", None))
            .await
            .unwrap();
        assert_eq!(fresh.items[0].checkpoint_id, added);
        assert_eq!(fresh.items[0].occurrence_count, 2);
        // Short-query scans may spend a whole page on nonmatches. They still
        // advance, without skipping the first eligible match of the next page.
        let budget = SearchBudget {
            scan_bytes_max: 11,
            ..SearchBudget::from_protocol_limits()
        };
        let short = LiteralQuery::new("中").unwrap();
        let empty = search_page(&db, &short, &stream, budget, None, 1)
            .await
            .unwrap();
        assert!(empty.matches.is_empty());
        assert_eq!(empty.scanned_bytes, 11);
        let found = search_page(
            &db,
            &short,
            &stream,
            budget,
            Some(&empty.next_cursor.unwrap()),
            1,
        )
        .await
        .unwrap();
        assert_eq!(found.matches[0].checkpoint_id, latest);
        assert!(found.next_cursor.is_none());
        db.execute_unprepared(&format!(
            "UPDATE trace_snapshot_head SET generation=2 WHERE stream_id='{stream}'"
        ))
        .await
        .unwrap();
        assert!(matches!(
            read_search_page(&db, &IndexState::Ready, &next).await,
            Err(TracesError::InvalidCursor)
        ));
    }

    #[tokio::test]
    async fn literal_query_binding_matches_literal_text_in_a_real_database() {
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        let temp_dir = tempfile::TempDir::new().expect("temp dir");
        let db = crate::jupiter::tests::test_db_connection(temp_dir.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .expect("migrations");
        let owner = Uuid::new_v4().to_string();
        let target = Uuid::new_v4().to_string();
        let stream = Uuid::new_v4().to_string();
        let checkpoint = Uuid::new_v4().to_string();
        let resource = Uuid::new_v4().to_string();
        let now = chrono::Utc::now().fixed_offset();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(owner.clone()),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("principal");
        crate::callisto::trace_target::ActiveModel {
            id: Set(target.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/project/{target}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("target");
        crate::callisto::trace_stream::ActiveModel {
            id: Set(stream.clone()),
            principal_id: Set(owner),
            target_id: Set(target),
            source_repo_id: Set("search-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("stream");
        crate::callisto::trace_checkpoint::ActiveModel {
            id: Set(checkpoint.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_key: Set("search-checkpoint".to_owned()),
            original_tree: Set("a".repeat(40)),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("checkpoint");
        crate::callisto::trace_resource::ActiveModel {
            id: Set(resource.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_id: Set(checkpoint.clone()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(11),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("resource");
        publish(&db, &stream, &checkpoint, &resource).await;
        for (body, folded) in [
            ("100% pure", "100% pure"),
            ("100X pure", "100x pure"),
            ("a_b pure", "a_b pure"),
        ] {
            let fragment = Uuid::new_v4().to_string();
            crate::callisto::trace_fragment::ActiveModel {
                id: Set(fragment.clone()),
                stream_id: Set(stream.clone()),
                content_digest: Set(Uuid::new_v4().to_string()),
                index_version: Set(1),
                body: Set(body.to_owned()),
                ascii_fold: Set(folded.to_owned()),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .expect("fragment");
            crate::callisto::trace_fragment::membership::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                fragment_id: Set(fragment),
                stream_id: Set(stream.clone()),
                checkpoint_id: Set(checkpoint.clone()),
                resource_id: Set(resource.clone()),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .expect("membership");
        }
        db.execute_unprepared(&format!(
            "UPDATE trace_fragment_membership SET byte_start=3 WHERE stream_id='{stream}'"
        ))
        .await
        .unwrap();

        // ASCII letters compare case-insensitively, so `100X` matches `100x pure`.
        let folded_case = LiteralQuery::new("100X").expect("query");
        let matches = literal_search(&db, &folded_case, &stream, 10)
            .await
            .expect("literal search");
        assert_eq!(matches.len(), 1, "{matches:?}");
        assert_eq!(matches[0].body, "100X pure");

        // A percent sign in the query is literal, never a wildcard.
        let percent = LiteralQuery::new("100%").expect("query");
        let matches = literal_search(&db, &percent, &stream, 10)
            .await
            .expect("literal search");
        assert_eq!(matches.len(), 1, "{matches:?}");
        assert_eq!(matches[0].body, "100% pure");
        assert!(
            !matches.iter().any(|row| row.body == "100X pure"),
            "the percent sign must not act as a wildcard: {matches:?}"
        );

        // An underscore in the query is literal, never a single-character wildcard.
        let underscore = LiteralQuery::new("a_b").expect("query");
        let matches = literal_search(&db, &underscore, &stream, 10)
            .await
            .expect("literal search");
        assert_eq!(matches.len(), 1, "{matches:?}");
        assert_eq!(matches[0].body, "a_b pure");

        let other = LiteralQuery::new("100%").expect("query");
        let matches = literal_search(&db, &other, &Uuid::new_v4().to_string(), 10)
            .await
            .expect("literal search");
        assert!(matches.is_empty(), "{matches:?}");
    }

    #[test]
    fn literal_query_binding_uses_parameters_only() {
        let query = LiteralQuery::new("a%b_c").expect("query");
        let statement = literal_search_statement(&query, "stream", 20);
        let sql = statement.sql.to_string();
        assert!(!sql.contains("a%b_c"), "{sql}");
        assert!(
            sql.contains("$1") && sql.contains("$2") && sql.contains("$3"),
            "{sql}"
        );
        assert!(sql.contains("ESCAPE"), "{sql}");
    }

    #[tokio::test]
    async fn literal_search_sql_uses_the_gin_index_and_falls_back_to_a_bounded_scan() {
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        let temp_dir = tempfile::TempDir::new().expect("temp dir");
        let db = search_test_db(temp_dir.path()).await;
        let owner = Uuid::new_v4().to_string();
        let target = Uuid::new_v4().to_string();
        let stream = Uuid::new_v4().to_string();
        let checkpoint = Uuid::new_v4().to_string();
        let resource = Uuid::new_v4().to_string();
        let now = chrono::Utc::now().fixed_offset();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(owner.clone()),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("principal");
        crate::callisto::trace_target::ActiveModel {
            id: Set(target.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/project/{target}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("target");
        crate::callisto::trace_stream::ActiveModel {
            id: Set(stream.clone()),
            principal_id: Set(owner),
            target_id: Set(target),
            source_repo_id: Set("search-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("stream");
        crate::callisto::trace_checkpoint::ActiveModel {
            id: Set(checkpoint.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_key: Set("search-checkpoint".to_owned()),
            original_tree: Set("a".repeat(40)),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("checkpoint");
        crate::callisto::trace_resource::ActiveModel {
            id: Set(resource.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_id: Set(checkpoint.clone()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(11),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("resource");
        publish(&db, &stream, &checkpoint, &resource).await;
        for (body, folded) in [
            ("100% pure", "100% pure"),
            ("100X pure", "100x pure"),
            ("a_b pure", "a_b pure"),
            ("hello world", "hello world"),
        ] {
            let fragment = Uuid::new_v4().to_string();
            crate::callisto::trace_fragment::ActiveModel {
                id: Set(fragment.clone()),
                stream_id: Set(stream.clone()),
                content_digest: Set(Uuid::new_v4().to_string()),
                index_version: Set(1),
                body: Set(body.to_owned()),
                ascii_fold: Set(folded.to_owned()),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .expect("fragment");
            crate::callisto::trace_fragment::membership::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                fragment_id: Set(fragment),
                stream_id: Set(stream.clone()),
                checkpoint_id: Set(checkpoint.clone()),
                resource_id: Set(resource.clone()),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .expect("membership");
        }
        db.execute_unprepared(&format!(
            "UPDATE trace_fragment_membership SET byte_start=3 WHERE stream_id='{stream}'"
        ))
        .await
        .unwrap();

        let budget = SearchBudget::from_protocol_limits();

        // A pattern with a three-character literal run uses the GIN candidate
        // plan.
        let query = LiteralQuery::new("hello").expect("query");
        assert!(pattern_is_index_selective(&query));
        let result = bounded_literal_search(&db, &query, &stream, budget)
            .await
            .expect("indexed search");
        assert_eq!(result.plan, SearchPlan::IndexedTrigram);
        assert_eq!(result.matches.len(), 1, "{:?}", result.matches);
        assert_eq!(result.matches[0].body, "hello world");

        // A three-character literal run is selective, even with an escaped
        // metacharacter, because the escape keeps the run literal.
        let query = LiteralQuery::new("a_b").expect("query");
        assert!(pattern_is_index_selective(&query));
        let result = bounded_literal_search(&db, &query, &stream, budget)
            .await
            .expect("bounded search");
        assert_eq!(result.plan, SearchPlan::IndexedTrigram);
        assert_eq!(result.matches.len(), 1, "{:?}", result.matches);
        assert_eq!(result.matches[0].body, "a_b pure");

        // A literal run shorter than three characters cannot narrow the
        // index, so the search falls back to the bounded scan.
        let query = LiteralQuery::new("a_").expect("query");
        assert!(!pattern_is_index_selective(&query));
        let result = bounded_literal_search(&db, &query, &stream, budget)
            .await
            .expect("bounded search");
        assert_eq!(result.plan, SearchPlan::BoundedScan);
        assert_eq!(result.matches.len(), 1, "{:?}", result.matches);
        assert_eq!(result.matches[0].body, "a_b pure");
        assert!(result.scanned_bytes <= budget.scan_bytes_max);

        // The bounded scan reads at most the configured byte budget.
        let small = SearchBudget {
            scan_bytes_max: 0,
            ..budget
        };
        let query = LiteralQuery::new("a_").expect("query");
        let result = bounded_literal_search(&db, &query, &stream, small)
            .await
            .expect("bounded search");
        assert_eq!(result.plan, SearchPlan::BoundedScan);
        assert!(result.matches.is_empty(), "{:?}", result.matches);
        assert!(result.truncated);
        assert_eq!(result.scanned_bytes, 0);
    }

    #[tokio::test]
    async fn literal_search_sql_reports_the_timeout_and_bounds_the_candidates() {
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        let temp_dir = tempfile::TempDir::new().expect("temp dir");
        let db = search_test_db(temp_dir.path()).await;
        let owner = Uuid::new_v4().to_string();
        let target = Uuid::new_v4().to_string();
        let stream = Uuid::new_v4().to_string();
        let checkpoint = Uuid::new_v4().to_string();
        let resource = Uuid::new_v4().to_string();
        let now = chrono::Utc::now().fixed_offset();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(owner.clone()),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("principal");
        crate::callisto::trace_target::ActiveModel {
            id: Set(target.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/project/{target}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("target");
        crate::callisto::trace_stream::ActiveModel {
            id: Set(stream.clone()),
            principal_id: Set(owner),
            target_id: Set(target),
            source_repo_id: Set("search-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("stream");
        crate::callisto::trace_checkpoint::ActiveModel {
            id: Set(checkpoint.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_key: Set("search-checkpoint".to_owned()),
            original_tree: Set("a".repeat(40)),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("checkpoint");
        crate::callisto::trace_resource::ActiveModel {
            id: Set(resource.clone()),
            stream_id: Set(stream.clone()),
            checkpoint_id: Set(checkpoint.clone()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(11),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("resource");
        publish(&db, &stream, &checkpoint, &resource).await;
        for index in 0..5 {
            let fragment = Uuid::new_v4().to_string();
            crate::callisto::trace_fragment::ActiveModel {
                id: Set(fragment.clone()),
                stream_id: Set(stream.clone()),
                content_digest: Set(Uuid::new_v4().to_string()),
                index_version: Set(1),
                body: Set(format!("needle body {index}")),
                ascii_fold: Set(format!("needle body {index}")),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .expect("fragment");
            crate::callisto::trace_fragment::membership::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                fragment_id: Set(fragment),
                stream_id: Set(stream.clone()),
                checkpoint_id: Set(checkpoint.clone()),
                resource_id: Set(resource.clone()),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .expect("membership");
        }
        db.execute_unprepared(&format!(
            "UPDATE trace_fragment_membership SET byte_start=3 WHERE stream_id='{stream}'"
        ))
        .await
        .unwrap();

        // The candidate cap stops the search at the requested number.
        let budget = SearchBudget {
            candidate_limit: 2,
            ..SearchBudget::from_protocol_limits()
        };
        let query = LiteralQuery::new("needle").expect("query");
        let result = bounded_literal_search(&db, &query, &stream, budget)
            .await
            .expect("capped search");
        assert_eq!(result.plan, SearchPlan::IndexedTrigram);
        assert_eq!(result.matches.len(), 2, "{:?}", result.matches);

        // A statement timeout is reported as a timeout, not as "no match".
        // The same mechanism the search uses is exercised here: the timeout
        // is set on the transaction and the server cancels the statement.
        let txn = db.begin().await.expect("transaction");
        txn.execute_unprepared("SET LOCAL statement_timeout = '1ms'")
            .await
            .expect("statement timeout");
        let error = txn
            .query_all_raw(Statement::from_string(
                DatabaseBackend::Postgres,
                "SELECT pg_sleep(5)",
            ))
            .await
            .expect_err("timeout");
        assert!(is_timeout_error(&MegaError::Db(error)), "timeout error");
        txn.rollback().await.expect("rollback");
    }
}
