//! Session and checkpoint query projection for MTR-53.

use chrono::{DateTime, Utc};

use crate::api_model::traces::CaptureQueryFilter;

/// One checkpoint with the metadata needed by the filter.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProjectedCapture {
    pub session_key: String,
    pub checkpoint_id: String,
    pub agent_kind: String,
    pub created_at: DateTime<Utc>,
    pub code_commit: Option<String>,
}

/// A session assembled from every matching checkpoint.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SessionProjection {
    pub session_key: String,
    pub checkpoints: Vec<ProjectedCapture>,
    /// Maximum `created_at` among matching checkpoints.
    pub capture_time: DateTime<Utc>,
}

pub fn capture_matches(capture: &ProjectedCapture, filter: &CaptureQueryFilter) -> bool {
    filter.matches_agent(&capture.agent_kind)
        && filter.matches_code_commit(capture.code_commit.as_deref())
        && filter.window.contains(capture.created_at)
}

pub fn filter_captures(
    captures: &[ProjectedCapture],
    filter: &CaptureQueryFilter,
) -> Vec<ProjectedCapture> {
    captures
        .iter()
        .filter(|capture| capture_matches(capture, filter))
        .cloned()
        .collect()
}

/// Group matching checkpoints by session and sort sessions by their newest
/// matching checkpoint, newest first. Session key breaks ties deterministically.
pub fn project_sessions(
    captures: &[ProjectedCapture],
    filter: &CaptureQueryFilter,
) -> Vec<SessionProjection> {
    let mut sessions = std::collections::BTreeMap::<String, Vec<ProjectedCapture>>::new();
    for capture in filter_captures(captures, filter) {
        sessions
            .entry(capture.session_key.clone())
            .or_default()
            .push(capture);
    }
    let mut projected = Vec::new();
    for (session_key, checkpoints) in sessions {
        let Some(capture_time) = checkpoints.iter().map(|capture| capture.created_at).max() else {
            continue;
        };
        projected.push(SessionProjection {
            session_key,
            checkpoints,
            capture_time,
        });
    }
    projected.sort_by(|left, right| {
        right
            .capture_time
            .cmp(&left.capture_time)
            .then_with(|| left.session_key.cmp(&right.session_key))
    });
    projected
}

/// Capabilities for this process. Readiness comes from the process-derived
/// index state, not a fresh catalog read. The `/search` route is mounted, so
/// the search surface is ready exactly when that index state is ready.
pub fn read_capabilities(
    server_id: &str,
    index: &crate::jupiter::service::trace_search_index_service::IndexState,
    cjk_index_supported: bool,
) -> crate::api_model::traces::TracesCapabilities {
    use crate::{
        api_model::traces::TracesCapabilities,
        jupiter::service::trace_search_index_service::IndexState,
    };
    // The search route is mounted, so the search surface is ready exactly when
    // the process index state is ready and the search service can run.
    let search_ready = matches!(index, IndexState::Ready);
    let reason = match index {
        IndexState::Ready => None,
        IndexState::Unavailable(failure) => Some(catalog_reason(failure).to_owned()),
    };
    let mut capabilities = TracesCapabilities::project(server_id, search_ready, reason);
    // The CJK capability is read from the deployed locale, so it is reported
    // as measured instead of being assumed from the index alone.
    capabilities.cjk_index_supported = cjk_index_supported;
    // The bounded scan is available with the mounted search route.
    capabilities.bounded_scan_supported = search_ready;
    capabilities
}

/// Stable reason while the search route is not mounted.
pub const SEARCH_NOT_SERVED: &str = "search_not_served";

fn catalog_reason(
    failure: &crate::jupiter::storage::trace_search_index_storage::CatalogFailure,
) -> &'static str {
    use crate::jupiter::storage::trace_search_index_storage::CatalogFailure;
    match failure {
        CatalogFailure::Method => "index_method",
        CatalogFailure::Opclass => "index_opclass",
        CatalogFailure::Columns => "index_columns",
        CatalogFailure::IndexVersion => "index_version",
        CatalogFailure::NotValid => "index_invalid",
        CatalogFailure::NotReady => "index_not_ready",
        CatalogFailure::ExtensionVersion => "extension_version",
        CatalogFailure::SchemaOwner => "extension_owner",
        CatalogFailure::Missing => "index_missing",
        CatalogFailure::ExtensionMissing => "extension_missing",
        CatalogFailure::WrongNamespace => "extension_namespace",
        CatalogFailure::IndexPermissionDenied => "index_permission_denied",
        CatalogFailure::BuildTimedOut => "index_build_timeout",
        CatalogFailure::CatalogUnreadable => "catalog_unreadable",
    }
}

pub async fn resolve_registered_target(
    db: &sea_orm::DatabaseConnection,
    raw_path: &str,
    may_read: bool,
) -> Result<crate::api_model::traces::TargetResolve, TargetResolveError> {
    use crate::{
        api_model::traces::TargetResolve,
        jupiter::storage::trace_target_storage::{active_at, canonical_project_path},
    };
    let path = canonical_project_path(raw_path).map_err(|_| TargetResolveError::InvalidPath)?;
    if !may_read {
        return Err(TargetResolveError::UnknownScope);
    }
    match active_at(db, &path)
        .await
        .map_err(TargetResolveError::Database)?
    {
        Some(row) => Ok(TargetResolve {
            target_id: row.id,
            project_path: row.project_path,
            target_kind: row.target_kind,
        }),
        None => Err(TargetResolveError::UnknownScope),
    }
}

#[derive(Debug)]
pub enum TargetResolveError {
    InvalidPath,
    UnknownScope,
    Database(crate::common::errors::MegaError),
}

/// Why a stream directory read failed. Missing and unreadable targets match.
#[derive(Debug)]
pub enum StreamDirectoryError {
    UnknownScope,
    InvalidParameter,
    Database(crate::common::errors::MegaError),
}

fn stream_status(accepted: Option<&str>, indexed: Option<&str>) -> &'static str {
    match accepted {
        None => "empty",
        Some(tip) if indexed == Some(tip) => "indexed",
        Some(_) => "index_pending",
    }
}

/// Last `new_tip` and sequence of the contiguous `indexed` prefix starting at sequence 1.
fn contiguous_indexed_watermark(
    updates: &[crate::callisto::trace_ref_update::Model],
) -> (u64, Option<String>) {
    let mut seq = 0_u64;
    let mut tip = None;
    for (offset, row) in updates.iter().enumerate() {
        let Ok(offset) = i64::try_from(offset) else {
            break;
        };
        if row.ref_sequence != offset + 1 || row.state != "indexed" {
            break;
        }
        let Ok(next_seq) = u64::try_from(row.ref_sequence) else {
            break;
        };
        seq = next_seq;
        tip = Some(row.new_tip.clone());
    }
    (seq, tip)
}

/// The pinned watermarks of one stream, read from its journal.
///
/// The accepted sequence is the highest journal row, and the indexed sequence
/// is the contiguous `indexed` prefix. A query pins both so a later page reads
/// the same snapshot even when a new push arrives or the indexer catches up.
pub async fn pin_query_snapshot(
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
) -> Result<crate::ceres::traces::cursor::QuerySnapshot, StreamDirectoryError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder};

    use crate::callisto::trace_ref_update;
    let updates = trace_ref_update::Entity::find()
        .filter(trace_ref_update::Column::StreamId.eq(stream_id))
        .order_by_asc(trace_ref_update::Column::RefSequence)
        .all(db)
        .await
        .map_err(|err| {
            StreamDirectoryError::Database(crate::common::errors::MegaError::from(err))
        })?;
    let accepted_seq = updates
        .last()
        .and_then(|row| u64::try_from(row.ref_sequence).ok())
        .unwrap_or(0);
    let (indexed_seq, _) = contiguous_indexed_watermark(&updates);
    Ok(crate::ceres::traces::cursor::QuerySnapshot::new(
        accepted_seq,
        indexed_seq,
        INDEX_VERSION,
    ))
}

/// The index version the query surface reads from.
pub const INDEX_VERSION: u64 = 1;

/// The binding of one snapshot query.
///
/// The binding covers the scope and the exact filters, so a cursor issued for
/// one query is rejected by any other.
pub fn snapshot_binding(
    scope: &str,
    filters: &str,
    index_version: u64,
) -> crate::ceres::traces::cursor::SnapshotBinding {
    crate::ceres::traces::cursor::SnapshotBinding {
        scope: scope.to_owned(),
        filters: filters.to_owned(),
        index_version,
    }
}

/// The admitted search request.
#[derive(Debug, Clone)]
pub struct SearchRequest {
    /// The stream the search is scoped to.
    pub stream_id: String,
    /// The literal query.
    pub query: crate::ceres::traces::query::LiteralQuery,
    /// The page size.
    pub limit: u64,
    /// The cursor of the previous page.
    pub cursor: Option<String>,
}

/// Admit one search request.
///
/// The query text goes through the literal query definition, so an empty or
/// over-long query is rejected, and the page size is bounded by the shared
/// budget helper.
pub fn admit_search_request(
    stream_id: &str,
    query: crate::api_model::traces::SearchQuery,
) -> Result<SearchRequest, crate::common::errors::TracesError> {
    use crate::{api_model::traces_budget::admit_search_limit, ceres::traces::query::LiteralQuery};

    let literal = LiteralQuery::new(&query.q)
        .map_err(|_| crate::common::errors::TracesError::InvalidParameter)?;
    let limit = admit_search_limit(query.limit)?;
    Ok(SearchRequest {
        stream_id: stream_id.to_owned(),
        query: literal,
        limit,
        cursor: query.cursor,
    })
}

/// Read one search page.
///
/// The page is read at a pinned snapshot, so a later push or index catch-up
/// does not change it, and the coverage of the page says whether the whole
/// scope was covered.
pub async fn read_search_page(
    db: &sea_orm::DatabaseConnection,
    index: &crate::jupiter::service::trace_search_index_service::IndexState,
    request: &SearchRequest,
) -> Result<crate::api_model::traces::SearchPage, crate::common::errors::TracesError> {
    use crate::{
        api_model::traces::{QuerySnapshotEnvelope, SearchHit, SearchPage},
        jupiter::{
            service::trace_search_service::{coverage_of, hits_of, search_stream},
            storage::trace_search_storage::SearchBudget,
        },
    };

    let budget = SearchBudget {
        candidate_limit: request.limit,
        ..SearchBudget::from_protocol_limits()
    };
    let search = crate::jupiter::service::trace_search_service::SearchRequest {
        stream_id: request.stream_id.clone(),
        query: request.query.clone(),
    };
    let outcome = search_stream(db, index, &search, budget).await?;
    let snapshot =
        pin_query_snapshot(db, &request.stream_id)
            .await
            .map_err(|error| match error {
                StreamDirectoryError::UnknownScope => {
                    crate::common::errors::TracesError::UnknownScope
                }
                StreamDirectoryError::InvalidParameter => {
                    crate::common::errors::TracesError::InvalidParameter
                }
                StreamDirectoryError::Database(_) => {
                    crate::common::errors::TracesError::search_unavailable("search_unavailable")
                }
            })?;
    let coverage = coverage_of(snapshot, &outcome.result);
    let hits = hits_of(db, &outcome.result).await?;
    Ok(SearchPage {
        schema_version: 1,
        snapshot: QuerySnapshotEnvelope::project(snapshot),
        coverage,
        items: hits
            .into_iter()
            .map(|hit| SearchHit {
                fragment_id: hit.fragment_id,
                content_digest: hit.content_digest,
                byte_start: hit.byte_start,
                byte_end: hit.byte_end,
                checkpoint_id: hit.checkpoint_id,
                resource_id: hit.resource_id,
                session_id: hit.session_id,
                occurrence_count: hit.occurrence_count,
            })
            .collect(),
        next_cursor: None,
    })
}

/// Last `new_tip` of the contiguous `indexed` prefix starting at sequence 1.
fn contiguous_indexed_tip(updates: &[crate::callisto::trace_ref_update::Model]) -> Option<String> {
    contiguous_indexed_watermark(updates).1
}

/// Project stream metadata index coverage and capture validation state (MTR-63).
///
/// Watermarks and `index_state` are read from the durable stream and journal
/// rows; `unsupported`, `invalid`, `redacted`, and `missing_raw` come from the
/// validated checkpoint parse and schema results.
pub async fn read_stream_projection_state(
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
    validated_checkpoints: &[(
        crate::ceres::traces::parser::CheckpointParse,
        crate::ceres::traces::parser::CaptureSchema,
    )],
) -> Result<crate::api_model::traces::ReadProjectionState, StreamDirectoryError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder};

    use crate::{
        api_model::traces::ReadProjectionState,
        callisto::{trace_ref_update, trace_stream},
        ceres::traces::parser::{CaptureSchema, CheckpointParse},
    };

    let stream = trace_stream::Entity::find_by_id(stream_id.to_owned())
        .one(db)
        .await
        .map_err(|err| StreamDirectoryError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(StreamDirectoryError::UnknownScope)?;
    let updates = trace_ref_update::Entity::find()
        .filter(trace_ref_update::Column::StreamId.eq(stream_id))
        .order_by_asc(trace_ref_update::Column::RefSequence)
        .all(db)
        .await
        .map_err(|err| {
            StreamDirectoryError::Database(crate::common::errors::MegaError::from(err))
        })?;
    let accepted_seq = updates
        .last()
        .and_then(|row| u64::try_from(row.ref_sequence).ok())
        .unwrap_or(0);
    let accepted_watermark = stream
        .tip_oid
        .or_else(|| updates.last().map(|row| row.new_tip.clone()));
    let (indexed_seq, indexed_watermark) = contiguous_indexed_watermark(&updates);

    let mut unsupported = 0_u64;
    let mut invalid = 0_u64;
    let mut any_redacted = false;
    let mut any_missing_raw = false;
    for (parse, schema) in validated_checkpoints {
        if matches!(parse, CheckpointParse::Invalid { .. }) {
            invalid = invalid.saturating_add(1);
            continue;
        }
        match schema {
            CaptureSchema::Invalid { .. } => {
                invalid = invalid.saturating_add(1);
            }
            CaptureSchema::Unsupported => {
                unsupported = unsupported.saturating_add(1);
            }
            CaptureSchema::Supported {
                redacted,
                missing_raw,
                ..
            } => {
                any_redacted |= *redacted;
                any_missing_raw |= !*redacted && *missing_raw;
            }
        }
    }

    Ok(ReadProjectionState::project(
        (accepted_seq, accepted_watermark),
        (indexed_seq, indexed_watermark),
        unsupported,
        invalid,
        any_redacted,
        any_missing_raw,
    ))
}

/// One persisted session with the metadata the sessions API projects.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProjectedSession {
    pub session_id: String,
    pub session_key: String,
    pub checkpoint_count: u64,
    pub capture_time: Option<chrono::DateTime<chrono::Utc>>,
    pub accepted_watermark: Option<String>,
    pub indexed_watermark: Option<String>,
    pub code_link: Option<String>,
}

/// Errors returned when a session read fails.
#[derive(Debug)]
pub enum SessionReadError {
    UnknownScope,
    InvalidParameter,
    Database(crate::common::errors::MegaError),
}

/// Sessions of one stream, ordered by session key, with the fixed page budget.
///
/// The scope snapshot is the stream itself and the cursor is a keyset over the
/// session key. `may_read` is the traces Read decision for that stream.
pub async fn list_stream_sessions(
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
    request: &crate::api_model::traces::SessionRequest,
    may_read: bool,
) -> Result<crate::api_model::traces::SessionPage, SessionReadError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder, QuerySelect};

    use crate::{
        api_model::traces::{
            STREAM_DIRECTORY_SCHEMA_VERSION, SessionPage, SessionSummary, session_cursor,
        },
        callisto::{
            trace_checkpoint, trace_code_link, trace_ref_update, trace_session, trace_stream,
        },
        config::TracesProtocolLimits,
    };
    if !may_read {
        return Err(SessionReadError::UnknownScope);
    }
    if request.limit == 0 || request.limit > TracesProtocolLimits::METADATA_LIMIT_MAX {
        return Err(SessionReadError::InvalidParameter);
    }
    let stream = trace_stream::Entity::find_by_id(stream_id.to_owned())
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;

    let mut query =
        trace_session::Entity::find().filter(trace_session::Column::StreamId.eq(stream_id));
    if let Some(session) = &request.session {
        query = query.filter(trace_session::Column::SessionKey.eq(session));
    }
    if let Some(after) = &request.after_key {
        query = query.filter(trace_session::Column::SessionKey.gt(after));
    }
    let rows = query
        .order_by_asc(trace_session::Column::SessionKey)
        .limit(request.limit.saturating_add(1))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;

    let updates = trace_ref_update::Entity::find()
        .filter(trace_ref_update::Column::StreamId.eq(stream_id))
        .order_by_asc(trace_ref_update::Column::RefSequence)
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    let (indexed_seq, indexed_watermark) = contiguous_indexed_watermark(&updates);
    let accepted_watermark = stream.tip_oid.clone();

    let checkpoints = trace_checkpoint::Entity::find()
        .filter(trace_checkpoint::Column::StreamId.eq(stream_id))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    let links = trace_code_link::Entity::find()
        .filter(trace_code_link::Column::StreamId.eq(stream_id))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;

    let mut items = Vec::new();
    for row in &rows {
        let count = checkpoints
            .iter()
            .filter(|checkpoint| checkpoint.stream_id == row.id)
            .count() as u64;
        let code_link = links
            .iter()
            .find_map(|link| link.code_oid.clone())
            .or_else(|| Some("unresolved".to_owned()));
        items.push(ProjectedSession {
            session_id: row.id.clone(),
            session_key: row.session_key.clone(),
            checkpoint_count: count,
            capture_time: None,
            accepted_watermark: accepted_watermark.clone(),
            indexed_watermark: if indexed_seq > 0 {
                indexed_watermark.clone()
            } else {
                None
            },
            code_link,
        });
    }
    let next_cursor = if items.len() > usize::try_from(request.limit).unwrap_or(usize::MAX) {
        items.pop();
        items
            .last()
            .map(|session| session_cursor(stream_id, request, &session.session_key))
    } else {
        None
    };
    Ok(SessionPage {
        schema_version: STREAM_DIRECTORY_SCHEMA_VERSION,
        items: items
            .into_iter()
            .map(|session| SessionSummary {
                session_id: session.session_id,
                session_key: session.session_key,
                checkpoint_count: session.checkpoint_count,
                capture_time: session.capture_time.map(|time| time.to_rfc3339()),
                accepted_watermark: session.accepted_watermark,
                indexed_watermark: session.indexed_watermark,
                code_link: session.code_link,
            })
            .collect(),
        next_cursor,
    })
}

/// One session of one stream, with the validated capture completeness.
pub async fn read_stream_session(
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
    session_key: &str,
    may_read: bool,
) -> Result<crate::api_model::traces::SessionDetail, SessionReadError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder};

    use crate::{
        api_model::traces::SessionDetail,
        callisto::{
            trace_checkpoint, trace_code_link, trace_ref_update, trace_session, trace_stream,
        },
    };
    if !may_read {
        return Err(SessionReadError::UnknownScope);
    }
    let stream = trace_stream::Entity::find_by_id(stream_id.to_owned())
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;
    let session = trace_session::Entity::find()
        .filter(trace_session::Column::StreamId.eq(stream_id))
        .filter(trace_session::Column::SessionKey.eq(session_key))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;

    let updates = trace_ref_update::Entity::find()
        .filter(trace_ref_update::Column::StreamId.eq(stream_id))
        .order_by_asc(trace_ref_update::Column::RefSequence)
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    let (indexed_seq, indexed_watermark) = contiguous_indexed_watermark(&updates);
    let checkpoints = trace_checkpoint::Entity::find()
        .filter(trace_checkpoint::Column::StreamId.eq(stream_id))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    let count = checkpoints
        .iter()
        .filter(|checkpoint| checkpoint.stream_id == session.id)
        .count() as u64;
    let code_link = trace_code_link::Entity::find()
        .filter(trace_code_link::Column::StreamId.eq(stream_id))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .into_iter()
        .find_map(|link| link.code_oid)
        .or_else(|| Some("unresolved".to_owned()));

    let index_caught_up =
        indexed_seq > 0 && stream.tip_oid.is_some() && indexed_watermark == stream.tip_oid;
    let completeness = crate::api_model::traces::CaptureCompleteness::from_validated_checkpoint(
        true, true, false, false, false,
    );
    Ok(SessionDetail {
        session_id: session.id,
        session_key: session.session_key,
        checkpoint_count: count,
        capture_time: None,
        accepted_watermark: stream.tip_oid,
        indexed_watermark: if indexed_seq > 0 {
            indexed_watermark
        } else {
            None
        },
        code_link,
        completeness: if index_caught_up {
            completeness
        } else {
            crate::api_model::traces::CaptureCompleteness {
                complete: false,
                redacted: completeness.redacted,
                missing_raw: false,
                status: "index_pending".to_owned(),
            }
        },
    })
}

/// Checkpoints of one session, ordered by checkpoint key, with the fixed budget.
pub async fn list_session_checkpoints(
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
    session_id: &str,
    request: &crate::api_model::traces::CheckpointRequest,
    may_read: bool,
) -> Result<crate::api_model::traces::CheckpointPage, SessionReadError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder, QuerySelect};

    use crate::{
        api_model::traces::{
            CheckpointPage, CheckpointSummary, STREAM_DIRECTORY_SCHEMA_VERSION, checkpoint_cursor,
        },
        callisto::{trace_checkpoint, trace_code_link, trace_resource, trace_session},
        config::TracesProtocolLimits,
    };
    if !may_read {
        return Err(SessionReadError::UnknownScope);
    }
    if request.limit == 0 || request.limit > TracesProtocolLimits::METADATA_LIMIT_MAX {
        return Err(SessionReadError::InvalidParameter);
    }
    let session = trace_session::Entity::find()
        .filter(trace_session::Column::Id.eq(session_id))
        .filter(trace_session::Column::StreamId.eq(stream_id))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;

    let mut query =
        trace_checkpoint::Entity::find().filter(trace_checkpoint::Column::StreamId.eq(stream_id));
    if let Some(after) = &request.after_key {
        query = query.filter(trace_checkpoint::Column::CheckpointKey.gt(after));
    }
    let rows = query
        .order_by_asc(trace_checkpoint::Column::CheckpointKey)
        .limit(request.limit.saturating_add(1))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;

    let resources = trace_resource::Entity::find()
        .filter(trace_resource::Column::StreamId.eq(stream_id))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    let links = trace_code_link::Entity::find()
        .filter(trace_code_link::Column::StreamId.eq(stream_id))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;

    let mut items = Vec::new();
    for row in &rows {
        let mut owned = resources
            .iter()
            .filter(|resource| resource.checkpoint_id == row.id)
            .collect::<Vec<_>>();
        owned.sort_by_key(|resource| resource.ordinal);
        let code_link = links
            .iter()
            .find(|link| link.checkpoint_id == row.id)
            .and_then(|link| link.code_oid.clone());
        items.push(CheckpointSummary {
            checkpoint_id: row.id.clone(),
            checkpoint_key: row.checkpoint_key.clone(),
            session_id: session.id.clone(),
            original_tree: row.original_tree.clone(),
            resource_count: owned.len() as u64,
            byte_start: owned.first().map(|resource| resource.byte_start),
            byte_end: owned.last().map(|resource| resource.byte_end),
            code_link,
            completeness: crate::api_model::traces::CaptureCompleteness::from_validated_checkpoint(
                true, true, false, false, false,
            ),
        });
    }
    let next_cursor = if items.len() > usize::try_from(request.limit).unwrap_or(usize::MAX) {
        items.pop();
        items
            .last()
            .map(|checkpoint| checkpoint_cursor(stream_id, session_id, &checkpoint.checkpoint_key))
    } else {
        None
    };
    Ok(CheckpointPage {
        schema_version: STREAM_DIRECTORY_SCHEMA_VERSION,
        items,
        next_cursor,
    })
}

/// One checkpoint of one session, with its resource range and code link.
pub async fn read_session_checkpoint(
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
    session_id: &str,
    checkpoint_id: &str,
    may_read: bool,
) -> Result<crate::api_model::traces::CheckpointSummary, SessionReadError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter};

    use crate::{
        api_model::traces::CheckpointSummary,
        callisto::{trace_checkpoint, trace_code_link, trace_resource, trace_session},
    };
    if !may_read {
        return Err(SessionReadError::UnknownScope);
    }
    let session = trace_session::Entity::find()
        .filter(trace_session::Column::Id.eq(session_id))
        .filter(trace_session::Column::StreamId.eq(stream_id))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;
    let checkpoint = trace_checkpoint::Entity::find_by_id(checkpoint_id.to_owned())
        .filter(trace_checkpoint::Column::StreamId.eq(stream_id))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;
    let mut resources = trace_resource::Entity::find()
        .filter(trace_resource::Column::StreamId.eq(stream_id))
        .filter(trace_resource::Column::CheckpointId.eq(checkpoint.id.clone()))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    resources.sort_by_key(|resource| resource.ordinal);
    let code_link = trace_code_link::Entity::find()
        .filter(trace_code_link::Column::StreamId.eq(stream_id))
        .filter(trace_code_link::Column::CheckpointId.eq(checkpoint.id.clone()))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .and_then(|link| link.code_oid);
    Ok(CheckpointSummary {
        checkpoint_id: checkpoint.id,
        checkpoint_key: checkpoint.checkpoint_key,
        session_id: session.id,
        original_tree: checkpoint.original_tree,
        resource_count: resources.len() as u64,
        byte_start: resources.first().map(|resource| resource.byte_start),
        byte_end: resources.last().map(|resource| resource.byte_end),
        code_link,
        completeness: crate::api_model::traces::CaptureCompleteness::from_validated_checkpoint(
            true, true, false, false, false,
        ),
    })
}

/// The transcript text of one checkpoint resource.
pub async fn read_session_checkpoint_transcript(
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
    session_id: &str,
    checkpoint_id: &str,
    request: &crate::api_model::traces::TranscriptRequest,
    may_read: bool,
) -> Result<crate::api_model::traces::TranscriptPage, SessionReadError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder};

    use crate::{
        api_model::traces::{TranscriptPage, transcript_cursor},
        callisto::{
            trace_checkpoint, trace_fragment, trace_fragment::membership, trace_resource,
            trace_session,
        },
    };
    if !may_read {
        return Err(SessionReadError::UnknownScope);
    }
    let session = trace_session::Entity::find()
        .filter(trace_session::Column::Id.eq(session_id))
        .filter(trace_session::Column::StreamId.eq(stream_id))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;
    let checkpoint = trace_checkpoint::Entity::find_by_id(checkpoint_id.to_owned())
        .filter(trace_checkpoint::Column::StreamId.eq(stream_id))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;

    let mut memberships = membership::Entity::find()
        .filter(membership::Column::StreamId.eq(stream_id))
        .filter(membership::Column::CheckpointId.eq(checkpoint.id.clone()))
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    memberships.sort_by_key(|row| row.resource_id.clone());
    let Some(first) = memberships.first().cloned() else {
        return Err(SessionReadError::UnknownScope);
    };
    let resources = trace_resource::Entity::find()
        .filter(trace_resource::Column::StreamId.eq(stream_id))
        .filter(trace_resource::Column::CheckpointId.eq(checkpoint.id.clone()))
        .order_by_asc(trace_resource::Column::Ordinal)
        .all(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?;
    let resource = resources
        .into_iter()
        .find(|row| row.id == first.resource_id)
        .ok_or(SessionReadError::UnknownScope)?;

    let fragment = trace_fragment::Entity::find_by_id(first.fragment_id.clone())
        .filter(trace_fragment::Column::StreamId.eq(stream_id))
        .one(db)
        .await
        .map_err(|err| SessionReadError::Database(crate::common::errors::MegaError::from(err)))?
        .ok_or(SessionReadError::UnknownScope)?;

    let body = fragment.body;
    let bytes = body.as_bytes();
    let start = usize::try_from(request.byte_offset)
        .unwrap_or(bytes.len())
        .min(bytes.len());
    let budget = usize::try_from(request.max_bytes).unwrap_or(0);
    let mut end = start.saturating_add(budget).min(bytes.len());
    while end > start && !body.is_char_boundary(end) {
        end -= 1;
    }
    let text = body.get(start..end).unwrap_or_default().to_owned();
    let truncated = end < bytes.len();
    Ok(TranscriptPage {
        schema_version: crate::api_model::traces::STREAM_DIRECTORY_SCHEMA_VERSION,
        checkpoint_id: checkpoint.id,
        resource_id: resource.id,
        content_digest: fragment.content_digest,
        byte_start: resource.byte_start,
        byte_end: resource.byte_end,
        text,
        truncated,
        next_cursor: if truncated {
            Some(transcript_cursor(
                stream_id,
                &session.id,
                checkpoint_id,
                u64::try_from(end).unwrap_or(0),
            ))
        } else {
            None
        },
    })
}

/// Streams of one active target. `may_read` is the traces Read decision for that target.
pub async fn list_target_streams(
    db: &sea_orm::DatabaseConnection,
    target_id: &str,
    request: &crate::api_model::traces::StreamDirectoryRequest,
    may_read: bool,
) -> Result<crate::api_model::traces::StreamDirectory, StreamDirectoryError> {
    target_streams(db, target_id, request, may_read, false).await
}

async fn target_streams(
    db: &impl sea_orm::ConnectionTrait,
    target_id: &str,
    request: &crate::api_model::traces::StreamDirectoryRequest,
    may_read: bool,
    snapshot: bool,
) -> Result<crate::api_model::traces::StreamDirectory, StreamDirectoryError> {
    use sea_orm::{ColumnTrait, EntityTrait, QueryFilter, QueryOrder, QuerySelect};

    use crate::{
        api_model::traces::{
            STREAM_DIRECTORY_SCHEMA_VERSION, StreamDirectory, StreamDirectoryItem,
        },
        callisto::{trace_ref_update, trace_stream, trace_target},
        config::TracesProtocolLimits,
    };
    if !may_read {
        return Err(StreamDirectoryError::UnknownScope);
    }
    if request.limit == 0 || request.limit > TracesProtocolLimits::METADATA_LIMIT_MAX {
        return Err(StreamDirectoryError::InvalidParameter);
    }
    let target = trace_target::Entity::find_by_id(target_id.to_owned())
        .one(db)
        .await
        .map_err(|err| {
            StreamDirectoryError::Database(crate::common::errors::MegaError::from(err))
        })?;
    if target.as_ref().is_none_or(|row| !row.active) {
        return Err(StreamDirectoryError::UnknownScope);
    }
    let mut query =
        trace_stream::Entity::find().filter(trace_stream::Column::TargetId.eq(target_id));
    if let Some(source) = &request.source {
        query = query.filter(trace_stream::Column::SourceRepoId.eq(source));
    }
    if let Some(owner) = &request.owner {
        query = query.filter(trace_stream::Column::PrincipalId.eq(owner));
    }
    if let Some(epoch) = &request.epoch {
        query = query.filter(trace_stream::Column::EpochId.eq(epoch));
    }
    if let Some(after) = &request.after_id {
        query = query.filter(trace_stream::Column::Id.gt(after));
    }
    let mut rows = query
        .order_by_asc(trace_stream::Column::Id)
        .limit(request.limit.saturating_add(1))
        .all(db)
        .await
        .map_err(|err| {
            StreamDirectoryError::Database(crate::common::errors::MegaError::from(err))
        })?;
    let next_cursor = if rows.len() > usize::try_from(request.limit).unwrap_or(usize::MAX) {
        rows.pop();
        rows.last().map(|row| {
            crate::api_model::traces::stream_directory_cursor(target_id, request, &row.id)
        })
    } else {
        None
    };
    let ids: Vec<String> = rows.iter().map(|row| row.id.clone()).collect();
    let mut heads = std::collections::HashMap::<String, String>::new();
    if snapshot && !ids.is_empty() {
        use sea_orm::{DbBackend, Statement};
        let statement = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT h.stream_id, u.new_tip FROM trace_snapshot_head h
             JOIN trace_ref_update u ON u.stream_id=h.stream_id AND u.ref_sequence=h.indexed_seq
             WHERE h.stream_id=ANY($1::text[])",
            [ids.clone().into()],
        );
        for row in db
            .query_all_raw(statement)
            .await
            .map_err(|e| StreamDirectoryError::Database(e.into()))?
        {
            heads.insert(
                row.try_get("", "stream_id")
                    .map_err(|e| StreamDirectoryError::Database(e.into()))?,
                row.try_get("", "new_tip")
                    .map_err(|e| StreamDirectoryError::Database(e.into()))?,
            );
        }
    }
    let updates = if snapshot || ids.is_empty() {
        Vec::new()
    } else {
        trace_ref_update::Entity::find()
            .filter(trace_ref_update::Column::StreamId.is_in(ids))
            .order_by_asc(trace_ref_update::Column::RefSequence)
            .all(db)
            .await
            .map_err(|err| {
                StreamDirectoryError::Database(crate::common::errors::MegaError::from(err))
            })?
    };
    let items = rows
        .into_iter()
        .map(|row| {
            let mut mine: Vec<_> = updates
                .iter()
                .filter(|update| update.stream_id == row.id)
                .cloned()
                .collect();
            mine.sort_by_key(|update| update.ref_sequence);
            let indexed = if snapshot {
                heads.remove(&row.id)
            } else {
                contiguous_indexed_tip(&mine)
            };
            let status = stream_status(row.tip_oid.as_deref(), indexed.as_deref());
            StreamDirectoryItem {
                stream_id: row.id,
                target_id: row.target_id,
                owner: row.principal_id,
                source: row.source_repo_id,
                epoch: row.epoch_id,
                hash_kind: row.hash_kind,
                accepted_tip: row.tip_oid,
                indexed_tip: indexed,
                status: status.to_owned(),
            }
        })
        .collect();
    Ok(StreamDirectory {
        schema_version: STREAM_DIRECTORY_SCHEMA_VERSION,
        items,
        next_cursor,
    })
}

/// The v2 directory reads one committed generation per request. The cursor
/// carries the original sequence, never the current tip of a later page.
pub mod snapshot {
    use chrono::{DateTime, Utc};
    use sea_orm::{
        ConnectionTrait, DatabaseConnection, DatabaseTransaction, DbBackend, DbErr,
        FromQueryResult, IsolationLevel, Statement, TransactionTrait,
    };

    use super::SessionReadError as Error;
    use crate::{
        api_model::traces::{
            CaptureCompleteness, CaptureQueryFilter, CheckpointPage, CheckpointQuery,
            CheckpointSummary, STREAM_DIRECTORY_SCHEMA_VERSION, SessionDetail, SessionPage,
            SessionQuery, SessionSummary, admit_snapshot_checkpoint_query,
            admit_snapshot_session_query,
        },
        ceres::traces::cursor::{QuerySnapshot, SnapshotBinding, decode_cursor, encode_cursor},
        common::errors::TracesError,
    };

    pub async fn list_target_streams(
        db: &sea_orm::DatabaseConnection,
        target_id: &str,
        request: &crate::api_model::traces::StreamDirectoryRequest,
        may_read: bool,
    ) -> Result<crate::api_model::traces::StreamDirectory, super::StreamDirectoryError> {
        use super::StreamDirectoryError;
        // The accepted tip and the projection head must come from the same
        // snapshot even when a push finishes between the two queries.
        if !may_read {
            return Err(StreamDirectoryError::UnknownScope);
        }
        let database = |e: DbErr| StreamDirectoryError::Database(e.into());
        let tx = db
            .begin_with_config(Some(IsolationLevel::RepeatableRead), None)
            .await
            .map_err(database)?;
        let directory = super::target_streams(&tx, target_id, request, may_read, true).await?;
        tx.commit().await.map_err(database)?;
        Ok(directory)
    }

    impl From<DbErr> for Error {
        fn from(value: DbErr) -> Self {
            let error = value.into();
            if crate::jupiter::storage::trace_search_storage::is_timeout_error(&error) {
                TracesError::QueryTimeout.into()
            } else {
                Self::Database(error)
            }
        }
    }
    impl From<TracesError> for Error {
        fn from(value: TracesError) -> Self {
            Self::Database(value.into())
        }
    }

    async fn begin(db: &DatabaseConnection, may_read: bool) -> Result<DatabaseTransaction, Error> {
        if !may_read {
            return Err(Error::UnknownScope);
        }
        let tx = db
            .begin_with_config(Some(IsolationLevel::RepeatableRead), None)
            .await?;
        tx.execute_unprepared("SET LOCAL statement_timeout = '2s'")
            .await?;
        Ok(tx)
    }

    pub async fn ready_head(db: &impl ConnectionTrait, stream: &str) -> Result<(i64, i64), Error> {
        let head = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT h.generation, h.indexed_seq, s.tip_oid, u.new_tip
             FROM trace_stream s LEFT JOIN trace_snapshot_head h ON h.stream_id=s.id
             LEFT JOIN trace_ref_update u ON u.stream_id=h.stream_id AND u.ref_sequence=h.indexed_seq
             WHERE s.id=$1",
            [stream.into()],
        );
        let row = db.query_one_raw(head).await?.ok_or(Error::UnknownScope)?;
        let tip: Option<String> = row.try_get("", "tip_oid")?;
        let indexed: Option<String> = row.try_get("", "new_tip")?;
        let generation: Option<i64> = row.try_get("", "generation")?;
        if tip != indexed || (generation.is_none() && tip.is_some()) {
            return Err(TracesError::IndexPending.into());
        }
        Ok((
            generation.unwrap_or_default(),
            row.try_get::<Option<i64>>("", "indexed_seq")?
                .unwrap_or_default(),
        ))
    }

    /// A canonical id takes priority over aliases. Old directory ids and keys
    /// named individual checkpoints, and must identify a single current owner.
    pub async fn resolve_session(
        db: &impl ConnectionTrait,
        stream: &str,
        path: &str,
    ) -> Result<String, Error> {
        // Canonical ids are the hot path for each transcript page. Hit the
        // membership index directly, without scanning all legacy keys.
        let canonical = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT 1 FROM trace_snapshot_head h JOIN trace_snapshot s USING(stream_id,generation)
             WHERE s.stream_id=$1 AND s.session_id=$2 AND s.first_seq<=h.indexed_seq LIMIT 1",
            [stream.into(), path.into()],
        );
        if db.query_one_raw(canonical).await?.is_some() {
            return Ok(path.to_owned());
        }
        // The old writer only created a resource for supported captures.
        // Recreate its exact key so a legal key starting with "unsupported:"
        // cannot also match a different, supported checkpoint.
        let aliases = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT DISTINCT s.session_id FROM trace_snapshot_head h
             JOIN trace_snapshot s USING(stream_id,generation)
             JOIN trace_snapshot_session a USING(stream_id,session_id)
             JOIN trace_checkpoint c ON c.stream_id=s.stream_id AND c.id=s.checkpoint_id
             LEFT JOIN trace_session l ON l.stream_id=s.stream_id AND l.session_key=
                 CASE WHEN s.resource_id IS NULL THEN 'unsupported:'||c.checkpoint_key
                      ELSE c.checkpoint_key END
             WHERE s.stream_id=$1 AND s.first_seq<=h.indexed_seq
               AND (a.session_key='libra:'||$2 OR (a.session_key LIKE 'fallback:%' AND a.session_key=$2)
                    OR l.id=$2 OR l.session_key=$2)
             LIMIT 2",
            [stream.into(), path.into()],
        );
        let ids = db
            .query_all_raw(aliases)
            .await?
            .into_iter()
            .map(|r| r.try_get::<String>("", "session_id"))
            .collect::<Result<Vec<_>, _>>()?;
        match ids.as_slice() {
            [id] => Ok(id.clone()),
            _ => Err(Error::UnknownScope),
        }
    }

    struct Page {
        generation: i64,
        seq: i64,
        binding: SnapshotBinding,
        after: Option<(String, String)>,
    }

    impl Page {
        fn pin(
            (generation, seq): (i64, i64),
            filters: serde_json::Value,
            cursor: Option<&str>,
        ) -> Result<Self, TracesError> {
            let binding = SnapshotBinding {
                scope: "snapshot-directory-v2".into(),
                filters: filters.to_string(),
                index_version: generation as u64,
            };
            let Some(cursor) = cursor else {
                return Ok(Self {
                    generation,
                    seq,
                    binding,
                    after: None,
                });
            };
            let decoded = decode_cursor(cursor, &binding)?;
            let w = decoded.snapshot.indexed_seq;
            if w == 0 || w > seq as u64 || decoded.snapshot.accepted_seq != w {
                return Err(TracesError::InvalidCursor);
            }
            let after: (String, String) = serde_json::from_slice(
                &hex::decode(decoded.after_key).map_err(|_| TracesError::InvalidCursor)?,
            )
            .map_err(|_| TracesError::InvalidCursor)?;
            if after.0.is_empty()
                || after.1.is_empty()
                || after.0.contains('\0')
                || after.1.contains('\0')
            {
                return Err(TracesError::InvalidCursor);
            }
            Ok(Self {
                generation,
                seq: w as i64,
                binding,
                after: Some(after),
            })
        }
        fn cursor(&self, key: &str, id: &str) -> String {
            encode_cursor(
                &self.binding,
                &QuerySnapshot::new(self.seq as u64, self.seq as u64, self.generation as u64),
                &hex::encode(serde_json::json!([key, id]).to_string()),
            )
        }
    }

    fn completeness(status: String, redacted: bool, partial: bool) -> CaptureCompleteness {
        let status = if status == "complete" && partial {
            "partial".to_owned()
        } else {
            status
        };
        CaptureCompleteness {
            complete: status == "complete",
            redacted,
            missing_raw: status == "missing_raw",
            status,
        }
    }

    #[derive(FromQueryResult)]
    struct SessionRow {
        session_id: String,
        session_key: String,
        total: i64,
        capture_time: Option<i64>,
        code_oid: Option<String>,
        new_tip: String,
        status: String,
        capture_partial: bool,
        redacted: bool,
    }

    async fn sessions(
        db: &impl ConnectionTrait,
        stream: &str,
        query: SessionQuery,
        id: Option<String>,
    ) -> Result<(SessionPage, Option<CaptureCompleteness>), Error> {
        let req = admit_snapshot_session_query(query)?;
        let filter =
            CaptureQueryFilter::new(None, None, req.since.as_deref(), req.until.as_deref())
                .map_err(|_| Error::InvalidParameter)?;
        let page = Page::pin(
            ready_head(db, stream).await?,
            serde_json::json!([
                "sessions",
                stream,
                req.agent,
                req.session,
                req.code_commit,
                req.since,
                req.until
            ]),
            req.cursor.as_deref(),
        )?;
        // Capture timestamps are integral Unix seconds. Ceil both bounds to
        // preserve [since, until) for fractional and pre-epoch timestamps.
        let ceil =
            |time: DateTime<Utc>| time.timestamp() + i64::from(time.timestamp_subsec_nanos() != 0);
        let (key, after_id) = page.after.clone().unzip();
        let statement = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "WITH visible AS (
               SELECT s.*, c.checkpoint_key, regexp_replace(a.session_key,'^libra:', '') COLLATE \"C\" AS session_key
               FROM trace_snapshot s JOIN trace_snapshot_session a USING(stream_id,session_id)
               JOIN trace_checkpoint c ON c.stream_id=s.stream_id AND c.id=s.checkpoint_id
               WHERE s.stream_id=$1 AND generation=$2 AND first_seq<=$3
                 AND ($4::text IS NULL OR s.session_id=$4)
             ), ranked AS (
               SELECT *, count(*) OVER w AS total,
                  bool_or(($5::text IS NULL OR agent_kind=$5)
                     AND ($6::text IS NULL OR code_oid=lower($6))
                     AND ($7::bigint IS NULL OR capture_time>=$7)
                     AND ($8::bigint IS NULL OR capture_time<$8)) OVER w AS matched,
                  row_number() OVER (w ORDER BY capture_time DESC NULLS LAST,checkpoint_key COLLATE \"C\" DESC) AS rank
               FROM visible WHERE ($9::text IS NULL OR session_key=$9)
                 AND ($10::text IS NULL OR (session_key,session_id)>($10,$11))
               WINDOW w AS (PARTITION BY session_id)
             )
             SELECT r.*,u.new_tip FROM ranked r JOIN trace_ref_update u ON u.stream_id=r.stream_id AND u.ref_sequence=$3
             WHERE rank=1 AND matched ORDER BY session_key,session_id LIMIT $12",
            [stream.into(),page.generation.into(),page.seq.into(),id.into(),req.agent.into(),req.code_commit.into(),filter.window.since.map(ceil).into(),filter.window.until.map(ceil).into(),req.session.into(),key.into(),after_id.into(),((req.limit+1) as i64).into()],
        );
        let rows = SessionRow::find_by_statement(statement).all(db).await?;
        let mut items = Vec::new();
        let mut latest = None;
        for row in rows {
            // A legacy checkpoint may have a verified body but no trustworthy
            // session key. Preserve the body status at checkpoint scope.
            let status = if row.session_key.starts_with("fallback:") && row.status == "complete" {
                "incomplete_session".to_owned()
            } else {
                row.status
            };
            latest = Some(completeness(status, row.redacted, row.capture_partial));
            items.push(SessionSummary {
                session_id: row.session_id,
                session_key: row.session_key,
                checkpoint_count: row.total as u64,
                capture_time: row
                    .capture_time
                    .and_then(|t| DateTime::from_timestamp(t, 0))
                    .map(|t| t.to_rfc3339()),
                accepted_watermark: Some(row.new_tip.clone()),
                indexed_watermark: Some(row.new_tip),
                code_link: row.code_oid,
            });
        }
        let next_cursor = if items.len() > req.limit as usize {
            items.pop();
            items
                .last()
                .map(|r| page.cursor(&r.session_key, &r.session_id))
        } else {
            None
        };
        Ok((
            SessionPage {
                schema_version: STREAM_DIRECTORY_SCHEMA_VERSION,
                items,
                next_cursor,
            },
            latest,
        ))
    }

    pub async fn list_stream_sessions(
        db: &DatabaseConnection,
        stream: &str,
        query: &SessionQuery,
        may_read: bool,
    ) -> Result<SessionPage, Error> {
        let tx = begin(db, may_read).await?;
        let (page, _) = sessions(&tx, stream, query.clone(), None).await?;
        tx.commit().await?;
        Ok(page)
    }

    pub async fn read_stream_session(
        db: &DatabaseConnection,
        stream: &str,
        path: &str,
        may_read: bool,
    ) -> Result<SessionDetail, Error> {
        let tx = begin(db, may_read).await?;
        ready_head(&tx, stream).await?;
        let id = resolve_session(&tx, stream, path).await?;
        let query = SessionQuery {
            agent: None,
            session: None,
            code_commit: None,
            since: None,
            until: None,
            limit: Some(1),
            cursor: None,
        };
        let (mut page, state) = sessions(&tx, stream, query, Some(id)).await?;
        tx.commit().await?;
        let r = page.items.pop().ok_or(Error::UnknownScope)?;
        Ok(SessionDetail {
            session_id: r.session_id,
            session_key: r.session_key,
            checkpoint_count: r.checkpoint_count,
            capture_time: r.capture_time,
            accepted_watermark: r.accepted_watermark,
            indexed_watermark: r.indexed_watermark,
            code_link: r.code_link,
            completeness: state.ok_or(Error::UnknownScope)?,
        })
    }

    #[derive(FromQueryResult)]
    struct CheckpointRow {
        checkpoint_id: String,
        checkpoint_key: String,
        original_tree: String,
        session_id: String,
        byte_len: Option<i64>,
        code_oid: Option<String>,
        status: String,
        capture_partial: bool,
        redacted: bool,
        has_resource: bool,
    }

    async fn checkpoints(
        db: &DatabaseConnection,
        stream: &str,
        path: &str,
        query: CheckpointQuery,
        id: Option<&str>,
        may_read: bool,
    ) -> Result<CheckpointPage, Error> {
        let tx = begin(db, may_read).await?;
        let req = admit_snapshot_checkpoint_query(query)?;
        let head = ready_head(&tx, stream).await?;
        let page = Page::pin(
            head,
            serde_json::json!(["checkpoints", stream, path]),
            req.cursor.as_deref(),
        )?;
        let session = resolve_session(&tx, stream, path).await?;
        let (key, after_id) = page.after.clone().unzip();
        let statement = Statement::from_sql_and_values(
            DbBackend::Postgres,
            "SELECT s.*,c.checkpoint_key,c.original_tree,s.resource_id IS NOT NULL AS has_resource
             FROM trace_snapshot s JOIN trace_checkpoint c ON c.stream_id=s.stream_id AND c.id=s.checkpoint_id
             WHERE s.stream_id=$1 AND generation=$2 AND first_seq<=$3 AND s.session_id=$4
                AND ($5::text IS NULL OR s.checkpoint_id=$5)
                AND ($6::text IS NULL OR (c.checkpoint_key COLLATE \"C\",s.checkpoint_id)>($6,$7))
             ORDER BY c.checkpoint_key COLLATE \"C\",s.checkpoint_id LIMIT $8",
            [stream.into(),page.generation.into(),page.seq.into(),session.into(),id.into(),key.into(),after_id.into(),((req.limit+1) as i64).into()],
        );
        let rows = CheckpointRow::find_by_statement(statement).all(&tx).await?;
        tx.commit().await?;
        let mut items = Vec::new();
        for row in rows {
            let end = row.byte_len.filter(|_| row.status == "complete");
            items.push(CheckpointSummary {
                checkpoint_id: row.checkpoint_id,
                checkpoint_key: row.checkpoint_key,
                session_id: row.session_id,
                original_tree: row.original_tree,
                resource_count: u64::from(row.has_resource),
                byte_start: end.map(|_| 0),
                byte_end: end,
                code_link: row.code_oid,
                completeness: completeness(row.status, row.redacted, row.capture_partial),
            });
        }
        let next_cursor = if items.len() > req.limit as usize {
            items.pop();
            items
                .last()
                .map(|r| page.cursor(&r.checkpoint_key, &r.checkpoint_id))
        } else {
            None
        };
        Ok(CheckpointPage {
            schema_version: STREAM_DIRECTORY_SCHEMA_VERSION,
            items,
            next_cursor,
        })
    }

    pub async fn list_session_checkpoints(
        db: &DatabaseConnection,
        stream: &str,
        session: &str,
        query: &CheckpointQuery,
        may_read: bool,
    ) -> Result<CheckpointPage, Error> {
        checkpoints(db, stream, session, query.clone(), None, may_read).await
    }

    pub async fn read_session_checkpoint(
        db: &DatabaseConnection,
        stream: &str,
        session: &str,
        id: &str,
        may_read: bool,
    ) -> Result<CheckpointSummary, Error> {
        checkpoints(
            db,
            stream,
            session,
            CheckpointQuery {
                limit: Some(1),
                cursor: None,
            },
            Some(id),
            may_read,
        )
        .await?
        .items
        .pop()
        .ok_or(Error::UnknownScope)
    }
}

#[cfg(test)]
mod tests {
    use chrono::TimeZone;

    use super::*;

    fn capture(
        session: &str,
        checkpoint: &str,
        agent: &str,
        seconds: i64,
        code: &str,
    ) -> ProjectedCapture {
        ProjectedCapture {
            session_key: session.to_owned(),
            checkpoint_id: checkpoint.to_owned(),
            agent_kind: agent.to_owned(),
            created_at: Utc.timestamp_opt(seconds, 0).unwrap(),
            code_commit: Some(code.to_owned()),
        }
    }

    fn make_filter(
        agent: Option<&str>,
        code: Option<&str>,
        since: Option<&str>,
        until: Option<&str>,
    ) -> CaptureQueryFilter {
        CaptureQueryFilter::new(
            agent.map(str::to_owned),
            code.map(str::to_owned),
            since,
            until,
        )
        .unwrap()
    }

    #[test]
    fn capture_query_filters_match_agent_code_and_half_open_interval() {
        let rows = [
            capture("s1", "c1", "claude_code", 100, &"a".repeat(40)),
            capture("s1", "c2", "other", 200, &"b".repeat(40)),
            capture("s2", "c3", "claude_code", 300, &"b".repeat(40)),
        ];
        let filter = make_filter(Some("claude_code"), Some(&"b".repeat(40)), None, None);
        assert!(capture_matches(&rows[2], &filter));
        assert!(!capture_matches(&rows[0], &filter));
        assert!(!capture_matches(&rows[1], &filter));

        let window = make_filter(
            Some("claude_code"),
            None,
            Some("1970-01-01T00:01:40Z"),
            Some("1970-01-01T00:06:40Z"),
        );
        assert!(capture_matches(&rows[2], &window));
        assert!(!capture_matches(&rows[1], &window));
        let until_only = make_filter(
            Some("claude_code"),
            None,
            None,
            Some("1970-01-01T00:05:00Z"),
        );
        assert!(!capture_matches(&rows[2], &until_only));
    }

    #[test]
    fn capture_query_filters_include_session_by_any_checkpoint_and_sort_by_max_time() {
        let rows = [
            capture("older", "o1", "claude_code", 100, &"a".repeat(40)),
            capture("newer", "n1", "claude_code", 300, &"a".repeat(40)),
            capture("older", "o2", "claude_code", 200, &"a".repeat(40)),
            capture("excluded", "x1", "other", 50, &"a".repeat(40)),
        ];
        let sessions = project_sessions(&rows, &make_filter(Some("claude_code"), None, None, None));
        assert_eq!(sessions.len(), 2);
        assert_eq!(sessions[0].session_key, "newer");
        assert_eq!(sessions[1].session_key, "older");
        assert_eq!(sessions[1].capture_time, Utc.timestamp_opt(200, 0).unwrap());
        assert!(
            !sessions
                .iter()
                .any(|session| session.session_key == "excluded")
        );

        let filtered = project_sessions(&rows, &make_filter(Some("claude_code"), None, None, None));
        assert_eq!(filtered[1].checkpoints.len(), 2);
    }

    #[tokio::test]
    async fn target_resolve_reads_the_active_row_and_does_not_insert() {
        use sea_orm::EntityTrait;
        let temp_dir = tempfile::TempDir::new().unwrap();
        let db = crate::jupiter::tests::test_db_connection(temp_dir.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/app",
            None,
        )
        .await
        .unwrap();
        let before = crate::callisto::trace_target::Entity::find()
            .all(&db)
            .await
            .unwrap();
        let found = super::resolve_registered_target(&db, "/project/app", true)
            .await
            .unwrap();
        assert_eq!(found.target_id, before[0].id);
        assert_eq!(found.project_path, "/project/app");
        assert!(
            super::resolve_registered_target(&db, "/missing", true)
                .await
                .is_err()
        );
        assert!(
            super::resolve_registered_target(&db, "/project/app", false)
                .await
                .is_err()
        );
        let after = crate::callisto::trace_target::Entity::find()
            .all(&db)
            .await
            .unwrap();
        assert_eq!(after.len(), before.len());
        assert_eq!(after[0].id, before[0].id);
    }

    #[test]
    fn capabilities_readiness_never_advertises_unserved_search() {
        use crate::jupiter::{
            service::trace_search_index_service::IndexState,
            storage::trace_search_index_storage::CatalogFailure,
        };
        let ready = super::read_capabilities("id", &IndexState::Ready, false);
        // The search route is mounted, so a ready index makes the search
        // surface ready and the bounded scan available.
        assert!(ready.search_ready);
        assert!(ready.bounded_scan_supported);
        assert!(!ready.cjk_index_supported);
        assert!(ready.search_unavailable_reason.is_none());
        let missing = super::read_capabilities(
            "id",
            &IndexState::Unavailable(CatalogFailure::Missing),
            false,
        );
        assert!(!missing.search_ready);
        assert!(!missing.bounded_scan_supported);
        assert!(!missing.cjk_index_supported);
        assert_eq!(
            missing.search_unavailable_reason.as_deref(),
            Some("index_missing")
        );
    }

    #[test]
    fn capabilities_report_the_measured_cjk_locale_capability() {
        use crate::jupiter::service::trace_search_index_service::IndexState;
        let ready = super::read_capabilities("id", &IndexState::Ready, true);
        assert!(ready.cjk_index_supported);
        // The CJK capability is reported next to the search readiness, and
        // it never turns the search surface on by itself.
        assert!(ready.search_ready);
        assert!(ready.bounded_scan_supported);
    }

    #[tokio::test]
    async fn snapshot_query_pins_the_watermarks_and_keeps_an_old_cursor_stable() {
        use chrono::Utc;
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        use crate::ceres::traces::cursor::{decode_cursor, encode_cursor};

        let temp_dir = tempfile::TempDir::new().unwrap();
        let db = crate::jupiter::tests::test_db_connection(temp_dir.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        let now = Utc::now().fixed_offset();
        let target = crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/app",
            None,
        )
        .await
        .unwrap();
        let target_id = target.id.clone();
        let owner = Uuid::new_v4().to_string();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(owner.clone()),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let stream_id = Uuid::new_v4().to_string();
        crate::callisto::trace_stream::ActiveModel {
            id: Set(stream_id.clone()),
            principal_id: Set(owner),
            target_id: Set(target_id),
            source_repo_id: Set("snapshot-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        async fn journal(
            db: &sea_orm::DatabaseConnection,
            stream_id: &str,
            sequence: i64,
            state: &str,
        ) {
            crate::callisto::trace_ref_update::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                stream_id: Set(stream_id.to_owned()),
                ref_sequence: Set(sequence),
                idempotency_key: Set(Uuid::new_v4().to_string()),
                old_tip: Set(None),
                new_tip: Set(format!("{sequence:040x}")),
                state: Set(state.to_owned()),
                claim_until: Set(None),
                attempt_count: Set(0),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .unwrap();
        }

        journal(&db, &stream_id, 1, "indexed").await;
        journal(&db, &stream_id, 2, "indexed").await;

        // The first request pins the watermarks it reads.
        let snapshot = super::pin_query_snapshot(&db, &stream_id)
            .await
            .expect("snapshot");
        assert_eq!(snapshot.accepted_seq, 2);
        assert_eq!(snapshot.indexed_seq, 2);
        assert_eq!(snapshot.index_version, super::INDEX_VERSION);

        let binding = super::snapshot_binding(&stream_id, "query=needle", super::INDEX_VERSION);
        let cursor = encode_cursor(&binding, &snapshot, "key-1");

        // A new push arrives after the snapshot was taken.
        journal(&db, &stream_id, 3, "indexed").await;
        // The background indexer catches up on the row that was pending.
        journal(&db, &stream_id, 4, "pending").await;

        // The old cursor still reads the pinned snapshot.
        let decoded = decode_cursor(&cursor, &binding).expect("cursor");
        assert_eq!(decoded.snapshot.accepted_seq, 2);
        assert_eq!(decoded.snapshot.indexed_seq, 2);
        assert_eq!(decoded.after_key, "key-1");

        // A fresh query sees the newer watermarks instead.
        let fresh = super::pin_query_snapshot(&db, &stream_id)
            .await
            .expect("snapshot");
        assert_eq!(fresh.accepted_seq, 4);
        assert_eq!(fresh.indexed_seq, 3);

        // A cursor issued for another scope or filter is rejected.
        let other_scope =
            super::snapshot_binding("other-stream", "query=needle", super::INDEX_VERSION);
        assert!(decode_cursor(&cursor, &other_scope).is_err());
        let other_filters =
            super::snapshot_binding(&stream_id, "query=other", super::INDEX_VERSION);
        assert!(decode_cursor(&cursor, &other_filters).is_err());
    }

    #[tokio::test]
    async fn query_coverage_is_taken_at_the_pinned_snapshot() {
        use chrono::Utc;
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        use crate::{api_model::traces::QueryCoverage, ceres::traces::cursor::QuerySnapshot};

        // The pinned snapshot is complete, so a complete scan is a complete
        // coverage.
        let snapshot = QuerySnapshot::new(4, 4, 1);
        let coverage = QueryCoverage::take(snapshot, true);
        assert!(coverage.coverage_complete);

        // A push and an index catch-up after the snapshot do not change it.
        let lagging = QuerySnapshot::new(4, 2, 1);
        let coverage = QueryCoverage::take(lagging, true);
        assert!(!coverage.coverage_complete);
        assert_eq!(
            coverage.incomplete_reason.as_deref(),
            Some(QueryCoverage::INDEX_INCOMPLETE)
        );

        // The snapshot the query pins comes from the journal, and it is the
        // one the coverage is judged against.
        let temp_dir = tempfile::TempDir::new().unwrap();
        let db = crate::jupiter::tests::test_db_connection(temp_dir.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        let now = Utc::now().fixed_offset();
        let target = crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/coverage",
            None,
        )
        .await
        .unwrap();
        let target_id = target.id.clone();
        let owner = Uuid::new_v4().to_string();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(owner.clone()),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let stream_id = Uuid::new_v4().to_string();
        crate::callisto::trace_stream::ActiveModel {
            id: Set(stream_id.clone()),
            principal_id: Set(owner),
            target_id: Set(target_id),
            source_repo_id: Set("coverage-source".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        for (sequence, state) in [(1_i64, "indexed"), (2, "indexed"), (3, "pending")] {
            crate::callisto::trace_ref_update::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                stream_id: Set(stream_id.clone()),
                ref_sequence: Set(sequence),
                idempotency_key: Set(Uuid::new_v4().to_string()),
                old_tip: Set(None),
                new_tip: Set(format!("{sequence:040x}")),
                state: Set(state.to_owned()),
                claim_until: Set(None),
                attempt_count: Set(0),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .unwrap();
        }

        // The pinned snapshot sees the pending row, so its index is behind.
        let pinned = super::pin_query_snapshot(&db, &stream_id)
            .await
            .expect("snapshot");
        assert_eq!(pinned.accepted_seq, 3);
        assert_eq!(pinned.indexed_seq, 2);
        let coverage = QueryCoverage::take(pinned, true);
        assert!(!coverage.index_complete);
        assert!(!coverage.coverage_complete);

        // After the indexer catches up, a fresh query is complete.
        use sea_orm::{ColumnTrait, EntityTrait, QueryFilter};
        crate::callisto::trace_ref_update::Entity::update_many()
            .col_expr(
                crate::callisto::trace_ref_update::Column::State,
                sea_orm::sea_query::Expr::value("indexed"),
            )
            .filter(crate::callisto::trace_ref_update::Column::StreamId.eq(stream_id.clone()))
            .filter(crate::callisto::trace_ref_update::Column::RefSequence.eq(3))
            .exec(&db)
            .await
            .unwrap();
        let fresh = super::pin_query_snapshot(&db, &stream_id)
            .await
            .expect("snapshot");
        assert_eq!(fresh.accepted_seq, 3);
        assert_eq!(fresh.indexed_seq, 3);
        let coverage = QueryCoverage::take(fresh, true);
        assert!(coverage.index_complete);
        assert!(coverage.coverage_complete);
    }

    #[tokio::test]
    async fn response_budget_reads_the_protocol_limits_for_every_surface() {
        use crate::{
            api_model::traces_budget::{
                ResponseBudget, admit_body_bytes, admit_search_limit, fit_body,
            },
            config::TracesProtocolLimits,
        };

        // Every surface reads the same protocol constants.
        let budget = ResponseBudget::from_protocol_limits();
        assert_eq!(budget.max_bytes, TracesProtocolLimits::RESPONSE_BYTES_MAX);
        assert_eq!(
            admit_search_limit(None).expect("search default"),
            TracesProtocolLimits::SEARCH_LIMIT_DEFAULT
        );
        assert_eq!(
            admit_body_bytes(None).expect("body default"),
            TracesProtocolLimits::TEXT_BYTES_DEFAULT
        );

        // A body that does not fit is cut on a character boundary and the
        // cursor continues from the byte the cut stopped at.
        // The body is five bytes: a three-byte character and two ASCII bytes.
        let cut = fit_body("雪ab", &ResponseBudget { max_bytes: 4 }).expect("body");
        assert!(!cut.is_whole());
        assert_eq!(cut.next_cursor(), Some(4));

        // A budget that holds exactly the character stops at its boundary.
        let cut = fit_body("雪ab", &ResponseBudget { max_bytes: 3 }).expect("body");
        assert!(!cut.is_whole());
        assert_eq!(cut.next_cursor(), Some(3));

        // A budget that cannot hold the character rejects it instead of
        // cutting it into invalid text.
        let narrow = ResponseBudget { max_bytes: 2 };
        let error = fit_body("雪ab", &narrow).expect_err("budget");
        assert_eq!(error.code(), "response_budget");

        // A body that fits is returned whole with no cursor.
        let whole = fit_body("abcd", &ResponseBudget { max_bytes: 4 }).expect("body");
        assert!(whole.is_whole());
        assert_eq!(whole.next_cursor(), None);
    }

    #[tokio::test]
    async fn stream_directory_pages_filters_and_index_status() {
        use chrono::Utc;
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        use crate::{api_model::traces::StreamDirectoryRequest, config::TracesProtocolLimits};

        let temp_dir = tempfile::TempDir::new().unwrap();
        let db = crate::jupiter::tests::test_db_connection(temp_dir.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        let now = Utc::now().fixed_offset();
        let target = crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/app",
            None,
        )
        .await
        .unwrap();
        let other = crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/other",
            None,
        )
        .await
        .unwrap();
        async fn principal(db: &sea_orm::DatabaseConnection) -> String {
            let id = Uuid::new_v4().to_string();
            crate::callisto::trace_principal::ActiveModel {
                id: Set(id.clone()),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .unwrap();
            id
        }
        let owner_a = principal(&db).await;
        let owner_b = principal(&db).await;
        async fn stream(
            db: &sea_orm::DatabaseConnection,
            target_id: &str,
            owner: &str,
            source: &str,
            epoch: &str,
            tip: Option<&str>,
        ) -> String {
            crate::callisto::trace_stream::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                principal_id: Set(owner.to_owned()),
                target_id: Set(target_id.to_owned()),
                source_repo_id: Set(source.to_owned()),
                epoch_id: Set(epoch.to_owned()),
                hash_kind: Set("sha1".to_owned()),
                tip_oid: Set(tip.map(str::to_owned)),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .unwrap()
            .id
        }
        async fn journal(
            db: &sea_orm::DatabaseConnection,
            stream_id: &str,
            sequence: i64,
            tip: &str,
            state: &str,
        ) {
            crate::callisto::trace_ref_update::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                stream_id: Set(stream_id.to_owned()),
                ref_sequence: Set(sequence),
                idempotency_key: Set(Uuid::new_v4().to_string()),
                old_tip: Set(None),
                new_tip: Set(tip.to_owned()),
                state: Set(state.to_owned()),
                claim_until: Set(None),
                attempt_count: Set(0),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .unwrap();
        }
        let epoch_a = Uuid::new_v4().to_string();
        let epoch_b = Uuid::new_v4().to_string();
        let epoch_c = Uuid::new_v4().to_string();
        let pending_tip = "b".repeat(40);
        let indexed_tip = "a".repeat(40);
        let pending = stream(
            &db,
            &target.id,
            &owner_a,
            "src-a",
            &epoch_a,
            Some(&pending_tip),
        )
        .await;
        journal(&db, &pending, 1, &indexed_tip, "indexed").await;
        journal(&db, &pending, 2, &pending_tip, "pending").await;
        let done_tip = "c".repeat(40);
        let done = stream(
            &db,
            &target.id,
            &owner_b,
            "src-b",
            &epoch_b,
            Some(&done_tip),
        )
        .await;
        journal(&db, &done, 1, &done_tip, "indexed").await;
        let empty = stream(&db, &target.id, &owner_a, "src-a", &epoch_c, None).await;
        let _foreign = stream(&db, &other.id, &owner_a, "src-a", &epoch_a, None).await;
        let _ = now;

        let all = super::list_target_streams(
            &db,
            &target.id,
            &StreamDirectoryRequest {
                source: None,
                owner: None,
                epoch: None,
                limit: 10,
                after_id: None,
            },
            true,
        )
        .await
        .unwrap();
        assert_eq!(all.items.len(), 3);
        assert!(all.items.iter().all(|item| item.target_id == target.id));
        let pending_item = all
            .items
            .iter()
            .find(|item| item.stream_id == pending)
            .unwrap();
        assert_eq!(
            pending_item.indexed_tip.as_deref(),
            Some(indexed_tip.as_str())
        );
        assert_eq!(pending_item.status, "index_pending");
        let done_item = all
            .items
            .iter()
            .find(|item| item.stream_id == done)
            .unwrap();
        assert_eq!(done_item.status, "indexed");
        assert_eq!(done_item.owner, owner_b);
        let empty_item = all
            .items
            .iter()
            .find(|item| item.stream_id == empty)
            .unwrap();
        assert_eq!(empty_item.status, "empty");
        assert!(empty_item.accepted_tip.is_none());

        let by_source = super::list_target_streams(
            &db,
            &target.id,
            &StreamDirectoryRequest {
                source: Some("src-b".to_owned()),
                owner: None,
                epoch: None,
                limit: 10,
                after_id: None,
            },
            true,
        )
        .await
        .unwrap();
        assert_eq!(by_source.items.len(), 1);
        assert_eq!(by_source.items[0].stream_id, done);
        let by_owner = super::list_target_streams(
            &db,
            &target.id,
            &StreamDirectoryRequest {
                source: None,
                owner: Some(owner_b.clone()),
                epoch: None,
                limit: 10,
                after_id: None,
            },
            true,
        )
        .await
        .unwrap();
        assert_eq!(by_owner.items[0].stream_id, done);
        let by_epoch = super::list_target_streams(
            &db,
            &target.id,
            &StreamDirectoryRequest {
                source: None,
                owner: None,
                epoch: Some(epoch_c.clone()),
                limit: 10,
                after_id: None,
            },
            true,
        )
        .await
        .unwrap();
        assert_eq!(by_epoch.items[0].stream_id, empty);

        for _index in 0..TracesProtocolLimits::METADATA_LIMIT_DEFAULT + 1 {
            stream(
                &db,
                &target.id,
                &owner_a,
                "page",
                &Uuid::new_v4().to_string(),
                None,
            )
            .await;
        }
        let page = super::list_target_streams(
            &db,
            &target.id,
            &StreamDirectoryRequest {
                source: Some("page".to_owned()),
                owner: None,
                epoch: None,
                limit: TracesProtocolLimits::METADATA_LIMIT_DEFAULT,
                after_id: None,
            },
            true,
        )
        .await
        .unwrap();
        assert_eq!(
            page.items.len() as u64,
            TracesProtocolLimits::METADATA_LIMIT_DEFAULT
        );
        let cursor = page.next_cursor.expect("next page");
        let admitted = crate::api_model::traces::admit_stream_directory_query(
            &target.id,
            crate::api_model::traces::StreamDirectoryQuery {
                source: Some("page".to_owned()),
                owner: None,
                epoch: None,
                limit: Some(TracesProtocolLimits::METADATA_LIMIT_DEFAULT),
                cursor: Some(cursor),
            },
        )
        .unwrap();
        let rest = super::list_target_streams(&db, &target.id, &admitted, true)
            .await
            .unwrap();
        assert_eq!(rest.items.len(), 1);
        assert!(rest.next_cursor.is_none());
        assert!(
            super::list_target_streams(
                &db,
                &target.id,
                &StreamDirectoryRequest {
                    source: None,
                    owner: None,
                    epoch: None,
                    limit: TracesProtocolLimits::METADATA_LIMIT_MAX + 1,
                    after_id: None,
                },
                true,
            )
            .await
            .is_err()
        );
        assert!(
            super::list_target_streams(
                &db,
                &target.id,
                &StreamDirectoryRequest {
                    source: None,
                    owner: None,
                    epoch: None,
                    limit: 10,
                    after_id: None,
                },
                false,
            )
            .await
            .is_err()
        );
        assert!(
            super::list_target_streams(
                &db,
                &Uuid::new_v4().to_string(),
                &StreamDirectoryRequest {
                    source: None,
                    owner: None,
                    epoch: None,
                    limit: 10,
                    after_id: None,
                },
                true,
            )
            .await
            .is_err()
        );
    }

    #[tokio::test]
    async fn read_projection_state_tracks_watermarks_counts_lagging_empty_and_redacted_only() {
        use chrono::Utc;
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        use crate::ceres::traces::parser::{
            CheckpointLocation, CheckpointParse, InvalidCheckpoint, classify_capture,
            parse_checkpoint,
        };

        let temp_dir = tempfile::TempDir::new().unwrap();
        let db = crate::jupiter::tests::test_db_connection(temp_dir.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        let now = Utc::now().fixed_offset();
        let owner = Uuid::new_v4().to_string();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(owner.clone()),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap();
        let target = crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/read-projection",
            None,
        )
        .await
        .unwrap();
        let tip_1 = "a".repeat(40);
        let tip_2 = "b".repeat(40);
        let stream_id = crate::callisto::trace_stream::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(owner),
            target_id: Set(target.id),
            source_repo_id: Set("source-projection".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_owned()),
            tip_oid: Set(Some(tip_2.clone())),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .unwrap()
        .id;
        for (seq, tip, state) in [
            (1_i64, tip_1.as_str(), "indexed"),
            (2_i64, tip_2.as_str(), "pending"),
        ] {
            crate::callisto::trace_ref_update::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                stream_id: Set(stream_id.clone()),
                ref_sequence: Set(seq),
                idempotency_key: Set(Uuid::new_v4().to_string()),
                old_tip: Set(None),
                new_tip: Set(tip.to_owned()),
                state: Set(state.to_owned()),
                claim_until: Set(None),
                attempt_count: Set(0),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .unwrap();
        }

        // AC-2, AC-3, AC-4, AC-7: lagging index with empty results is not complete.
        let lagging = super::read_stream_projection_state(&db, &stream_id, &[])
            .await
            .unwrap();
        assert_eq!(lagging.accepted_seq, 2);
        assert_eq!(lagging.accepted_watermark.as_deref(), Some(tip_2.as_str()));
        assert_eq!(lagging.indexed_seq, 1);
        assert_eq!(lagging.indexed_watermark.as_deref(), Some(tip_1.as_str()));
        assert_eq!(lagging.index_state, "index_pending");
        assert!(!lagging.coverage_complete);
        assert!(!lagging.completeness.complete);

        // Advance ref_sequence 2 to indexed and verify AC-1, AC-5, AC-6, AC-8.
        use sea_orm::{ColumnTrait, EntityTrait, QueryFilter};
        let pending_row = crate::callisto::trace_ref_update::Entity::find()
            .filter(crate::callisto::trace_ref_update::Column::StreamId.eq(&stream_id))
            .filter(crate::callisto::trace_ref_update::Column::RefSequence.eq(2_i64))
            .one(&db)
            .await
            .unwrap()
            .unwrap();
        let mut active: crate::callisto::trace_ref_update::ActiveModel = pending_row.into();
        active.state = Set("indexed".to_owned());
        active.update(&db).await.unwrap();

        let roles = crate::ceres::traces::parser::CheckpointRoles {
            metadata: Some("c".repeat(40)),
            manifest: Some("d".repeat(40)),
        };
        let redacted_meta = br#"{"schema_version":2,"checkpoint_id":"cp01","agent_kind":"claude_code","created_at":1700000000}"#;
        let redacted_manifest = br#"{"schema_version":1,"checkpoint_id":"cp01","entries":{"lifecycle_events":{"schema_version":2},"transcript":{"redaction":"redacted"}}}"#;
        let parsed_ok = parse_checkpoint(
            CheckpointLocation {
                checkpoint_id: "cp01".to_owned(),
                tree_oid: "e".repeat(40),
            },
            &roles,
            redacted_meta,
            redacted_manifest,
        );
        let schema_redacted = classify_capture(redacted_meta, redacted_manifest);
        let redacted_state = super::read_stream_projection_state(
            &db,
            &stream_id,
            &[(parsed_ok.clone(), schema_redacted.clone())],
        )
        .await
        .unwrap();
        assert_eq!(redacted_state.index_state, "indexed");
        assert!(redacted_state.coverage_complete);
        assert!(redacted_state.completeness.complete);
        assert!(redacted_state.completeness.redacted);
        assert!(!redacted_state.completeness.missing_raw);

        let unsupported_meta = br#"{"schema_version":99,"checkpoint_id":"cp01"}"#;
        let schema_unsupported = classify_capture(unsupported_meta, redacted_manifest);
        let invalid_meta = br#"{"schema_version":2,"checkpoint_id":"cp01","agent_kind":"claude_code","created_at":1700000000000}"#;
        let schema_invalid = classify_capture(invalid_meta, redacted_manifest);
        let layout_invalid = CheckpointParse::Invalid {
            key: "cp02".to_owned(),
            tree_oid: "f".repeat(40),
            reason: InvalidCheckpoint::MissingManifest,
        };
        let mixed = super::read_stream_projection_state(
            &db,
            &stream_id,
            &[
                (parsed_ok.clone(), schema_redacted.clone()),
                (parsed_ok.clone(), schema_unsupported),
                (parsed_ok, schema_invalid),
                (layout_invalid, schema_redacted),
            ],
        )
        .await
        .unwrap();
        assert_eq!(mixed.unsupported, 1);
        assert_eq!(mixed.invalid, 2);
        assert!(!mixed.coverage_complete);
        assert!(!mixed.completeness.complete);
        assert!(!mixed.completeness.missing_raw);
    }
    #[tokio::test]
    async fn traces_snapshot_sessions_checkpoints_generation_and_aliases() {
        use sea_orm::ConnectionTrait;

        use super::{SessionReadError as Error, snapshot::*};
        use crate::{
            api_model::traces::{CheckpointQuery, SessionQuery, StreamDirectoryRequest},
            common::errors::{MegaError, TracesError},
        };

        let tmp = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(tmp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        let s = uuid::Uuid::new_v4().to_string();
        let old = uuid::Uuid::new_v4().to_string();
        db.execute_unprepared(&format!("
        INSERT INTO trace_principal(id,created_at) VALUES ('{s}',now());
        INSERT INTO trace_target(id,target_kind,project_path,active,created_at) VALUES ('{s}','native','/app',true,now());
        INSERT INTO trace_stream(id,principal_id,target_id,source_repo_id,epoch_id,hash_kind,tip_oid)
            VALUES ('{s}','{s}','{s}','src','{s}','sha1','tip1');
        INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state)
            VALUES (gen_random_uuid()::text,'{s}',1,'one','tip1','indexed');
        INSERT INTO trace_session(id,stream_id,session_key) VALUES ('{old}','{s}','c1');
        INSERT INTO trace_snapshot_session VALUES ('{s}','libra:a','one'),('{s}','libra:b.b','two');
        ")).await.unwrap();
        let list: SessionQuery = serde_json::from_str(r#"{"limit":1}"#).unwrap();
        assert!(matches!(
            list_stream_sessions(&db, &s, &list, true).await,
            Err(Error::Database(MegaError::Traces(
                TracesError::IndexPending
            )))
        ));
        let directory = StreamDirectoryRequest {
            source: None,
            owner: None,
            epoch: None,
            limit: 50,
            after_id: None,
        };
        assert_eq!(
            list_target_streams(&db, &s, &directory, true)
                .await
                .unwrap()
                .items[0]
                .status,
            "index_pending"
        );
        let add = |key: &str, owner: &str, time: i64, code: &str, seq: i64| {
            let c = uuid::Uuid::new_v4();
            format!("
            INSERT INTO trace_checkpoint(id,stream_id,checkpoint_key,original_tree) VALUES ('{c}','{s}','{key}','tree');
            INSERT INTO trace_resource(id,stream_id,checkpoint_id,ordinal,byte_start,byte_end) VALUES ('{c}','{s}','{c}',0,0,11);
            INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,capture_time,code_oid,redacted,resource_id,content_digest,byte_len,status)
            VALUES ('{s}',1,'{c}',{seq},'{owner}','agent',{time},repeat('{code}',40),true,'{c}',repeat('a',64),11,'complete');")
        };
        db.execute_unprepared(&format!("INSERT INTO trace_snapshot_head(stream_id,generation,indexed_seq) VALUES ('{s}',1,1);{}{}{}",
            add("c1","two",1,"a",1),add("c2","two",2,"b",1),add("ca","one",3,"c",1))).await.unwrap();
        let indexed = list_target_streams(&db, &s, &directory, true)
            .await
            .unwrap();
        assert_eq!(indexed.items[0].status, "indexed");
        assert_eq!(indexed.items[0].accepted_tip.as_deref(), Some("tip1"));
        assert_eq!(indexed.items[0].indexed_tip.as_deref(), Some("tip1"));
        let detail = read_stream_session(&db, &s, &old, true).await.unwrap();
        assert_eq!(detail.session_id, "two");
        assert_eq!(
            detail,
            read_stream_session(&db, &s, "c1", true).await.unwrap()
        );
        // An unsupported checkpoint used a prefixed detail key as well as
        // an opaque directory UUID. A matching key in another stream must
        // not make that stream's UUID an alias here.
        let alias = uuid::Uuid::new_v4();
        let foreign = uuid::Uuid::new_v4();
        let other = uuid::Uuid::new_v4();
        db.execute_unprepared(&format!(
            "
            INSERT INTO trace_stream(id,principal_id,target_id,source_repo_id,epoch_id,hash_kind)
                VALUES ('{other}','{s}','{s}','other','{other}','sha1');
            INSERT INTO trace_session(id,stream_id,session_key) VALUES
                ('{alias}','{s}','unsupported:c2'),('{foreign}','{other}','unsupported:c2');
            UPDATE trace_snapshot SET status='unsupported',resource_id=NULL
                WHERE stream_id='{s}' AND capture_time=2;
        "
        ))
        .await
        .unwrap();
        for key in [alias.to_string(), "unsupported:c2".to_owned()] {
            assert_eq!(resolve_session(&db, &s, &key).await.unwrap(), "two");
        }
        assert!(matches!(
            resolve_session(&db, &s, &foreign.to_string()).await,
            Err(Error::UnknownScope)
        ));
        db.execute_unprepared(&format!(
            "
            UPDATE trace_snapshot_session SET session_key='libra:unsupported:c2'
                WHERE stream_id='{s}' AND session_id='one';
        "
        ))
        .await
        .unwrap();
        assert!(matches!(
            resolve_session(&db, &s, "unsupported:c2").await,
            Err(Error::UnknownScope)
        ));
        db.execute_unprepared(&format!(
            "
            UPDATE trace_snapshot_session SET session_key='libra:a'
                WHERE stream_id='{s}' AND session_id='one';
            UPDATE trace_snapshot SET status='complete',resource_id=checkpoint_id
                WHERE stream_id='{s}' AND capture_time=2;
        "
        ))
        .await
        .unwrap();
        assert!(matches!(
            resolve_session(&db, &s, "unsupported:c2").await,
            Err(Error::UnknownScope)
        ));
        let mut filtered = list.clone();
        filtered.agent = Some("agent".into());
        filtered.session = Some("b.b".into());
        filtered.code_commit = Some("a".repeat(40));
        filtered.since = Some("1970-01-01T00:00:01.001Z".into());
        assert!(
            list_stream_sessions(&db, &s, &filtered, true)
                .await
                .unwrap()
                .items
                .is_empty()
        );
        filtered.since = None;
        let result = list_stream_sessions(&db, &s, &filtered, true)
            .await
            .unwrap();
        assert_eq!(result.items[0].checkpoint_count, 2);
        assert_eq!(result.items[0].code_link, Some("b".repeat(40)));
        let first = list_stream_sessions(&db, &s, &list, true).await.unwrap();
        let mut next = list.clone();
        next.cursor = Some(first.next_cursor.unwrap());
        let mut cp = CheckpointQuery {
            limit: Some(1),
            cursor: None,
        };
        let page = list_session_checkpoints(&db, &s, "two", &cp, true)
            .await
            .unwrap();
        cp.cursor = Some(page.next_cursor.unwrap());
        let item = &page.items[0];
        assert_eq!(item.byte_end, Some(11));
        assert_eq!(
            item,
            &read_session_checkpoint(&db, &s, "two", &item.checkpoint_id, true)
                .await
                .unwrap()
        );
        assert!(matches!(
            read_session_checkpoint(&db, &s, "one", &item.checkpoint_id, true).await,
            Err(Error::UnknownScope)
        ));
        assert!(matches!(
            list_session_checkpoints(&db, &s, "one", &cp, true).await,
            Err(Error::Database(MegaError::Traces(
                TracesError::InvalidCursor
            )))
        ));
        db.execute_unprepared(&format!("
            INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state)
                VALUES (gen_random_uuid()::text,'{s}',2,'two','tip2','indexed');
            UPDATE trace_stream SET tip_oid='tip2' WHERE id='{s}';
            UPDATE trace_snapshot_head SET indexed_seq=2 WHERE stream_id='{s}';
            INSERT INTO trace_snapshot_session VALUES ('{s}','libra:0','before'),('{s}','libra:z','after');
            {}{}{}{}",add("c0","two",4,"a",2),add("c3","two",5,"b",2),add("cb","before",6,"a",2),add("cc","after",7,"b",2))).await.unwrap();
        let second = list_stream_sessions(&db, &s, &next, true).await.unwrap();
        assert!(second.next_cursor.is_none());
        assert_eq!(second.items[0].checkpoint_count, 2);
        assert_eq!(second.items[0].indexed_watermark.as_deref(), Some("tip1"));
        assert_eq!(
            read_stream_session(&db, &s, &second.items[0].session_id, true)
                .await
                .unwrap()
                .checkpoint_count,
            4
        );
        let second_cp = list_session_checkpoints(&db, &s, "two", &cp, true)
            .await
            .unwrap();
        assert_eq!(second_cp.items[0].checkpoint_key, "c2");
        assert!(second_cp.next_cursor.is_none());
        db.execute_unprepared(&format!(
            "INSERT INTO trace_snapshot_session VALUES ('{s}','fallback:legacy','isolated');{}",
            add("legacy", "isolated", 8, "b", 2)
        ))
        .await
        .unwrap();
        let legacy = read_stream_session(&db, &s, "fallback:legacy", true)
            .await
            .unwrap();
        assert_eq!(legacy.session_id, "isolated");
        assert_eq!(legacy.checkpoint_count, 1);
        assert!(!legacy.completeness.complete);
        assert_eq!(legacy.completeness.status, "incomplete_session");
        let legacy_checkpoints = list_session_checkpoints(
            &db,
            &s,
            &legacy.session_id,
            &CheckpointQuery {
                limit: None,
                cursor: None,
            },
            true,
        )
        .await
        .unwrap();
        assert_eq!(legacy_checkpoints.items.len(), 1);
        assert!(legacy_checkpoints.items[0].completeness.complete);
        db.execute_unprepared(&format!("UPDATE trace_snapshot SET capture_partial=true WHERE stream_id='{s}' AND session_id='one'")).await.unwrap();
        let partial = read_stream_session(&db, &s, "one", true).await.unwrap();
        assert_eq!(partial.completeness.status, "partial");
        assert!(!partial.completeness.complete);
        let checkpoints = list_session_checkpoints(
            &db,
            &s,
            "one",
            &CheckpointQuery {
                limit: None,
                cursor: None,
            },
            true,
        )
        .await
        .unwrap();
        assert_eq!(checkpoints.items[0].completeness, partial.completeness);
        assert_eq!(checkpoints.items[0].byte_end, Some(11));
        db.execute_unprepared(&format!("UPDATE trace_snapshot_head SET generation=2 WHERE stream_id='{s}'; INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,capture_time,code_oid,redacted,resource_id,content_digest,byte_len,status,capture_partial) SELECT stream_id,2,checkpoint_id,first_seq,session_id,agent_kind,capture_time,code_oid,redacted,resource_id,content_digest,byte_len,status,capture_partial FROM trace_snapshot WHERE stream_id='{s}' AND generation=1;")).await.unwrap();
        assert!(matches!(
            list_stream_sessions(&db, &s, &next, true).await,
            Err(Error::Database(MegaError::Traces(
                TracesError::InvalidCursor
            )))
        ));
        assert!(matches!(
            list_session_checkpoints(&db, &s, "two", &cp, true).await,
            Err(Error::Database(MegaError::Traces(
                TracesError::InvalidCursor
            )))
        ));
    }
}
