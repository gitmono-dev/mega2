//! Traces read API. Public while `[traces] public_read` is true (the default);
//! otherwise credentials and read decisions match traces Git.

use axum::{
    Extension, Json,
    extract::{FromRef, Path, Query, State, rejection::QueryRejection},
    http::HeaderMap,
};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::MonoApiServiceState,
    api_model::traces::{
        CheckpointPage, CheckpointQuery, CheckpointSummary, SearchPage, SearchQuery, SessionDetail,
        SessionPage, SessionQuery, StreamDirectory, StreamDirectoryQuery, TargetResolve,
        TargetResolveQuery, ThinkingPage, ThinkingQuery, TracesCapabilities, TranscriptPage,
        TranscriptQuery, admit_stream_directory_query,
    },
    ceres::api_service::state::ProtocolApiState,
    common::errors::{ApiError, MegaError, TracesError},
    contract::{
        git_protocol::http::{authenticate_trace_api, authorize_trace_api_read},
        policy::guard::bot_assertion::DelegatedBotContext,
    },
    jupiter::{
        service::{trace_query_service, trace_search_service},
        storage::base_storage::StorageConnector,
    },
};

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(capabilities))
        .routes(routes!(search))
        .routes(routes!(resolve_target))
        .routes(routes!(list_target_streams))
        .routes(routes!(list_stream_sessions))
        .routes(routes!(read_stream_session))
        .routes(routes!(list_session_checkpoints))
        .routes(routes!(read_session_checkpoint))
        .routes(routes!(read_session_checkpoint_transcript))
        .routes(routes!(read_session_checkpoint_thinking))
        .route_layer(axum::middleware::from_fn(get_only))
}

async fn get_only(
    req: axum::extract::Request,
    next: axum::middleware::Next,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    if req.method() != axum::http::Method::GET {
        return axum::http::StatusCode::METHOD_NOT_ALLOWED.into_response();
    }
    next.run(req).await
}

/// Search the one stream the caller may read.
///
/// The search runs inside the fixed budget of the shared response helper, and
/// the readiness of the search surface comes from the process index state.
#[utoipa::path(
    get,
    path = "/traces/streams/{stream_id}/search",
    params(
        ("stream_id" = String, Path, description = "Stream id"),
        ("q" = String, Query, description = "Literal keyword query"),
        ("limit" = Option<u64>, Query, description = "Page size; default 20, max 100"),
        ("cursor" = Option<String>, Query, description = "Continuation cursor for this scope")
    ),
    responses(
        (status = 200, description = "Search page", body = SearchPage),
        (status = 400, description = "Invalid parameter or cursor"),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable stream"),
        (status = 503, description = "Search unavailable or query timeout")
    ),
    tag = "Traces"
)]
pub async fn search(
    State(state): State<MonoApiServiceState>,
    Path(stream_id): Path<String>,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    query: Result<Query<SearchQuery>, QueryRejection>,
) -> Result<Json<SearchPage>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    if web.is_some() {
        return Err(ApiError::from(MegaError::from(TracesError::UnknownScope)));
    }
    let Query(query) =
        query.map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let request = trace_query_service::admit_search_request(&stream_id, query)
        .map_err(|error| ApiError::from(MegaError::from(error)))?;
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let may_read = match authorize_trace_api_read_for_stream(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        db,
        &stream_id,
        web.as_ref(),
    )
    .await
    {
        Ok(may_read) => may_read,
        Err(error) => return Err(ApiError::from(error)),
    };
    if !may_read {
        return Err(ApiError::from(MegaError::from(TracesError::UnknownScope)));
    }
    let index = state.storage.trace_search_index_service.state();
    let page = trace_query_service::read_search_page(db, &index, &request)
        .await
        .map_err(|error| ApiError::from(MegaError::from(error)))?;
    crate::api_model::traces_budget::fit_envelope(
        &page,
        &crate::api_model::traces_budget::ResponseBudget::from_protocol_limits(),
    )
    .map_err(|error| ApiError::from(MegaError::from(error)))?;
    Ok(Json(page))
}

/// Capabilities for an authenticated caller.
///
/// Limits come from [`crate::api_model::traces::TracesCapabilityLimits::from_protocol_limits`].
#[utoipa::path(
    get,
    path = "/traces/capabilities",
    responses(
        (status = 200, description = "Protocol capabilities", body = TracesCapabilities),
        (status = 401, description = "Missing or rejected credentials")
    ),
    tag = "Traces"
)]
pub async fn capabilities(
    State(state): State<MonoApiServiceState>,
    axum::extract::RawQuery(raw): axum::extract::RawQuery,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
) -> Result<Json<TracesCapabilities>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    authenticate_trace_api(
        &ProtocolApiState::from_ref(&state),
        &headers,
        bot_ctx.as_ref(),
        &state.session_store,
    )
    .await
    .map_err(ApiError::from)?;
    if raw.is_some_and(|q| !q.is_empty()) {
        return Err(ApiError::from(MegaError::from(
            TracesError::InvalidParameter,
        )));
    }
    let server_id = state
        .storage
        .config()
        .traces
        .deployment_server_id()
        .ok_or_else(|| ApiError::from(MegaError::from(TracesError::Unauthenticated)))?
        .to_owned();
    let index = state.storage.trace_search_index_service.state();
    let cjk_index_supported =
        trace_search_service::cjk_index_supported(state.storage.mono_storage().get_connection())
            .await
            .unwrap_or(false);
    let mut capabilities =
        trace_query_service::read_capabilities(&server_id, &index, cjk_index_supported);
    capabilities.snapshot_read_version = Some(2);
    Ok(Json(capabilities))
}

/// List streams of one target. The target id in the path is the only scope.
#[utoipa::path(
    get,
    path = "/traces/targets/{target_id}/streams",
    params(
        ("target_id" = String, Path, description = "Registered target id"),
        ("source" = Option<String>, Query, description = "Exact source_repo_id"),
        ("owner" = Option<String>, Query, description = "Exact principal id"),
        ("epoch" = Option<String>, Query, description = "Exact epoch id"),
        ("limit" = Option<u64>, Query, description = "Page size; default 50, max 200"),
        ("cursor" = Option<String>, Query, description = "Keyset cursor bound to these filters")
    ),
    responses(
        (status = 200, description = "Stream directory", body = StreamDirectory),
        (status = 400, description = "Invalid parameter or cursor"),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable target")
    ),
    tag = "Traces"
)]
pub async fn list_target_streams(
    State(state): State<MonoApiServiceState>,
    Path(target_id): Path<String>,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    query: Result<Query<StreamDirectoryQuery>, QueryRejection>,
) -> Result<Json<StreamDirectory>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    let Query(query) =
        query.map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let request = admit_stream_directory_query(&target_id, query)
        .map_err(|error| ApiError::from(MegaError::from(error)))?;
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let target = crate::jupiter::storage::trace_target_storage::find_by_id(db, &target_id)
        .await
        .map_err(ApiError::from)?;
    let Some(target) = target.filter(|row| row.active) else {
        return Err(ApiError::from(MegaError::from(TracesError::UnknownScope)));
    };
    let may_read = match authorize_trace_api_read(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        &target.project_path,
        web.as_ref(),
    )
    .await
    {
        Ok(_) => true,
        Err(MegaError::Traces(TracesError::UnknownScope)) => false,
        Err(error) => return Err(ApiError::from(error)),
    };
    match trace_query_service::snapshot::list_target_streams(db, &target_id, &request, may_read)
        .await
    {
        Ok(body) => Ok(Json(body)),
        Err(trace_query_service::StreamDirectoryError::UnknownScope) => {
            Err(ApiError::from(MegaError::from(TracesError::UnknownScope)))
        }
        Err(trace_query_service::StreamDirectoryError::InvalidParameter) => Err(ApiError::from(
            MegaError::from(TracesError::InvalidParameter),
        )),
        Err(trace_query_service::StreamDirectoryError::Database(error)) => {
            Err(ApiError::from(error))
        }
    }
}

/// The transcript text of one checkpoint, within the fixed byte budget.
#[utoipa::path(
    get,
    path = "/traces/streams/{stream_id}/sessions/{session_id}/checkpoints/{checkpoint_id}/transcript",
    params(
        ("stream_id" = String, Path, description = "Stream id"),
        ("session_id" = String, Path, description = "Session id"),
        ("checkpoint_id" = String, Path, description = "Checkpoint id"),
        ("max_bytes" = Option<u64>, Query, description = "Byte budget; default 16 KiB, max 128 KiB"),
        ("cursor" = Option<String>, Query, description = "Continuation cursor for this scope")
    ),
    responses(
        (status = 200, description = "Transcript page", body = TranscriptPage),
        (status = 400, description = "Invalid parameter or cursor"),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable checkpoint")
    ),
    tag = "Traces"
)]
pub async fn read_session_checkpoint_transcript(
    State(state): State<MonoApiServiceState>,
    Path((stream_id, session_id, checkpoint_id)): Path<(String, String, String)>,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    query: Result<Query<TranscriptQuery>, QueryRejection>,
) -> Result<Json<TranscriptPage>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    let Query(query) =
        query.map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let may_read = match authorize_trace_api_read_for_stream(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        db,
        &stream_id,
        web.as_ref(),
    )
    .await
    {
        Ok(may_read) => may_read,
        Err(error) => return Err(ApiError::from(error)),
    };
    crate::jupiter::service::trace_transcript_service::read(
        db,
        &state.storage.git_service.obj_storage,
        &stream_id,
        &session_id,
        &checkpoint_id,
        query,
        may_read,
    )
    .await
    .map(Json)
    .map_err(ApiError::from)
}

/// Structured reasoning blocks from one Pi checkpoint transcript.
#[utoipa::path(
    get,
    path = "/traces/streams/{stream_id}/sessions/{session_id}/checkpoints/{checkpoint_id}/thinking",
    params(
        ("stream_id" = String, Path, description = "Stream id"),
        ("session_id" = String, Path, description = "Session id"),
        ("checkpoint_id" = String, Path, description = "Checkpoint id"),
        ("cursor" = Option<String>, Query, description = "Continuation cursor for this checkpoint snapshot")
    ),
    responses(
        (status = 200, description = "Pi thinking page; non-Pi sessions return no blocks", body = ThinkingPage),
        (status = 400, description = "Invalid parameter or cursor"),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable checkpoint"),
        (status = 413, description = "Transcript or one thinking block exceeds the fixed budget"),
        (status = 409, description = "Checkpoint object integrity conflict"),
        (status = 503, description = "Query timeout or index not yet ready")
    ),
    tag = "Traces"
)]
pub async fn read_session_checkpoint_thinking(
    State(state): State<MonoApiServiceState>,
    Path((stream_id, session_id, checkpoint_id)): Path<(String, String, String)>,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    query: Result<Query<ThinkingQuery>, QueryRejection>,
) -> Result<Json<ThinkingPage>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    let Query(query) =
        query.map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let may_read = match authorize_trace_api_read_for_stream(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        db,
        &stream_id,
        web.as_ref(),
    )
    .await
    {
        Ok(may_read) => may_read,
        Err(error) => return Err(ApiError::from(error)),
    };
    crate::jupiter::service::trace_transcript_service::read_thinking(
        db,
        &state.storage.git_service.obj_storage,
        &stream_id,
        &session_id,
        &checkpoint_id,
        query,
        may_read,
    )
    .await
    .map(Json)
    .map_err(ApiError::from)
}

/// Checkpoints of one session. The stream scope is the only authorization scope.
#[utoipa::path(
    get,
    path = "/traces/streams/{stream_id}/sessions/{session_id}/checkpoints",
    params(
        ("stream_id" = String, Path, description = "Stream id"),
        ("session_id" = String, Path, description = "Session id"),
        ("limit" = Option<u64>, Query, description = "Page size; default 50, max 200"),
        ("cursor" = Option<String>, Query, description = "Keyset cursor bound to this scope")
    ),
    responses(
        (status = 200, description = "Checkpoint page", body = CheckpointPage),
        (status = 400, description = "Invalid parameter or cursor"),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable session")
    ),
    tag = "Traces"
)]
pub async fn list_session_checkpoints(
    State(state): State<MonoApiServiceState>,
    Path((stream_id, session_id)): Path<(String, String)>,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    query: Result<Query<CheckpointQuery>, QueryRejection>,
) -> Result<Json<CheckpointPage>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    let Query(query) =
        query.map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let may_read = match authorize_trace_api_read_for_stream(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        db,
        &stream_id,
        web.as_ref(),
    )
    .await
    {
        Ok(may_read) => may_read,
        Err(error) => return Err(ApiError::from(error)),
    };
    match trace_query_service::snapshot::list_session_checkpoints(
        db,
        &stream_id,
        &session_id,
        &query,
        may_read,
    )
    .await
    {
        Ok(body) => Ok(Json(body)),
        Err(trace_query_service::SessionReadError::UnknownScope) => {
            Err(ApiError::from(MegaError::from(TracesError::UnknownScope)))
        }
        Err(trace_query_service::SessionReadError::InvalidParameter) => Err(ApiError::from(
            MegaError::from(TracesError::InvalidParameter),
        )),
        Err(trace_query_service::SessionReadError::Database(error)) => Err(ApiError::from(error)),
    }
}

/// One checkpoint of one session. The stream scope is the only authorization scope.
#[utoipa::path(
    get,
    path = "/traces/streams/{stream_id}/sessions/{session_id}/checkpoints/{checkpoint_id}",
    params(
        ("stream_id" = String, Path, description = "Stream id"),
        ("session_id" = String, Path, description = "Session id"),
        ("checkpoint_id" = String, Path, description = "Checkpoint id")
    ),
    responses(
        (status = 200, description = "Checkpoint metadata", body = CheckpointSummary),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable checkpoint")
    ),
    tag = "Traces"
)]
pub async fn read_session_checkpoint(
    State(state): State<MonoApiServiceState>,
    Path((stream_id, session_id, checkpoint_id)): Path<(String, String, String)>,
    axum::extract::RawQuery(raw): axum::extract::RawQuery,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
) -> Result<Json<CheckpointSummary>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    if raw.is_some_and(|q| !q.is_empty()) {
        return Err(ApiError::from(MegaError::from(
            TracesError::InvalidParameter,
        )));
    }
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let may_read = match authorize_trace_api_read_for_stream(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        db,
        &stream_id,
        web.as_ref(),
    )
    .await
    {
        Ok(may_read) => may_read,
        Err(error) => return Err(ApiError::from(error)),
    };
    match trace_query_service::snapshot::read_session_checkpoint(
        db,
        &stream_id,
        &session_id,
        &checkpoint_id,
        may_read,
    )
    .await
    {
        Ok(body) => Ok(Json(body)),
        Err(trace_query_service::SessionReadError::UnknownScope) => {
            Err(ApiError::from(MegaError::from(TracesError::UnknownScope)))
        }
        Err(trace_query_service::SessionReadError::InvalidParameter) => Err(ApiError::from(
            MegaError::from(TracesError::InvalidParameter),
        )),
        Err(trace_query_service::SessionReadError::Database(error)) => Err(ApiError::from(error)),
    }
}

/// Sessions of one stream. The stream scope is the only authorization scope.
#[utoipa::path(
    get,
    path = "/traces/streams/{stream_id}/sessions",
    params(
        ("stream_id" = String, Path, description = "Stream id"),
        ("agent" = Option<String>, Query, description = "Exact metadata.agent_kind"),
        ("session" = Option<String>, Query, description = "Exact session key"),
        ("code_commit" = Option<String>, Query, description = "Exact code OID"),
        ("since" = Option<String>, Query, description = "RFC3339 lower bound"),
        ("until" = Option<String>, Query, description = "RFC3339 upper bound"),
        ("limit" = Option<u64>, Query, description = "Page size; default 50, max 200"),
        ("cursor" = Option<String>, Query, description = "Keyset cursor bound to these filters")
    ),
    responses(
        (status = 200, description = "Session page", body = SessionPage),
        (status = 400, description = "Invalid parameter or cursor"),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable stream")
    ),
    tag = "Traces"
)]
pub async fn list_stream_sessions(
    State(state): State<MonoApiServiceState>,
    Path(stream_id): Path<String>,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    query: Result<Query<SessionQuery>, QueryRejection>,
) -> Result<Json<SessionPage>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    let Query(query) =
        query.map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let may_read = match authorize_trace_api_read_for_stream(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        db,
        &stream_id,
        web.as_ref(),
    )
    .await
    {
        Ok(may_read) => may_read,
        Err(error) => return Err(ApiError::from(error)),
    };
    match trace_query_service::snapshot::list_stream_sessions(db, &stream_id, &query, may_read)
        .await
    {
        Ok(body) => Ok(Json(body)),
        Err(trace_query_service::SessionReadError::UnknownScope) => {
            Err(ApiError::from(MegaError::from(TracesError::UnknownScope)))
        }
        Err(trace_query_service::SessionReadError::InvalidParameter) => Err(ApiError::from(
            MegaError::from(TracesError::InvalidParameter),
        )),
        Err(trace_query_service::SessionReadError::Database(error)) => Err(ApiError::from(error)),
    }
}

/// One session of one stream. The stream scope is the only authorization scope.
#[utoipa::path(
    get,
    path = "/traces/streams/{stream_id}/sessions/{session_id}",
    params(
        ("stream_id" = String, Path, description = "Stream id"),
        ("session_id" = String, Path, description = "Session key")
    ),
    responses(
        (status = 200, description = "Session metadata", body = SessionDetail),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable session")
    ),
    tag = "Traces"
)]
pub async fn read_stream_session(
    State(state): State<MonoApiServiceState>,
    Path((stream_id, session_id)): Path<(String, String)>,
    axum::extract::RawQuery(raw): axum::extract::RawQuery,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
) -> Result<Json<SessionDetail>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    if raw.is_some_and(|q| !q.is_empty()) {
        return Err(ApiError::from(MegaError::from(
            TracesError::InvalidParameter,
        )));
    }
    let mono = state.storage.mono_storage();
    let db = mono.get_connection();
    let may_read = match authorize_trace_api_read_for_stream(
        &protocol,
        &headers,
        bot_ctx.as_ref(),
        db,
        &stream_id,
        web.as_ref(),
    )
    .await
    {
        Ok(may_read) => may_read,
        Err(error) => return Err(ApiError::from(error)),
    };
    match trace_query_service::snapshot::read_stream_session(db, &stream_id, &session_id, may_read)
        .await
    {
        Ok(body) => Ok(Json(body)),
        Err(trace_query_service::SessionReadError::UnknownScope) => {
            Err(ApiError::from(MegaError::from(TracesError::UnknownScope)))
        }
        Err(trace_query_service::SessionReadError::InvalidParameter) => Err(ApiError::from(
            MegaError::from(TracesError::InvalidParameter),
        )),
        Err(trace_query_service::SessionReadError::Database(error)) => Err(ApiError::from(error)),
    }
}

/// Read decision for one stream, resolved through its active target path.
async fn authorize_trace_api_read_for_stream(
    protocol: &ProtocolApiState,
    headers: &HeaderMap,
    bot_ctx: Option<&DelegatedBotContext>,
    db: &sea_orm::DatabaseConnection,
    stream_id: &str,
    web: Option<&crate::api::oauth::model::LoginUser>,
) -> Result<bool, MegaError> {
    use sea_orm::EntityTrait;
    let stream = crate::callisto::trace_stream::Entity::find_by_id(stream_id.to_owned())
        .one(db)
        .await?
        .ok_or_else(|| MegaError::from(TracesError::UnknownScope))?;
    let target = crate::jupiter::storage::trace_target_storage::find_by_id(db, &stream.target_id)
        .await?
        .filter(|row| row.active)
        .ok_or_else(|| MegaError::from(TracesError::UnknownScope))?;
    match authorize_trace_api_read(protocol, headers, bot_ctx, &target.project_path, web).await {
        Ok(_) => Ok(true),
        Err(MegaError::Traces(TracesError::UnknownScope)) => Ok(false),
        Err(error) => Err(error),
    }
}

/// Locate one active registered target. Missing and unreadable paths are the same 404.
///
/// Authentication runs first. An authenticated missing or non-canonical `path`
/// is 400 `invalid_parameter`.
#[utoipa::path(
    get,
    path = "/traces/targets/resolve",
    params(("path" = String, Query, description = "Canonical project path")),
    responses(
        (status = 200, description = "Registered target", body = TargetResolve),
        (status = 401, description = "Missing or rejected credentials"),
        (status = 404, description = "Unknown or unreadable target")
    ),
    tag = "Traces"
)]
pub async fn resolve_target(
    State(state): State<MonoApiServiceState>,
    headers: HeaderMap,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    query: Result<Query<TargetResolveQuery>, QueryRejection>,
) -> Result<Json<TargetResolve>, ApiError> {
    let bot_ctx = bot_ctx.map(|Extension(ctx)| ctx);
    let protocol = ProtocolApiState::from_ref(&state);
    let web = authenticate_trace_api(&protocol, &headers, bot_ctx.as_ref(), &state.session_store)
        .await
        .map_err(ApiError::from)?;
    let Query(query) =
        query.map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let path = crate::jupiter::storage::trace_target_storage::canonical_project_path(&query.path)
        .map_err(|_| ApiError::from(MegaError::from(TracesError::InvalidParameter)))?;
    let may_read =
        match authorize_trace_api_read(&protocol, &headers, bot_ctx.as_ref(), &path, web.as_ref())
            .await
        {
            Ok(_) => true,
            Err(MegaError::Traces(TracesError::UnknownScope)) => false,
            Err(error) => return Err(ApiError::from(error)),
        };
    match trace_query_service::resolve_registered_target(
        state.storage.mono_storage().get_connection(),
        &path,
        may_read,
    )
    .await
    {
        Ok(body) => Ok(Json(body)),
        Err(trace_query_service::TargetResolveError::UnknownScope) => {
            Err(ApiError::from(MegaError::from(TracesError::UnknownScope)))
        }
        Err(trace_query_service::TargetResolveError::InvalidPath) => Err(ApiError::from(
            MegaError::from(TracesError::InvalidParameter),
        )),
        Err(trace_query_service::TargetResolveError::Database(error)) => Err(ApiError::from(error)),
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use axum::{
        body::Body,
        http::{Request, StatusCode},
    };
    use sea_orm::{ActiveModelTrait, ColumnTrait, EntityTrait, QueryFilter, Set};
    use tower::ServiceExt;
    use uuid::Uuid;

    use super::*;
    use crate::{
        api::{
            MonoApiServiceState,
            oauth::{
                api_store::{BrowserSessionStore, CountingSessionStore},
                model::LoginUser,
            },
        },
        api_model::traces::TracesCapabilityLimits,
        ceres::api_service::cache::GitObjectCache,
        config::{PushAuth, PushTokenConfig, testing::isolated_config},
        jupiter::{
            storage::Storage,
            tests::{test_redis_manager, test_storage_with_config},
        },
    };

    const SERVER_ID: &str = "11111111-1111-4111-8111-111111111111";

    fn token(name: &str, secret: &str, paths: Option<Vec<String>>) -> PushTokenConfig {
        PushTokenConfig {
            name: name.to_owned(),
            token: secret.to_owned(),
            paths,
        }
    }

    async fn bind(db: &sea_orm::DatabaseConnection, credential_id: &str) {
        let now = chrono::Utc::now().fixed_offset();
        let principal_id = Uuid::new_v4().to_string();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(principal_id.clone()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("principal");
        crate::callisto::trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal_id),
            namespace: Set("static_push_token".to_owned()),
            credential_id: Set(credential_id.to_owned()),
            created_at: Set(now),
            retired_at: Set(None),
        }
        .insert(db)
        .await
        .expect("binding");
    }

    /// `wide` and `narrow` have active traces bindings; `unbound` is a valid
    /// push token with no binding.
    async fn traces_app() -> (axum::Router, sea_orm::DatabaseConnection, tempfile::TempDir) {
        let dir = tempfile::tempdir().expect("dir");
        let mut config = isolated_config(dir.path().join("config"));
        config.traces.enabled = true;
        config.traces.server_id = Some(SERVER_ID.to_owned());
        config.traces.public_read = false;
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![
            token("wide", "wide-secret", None),
            token("narrow", "narrow-secret", Some(vec!["/other".to_owned()])),
            token("unbound", "unbound-secret", None),
        ];
        let storage = test_storage_with_config(dir.path(), config).await;
        let db = storage.mono_storage().get_connection().clone();
        bind(&db, "wide").await;
        bind(&db, "narrow").await;
        crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/app",
            None,
        )
        .await
        .expect("target");
        let state = MonoApiServiceState {
            entity_store: storage.entity_store.clone(),
            storage,
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache: Arc::new(GitObjectCache {
                connection: test_redis_manager().await,
                prefix: String::new(),
            }),
            listen_addr: "127.0.0.1:0".to_owned(),
        };
        (routers().with_state(state).into(), db, dir)
    }

    async fn get(app: axum::Router, uri: &str, secret: Option<&str>) -> (StatusCode, String) {
        let mut request = Request::builder().uri(uri);
        if let Some(secret) = secret {
            request = request.header("authorization", format!("Bearer {secret}"));
        }
        let response = app
            .oneshot(request.body(Body::empty()).unwrap())
            .await
            .expect("response");
        let status = response.status();
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        (status, String::from_utf8(bytes.to_vec()).expect("utf8"))
    }

    const BOT_SECRET: &str = "spb05-test-hmac-secret-at-least-32-bytes-long!!";

    fn sign_bot_jwt(scopes: &[&str], prefixes: &[&str], delegator: &str) -> String {
        use base64::Engine;
        use ring::hmac;

        let now = chrono::Utc::now().timestamp();
        let header = base64::engine::general_purpose::URL_SAFE_NO_PAD
            .encode(r#"{"alg":"HS256","typ":"JWT","kid":"k1"}"#);
        let payload = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(
            serde_json::json!({
                "iss": "megaui",
                "aud": "mega2",
                "jti": Uuid::new_v4().to_string(),
                "iat": now,
                "exp": now + 60,
                "bot_id": "bot-spb05",
                "bot_slug": "trace-reader",
                "delegator_username": delegator,
                "grant_id": "grant-spb05",
                "scopes": scopes,
                "path_prefixes": prefixes
            })
            .to_string(),
        );
        let signing_input = format!("{header}.{payload}");
        let key = hmac::Key::new(hmac::HMAC_SHA256, BOT_SECRET.as_bytes());
        let sig = base64::engine::general_purpose::URL_SAFE_NO_PAD
            .encode(hmac::sign(&key, signing_input.as_bytes()).as_ref());
        format!("{signing_input}.{sig}")
    }

    /// One indexed checkpoint; returns stream id, session id, session key, and
    /// checkpoint id.
    async fn seed_stream_data(
        storage: &Storage,
        owner_id: &str,
        target_id: &str,
        session_key: &str,
        text: &str,
    ) -> (String, String, String, String) {
        let mono = storage.mono_storage();
        let db = mono.get_connection();
        let now = chrono::Utc::now().fixed_offset();
        let stream_id = Uuid::new_v4().to_string();
        crate::callisto::trace_stream::ActiveModel {
            id: Set(stream_id.clone()),
            principal_id: Set(owner_id.to_owned()),
            target_id: Set(target_id.to_owned()),
            source_repo_id: Set("src-spb05".to_string()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha1".to_string()),
            tip_oid: Set(Some("a".repeat(40))),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("stream");

        let session_id = Uuid::new_v4().to_string();
        crate::callisto::trace_session::ActiveModel {
            id: Set(session_id.clone()),
            stream_id: Set(stream_id.clone()),
            session_key: Set(session_key.to_owned()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("session");

        let checkpoint_id = Uuid::new_v4().to_string();
        crate::callisto::trace_checkpoint::ActiveModel {
            id: Set(checkpoint_id.clone()),
            stream_id: Set(stream_id.clone()),
            checkpoint_key: Set("cp-1".to_string()),
            original_tree: Set("c".repeat(40)),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("checkpoint");

        let resource_id = Uuid::new_v4().to_string();
        crate::callisto::trace_resource::ActiveModel {
            id: Set(resource_id.clone()),
            stream_id: Set(stream_id.clone()),
            checkpoint_id: Set(checkpoint_id.clone()),
            ordinal: Set(0),
            byte_start: Set(0),
            byte_end: Set(text.len() as i64),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("resource");

        let fragment_id = Uuid::new_v4().to_string();
        crate::callisto::trace_fragment::ActiveModel {
            id: Set(fragment_id.clone()),
            stream_id: Set(stream_id.clone()),
            content_digest: Set("d".repeat(64)),
            index_version: Set(1),
            body: Set(text.to_owned()),
            ascii_fold: Set(text.to_ascii_lowercase()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("fragment");

        crate::callisto::trace_fragment::membership::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            fragment_id: Set(fragment_id),
            stream_id: Set(stream_id.clone()),
            checkpoint_id: Set(checkpoint_id.clone()),
            resource_id: Set(resource_id.clone()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("membership");

        use sea_orm::ConnectionTrait;
        use sha2::{Digest, Sha256};

        use crate::jupiter::{
            service::trace_object_service::{IdleControl, RawObjectType, raw_object_oid},
            storage::trace_object_storage::put_raw,
        };
        let bytes = text.as_bytes();
        let size = bytes.len();
        let digest = hex::encode(Sha256::digest(bytes));
        let oid = raw_object_oid("sha1", RawObjectType::Blob, bytes, &IdleControl)
            .await
            .unwrap();
        put_raw(
            &storage.git_service.obj_storage,
            &stream_id,
            "sha1",
            &oid,
            bytes,
        )
        .await
        .unwrap();
        db.execute_unprepared(&format!("
            INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state)
              VALUES ('{stream_id}','{stream_id}',1,'{stream_id}',repeat('a',40),'indexed');
            INSERT INTO trace_snapshot_head(stream_id,generation,indexed_seq) VALUES ('{stream_id}',1,1);
            INSERT INTO trace_snapshot_session(stream_id,session_key,session_id)
              VALUES ('{stream_id}','libra:{session_key}','{session_id}');
            INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,
                redacted,resource_id,content_digest,byte_len,status)
              VALUES ('{stream_id}',1,'{checkpoint_id}',1,'{session_id}','agent',true,'{resource_id}','{digest}',{size},'complete');
            INSERT INTO trace_object(id,stream_id,hash_kind,oid,visible)
              VALUES ('{stream_id}','{stream_id}','sha1','{oid}',true);
            INSERT INTO trace_snapshot_part(stream_id,generation,checkpoint_id,ordinal,oid,byte_start,byte_end)
              VALUES ('{stream_id}',1,'{checkpoint_id}',0,'{oid}',0,{size});")).await.unwrap();
        (stream_id, session_id, session_key.to_owned(), checkpoint_id)
    }

    #[tokio::test]
    async fn capabilities_base_requires_a_traces_credential_and_projects_protocol_limits() {
        let (app, _, _dir) = traces_app().await;
        let uri = "/traces/capabilities";
        let (status, body) = get(app.clone(), uri, None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{body}");
        assert!(body.contains("unauthenticated"), "{body}");
        let (status, body) = get(app.clone(), uri, Some("wrong-secret")).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{body}");
        let (status, body) = get(app.clone(), uri, Some("unbound-secret")).await;
        assert_eq!(status, StatusCode::OK, "{body}");

        let (status, first) = get(app.clone(), uri, Some("wide-secret")).await;
        assert_eq!(status, StatusCode::OK, "{first}");
        let (status, second) = get(app, uri, Some("wide-secret")).await;
        assert_eq!(status, StatusCode::OK, "{second}");
        let first: serde_json::Value = serde_json::from_str(&first).unwrap();
        let second: serde_json::Value = serde_json::from_str(&second).unwrap();
        assert_eq!(first["protocol"], "libra-traces/v1");
        assert_eq!(first["snapshot_read_version"], 2);
        assert_eq!(first["server_id"], SERVER_ID);
        assert_eq!(first["server_id"], second["server_id"]);
        assert_eq!(first["git_transports"], serde_json::json!(["http", "ssh"]));
        assert_eq!(
            first["object_formats"],
            serde_json::json!(["sha1", "sha256"])
        );
        assert_eq!(
            first["limits"],
            serde_json::to_value(TracesCapabilityLimits::from_protocol_limits()).unwrap()
        );
    }

    #[tokio::test]
    async fn capabilities_base_accepts_mono_access_token_in_review_mode() {
        let dir = tempfile::tempdir().expect("dir");
        let mut config = isolated_config(dir.path().join("config"));
        config.traces.enabled = true;
        config.traces.server_id = Some(SERVER_ID.to_owned());
        config.traces.public_read = false;
        config.git.push_auth = None;
        let storage = test_storage_with_config(dir.path(), config).await;
        let mono = storage.mono_storage();
        let db = mono.get_connection();
        crate::callisto::access_token::ActiveModel {
            id: Set(101),
            username: Set("synthetic-user".to_owned()),
            token: Set("synthetic-access-token".to_owned()),
            created_at: Set(chrono::Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(db)
        .await
        .expect("access token");
        let db = storage.mono_storage().get_connection().clone();
        let state = MonoApiServiceState {
            entity_store: storage.entity_store.clone(),
            storage,
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache: Arc::new(GitObjectCache {
                connection: test_redis_manager().await,
                prefix: String::new(),
            }),
            listen_addr: "127.0.0.1:0".to_owned(),
        };
        let app = routers().with_state(state).into();
        let (status, body) = get(app, "/traces/capabilities", Some("synthetic-access-token")).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let bindings = crate::callisto::trace_credential_binding::Entity::find()
            .all(&db)
            .await
            .unwrap();
        assert!(bindings.is_empty(), "{bindings:?}");
    }

    #[tokio::test]
    async fn capabilities_readiness_route_reports_the_process_index_state() {
        let (app, _, _dir) = traces_app().await;
        let (status, body) = get(app, "/traces/capabilities", Some("wide-secret")).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let json: serde_json::Value = serde_json::from_str(&body).unwrap();
        // This fixture has no reviewed extension, so the index is unavailable
        // and the search surface stays closed with a stable reason.
        assert_eq!(json["search_ready"], false);
        assert_eq!(json["bounded_scan_supported"], false);
        assert!(json["search_unavailable_reason"].is_string(), "{json}");
    }

    #[tokio::test]
    async fn target_resolve_parameter_error_is_invalid_parameter_after_auth() {
        let (app, _, _dir) = traces_app().await;
        let (status, body) = get(app.clone(), "/traces/targets/resolve", Some("wide-secret")).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert!(body.contains("invalid_parameter"), "{body}");
        let (status, body) = get(
            app,
            "/traces/targets/resolve?path=/project/../app",
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert!(body.contains("invalid_parameter"), "{body}");
    }

    #[tokio::test]
    async fn response_budget_routes_reject_an_over_budget_envelope_as_valid_json() {
        use crate::api_model::traces_budget::{ResponseBudget, fit_envelope};

        // The shared budget is the one the protocol declares.
        let budget = ResponseBudget::from_protocol_limits();
        assert_eq!(
            budget.max_bytes,
            crate::config::TracesProtocolLimits::RESPONSE_BYTES_MAX
        );

        // An over-budget response is rejected whole, and the error the client
        // reads is still valid JSON.
        let error = fit_envelope(&"a".repeat(2 * 1024 * 1024), &budget).expect_err("budget");
        assert_eq!(error.code(), "response_budget");
        assert_eq!(error.http_status().as_u16(), 413);
        let rendered = serde_json::to_string(&error.public_message()).expect("error JSON");
        assert!(
            serde_json::from_str::<serde_json::Value>(&rendered).is_ok(),
            "{rendered}"
        );

        // A response that fits is returned whole.
        let ok = fit_envelope(&"ab", &budget).expect("envelope");
        assert_eq!(ok, b"\"ab\"".to_vec());
    }

    #[tokio::test]
    async fn stream_directory_filters_and_rejects_unreadable_targets() {
        use sea_orm::Set;
        let (app, db, _dir) = traces_app().await;
        let target = crate::callisto::trace_target::Entity::find()
            .one(&db)
            .await
            .unwrap()
            .unwrap();
        let now = chrono::Utc::now().fixed_offset();
        async fn owner(db: &sea_orm::DatabaseConnection) -> String {
            let id = Uuid::new_v4().to_string();
            crate::callisto::trace_principal::ActiveModel {
                id: Set(id.clone()),
                created_at: Set(chrono::Utc::now().fixed_offset()),
            }
            .insert(db)
            .await
            .unwrap();
            id
        }
        let owner_a = owner(&db).await;
        let owner_b = owner(&db).await;
        let epoch_a = Uuid::new_v4().to_string();
        let epoch_b = Uuid::new_v4().to_string();
        for (owner_id, source, epoch) in [
            (owner_a.as_str(), "src-a", epoch_a.as_str()),
            (owner_b.as_str(), "src-b", epoch_b.as_str()),
        ] {
            crate::callisto::trace_stream::ActiveModel {
                id: Set(Uuid::new_v4().to_string()),
                principal_id: Set(owner_id.to_owned()),
                target_id: Set(target.id.clone()),
                source_repo_id: Set(source.to_owned()),
                epoch_id: Set(epoch.to_owned()),
                hash_kind: Set("sha1".to_owned()),
                tip_oid: Set(None),
                created_at: Set(now),
            }
            .insert(&db)
            .await
            .unwrap();
        }
        let path = format!("/traces/targets/{}/streams", target.id);
        let (status, body) = get(app.clone(), &path, None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{body}");
        let (status, body) = get(app.clone(), &format!("{path}?limit=0"), None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{body}");
        let (status, body) = get(app.clone(), &path, Some("wide-secret")).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let json: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(json["items"].as_array().unwrap().len(), 2);
        assert!(
            json["items"]
                .as_array()
                .unwrap()
                .iter()
                .all(|item| item["target_id"] == target.id)
        );
        let (status, body) = get(
            app.clone(),
            &format!("{path}?source=src-b"),
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let json: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(json["items"].as_array().unwrap().len(), 1);
        assert_eq!(json["items"][0]["source"], "src-b");
        let (status, body) = get(
            app.clone(),
            &format!("{path}?owner={owner_b}"),
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let json: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(json["items"][0]["owner"], owner_b);
        let (status, body) = get(
            app.clone(),
            &format!("{path}?epoch={epoch_a}"),
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let json: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(json["items"][0]["epoch"], epoch_a);
        let (status, body) =
            get(app.clone(), &format!("{path}?limit=1"), Some("wide-secret")).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let json: serde_json::Value = serde_json::from_str(&body).unwrap();
        let cursor = json["next_cursor"].as_str().unwrap();
        let (status, body) = get(
            app.clone(),
            &format!("{path}?limit=1&source=other&cursor={cursor}"),
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert!(body.contains("invalid_cursor"), "{body}");
        let (status, body) = get(
            app.clone(),
            &format!("{path}?limit=201"),
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert!(body.contains("invalid_parameter"), "{body}");
        let (status, body) = get(app.clone(), &path, Some("unbound-secret")).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
        let (status, body) = get(app.clone(), &path, Some("narrow-secret")).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
        let (status, body) = get(
            app,
            &format!("/traces/targets/{}/streams", Uuid::new_v4()),
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    }

    #[tokio::test]
    async fn trace_api_auth_regression_unbound_and_unreadable_credentials() {
        let (app, db, _dir) = traces_app().await;
        let before = crate::callisto::trace_target::Entity::find()
            .all(&db)
            .await
            .unwrap();
        let uri = "/traces/targets/resolve?path=/project/app";
        let (status, body) = get(app.clone(), uri, None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{body}");
        let (status, body) = get(app.clone(), "/traces/targets/resolve", None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "{body}");
        let (status, body) = get(app.clone(), uri, Some("unbound-secret")).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
        assert!(body.contains("unknown_scope"), "{body}");
        let (status, body) = get(app.clone(), uri, Some("narrow-secret")).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
        assert!(body.contains("unknown_scope"), "{body}");
        let (status, body) = get(
            app.clone(),
            "/traces/targets/resolve?path=/missing",
            Some("wide-secret"),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");

        let (status, body) = get(app.clone(), uri, Some("wide-secret")).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let json: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(json["target_id"], before[0].id);
        assert_eq!(json["project_path"], "/project/app");
        assert_eq!(json["target_kind"], "native");
        let after = crate::callisto::trace_target::Entity::find()
            .all(&db)
            .await
            .unwrap();
        assert_eq!(before.len(), 1);
        assert_eq!(after, before);
        let binding = crate::callisto::trace_credential_binding::Entity::find()
            .filter(crate::callisto::trace_credential_binding::Column::CredentialId.eq("wide"))
            .one(&db)
            .await
            .unwrap()
            .unwrap();
        let mut retired: crate::callisto::trace_credential_binding::ActiveModel = binding.into();
        retired.retired_at = Set(Some(chrono::Utc::now().fixed_offset()));
        retired.update(&db).await.unwrap();
        let (status, body) = get(app, uri, Some("wide-secret")).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    }

    fn seed_bot_acl(storage: &Storage) {
        let acl_json = serde_json::json!({
            "users": {
                r#"User::"app-reader""#: { "euid": r#"User::"app-reader""#, "parents": [r#"UserGroup::"app_reader""#] }
            },
            "user_groups": {
                r#"UserGroup::"root_admin""#: { "euid": r#"UserGroup::"root_admin""#, "parents": [r#"UserGroup::"root_maint""#] },
                r#"UserGroup::"root_maint""#: { "euid": r#"UserGroup::"root_maint""#, "parents": [r#"UserGroup::"root_reader""#] },
                r#"UserGroup::"root_reader""#: { "euid": r#"UserGroup::"root_reader""#, "parents": [] },
                r#"UserGroup::"app_admin""#: { "euid": r#"UserGroup::"app_admin""#, "parents": [r#"UserGroup::"app_maint""#] },
                r#"UserGroup::"app_maint""#: { "euid": r#"UserGroup::"app_maint""#, "parents": [r#"UserGroup::"app_reader""#] },
                r#"UserGroup::"app_reader""#: { "euid": r#"UserGroup::"app_reader""#, "parents": [] },
                r#"UserGroup::"sec_admin""#: { "euid": r#"UserGroup::"sec_admin""#, "parents": [r#"UserGroup::"sec_maint""#] },
                r#"UserGroup::"sec_maint""#: { "euid": r#"UserGroup::"sec_maint""#, "parents": [r#"UserGroup::"sec_reader""#] },
                r#"UserGroup::"sec_reader""#: { "euid": r#"UserGroup::"sec_reader""#, "parents": [] }
            },
            "repos": {
                r#"Repository::"/""#: { "euid": r#"Repository::"/""#, "parents": [], "is_private": true, "admins": r#"UserGroup::"root_admin""#, "maintainers": r#"UserGroup::"root_maint""#, "readers": r#"UserGroup::"root_reader""# },
                r#"Repository::"/project/app""#: { "euid": r#"Repository::"/project/app""#, "parents": [], "is_private": true, "admins": r#"UserGroup::"app_admin""#, "maintainers": r#"UserGroup::"app_maint""#, "readers": r#"UserGroup::"app_reader""# },
                r#"Repository::"/project/secret""#: { "euid": r#"Repository::"/project/secret""#, "parents": [], "is_private": true, "admins": r#"UserGroup::"sec_admin""#, "maintainers": r#"UserGroup::"sec_maint""#, "readers": r#"UserGroup::"sec_reader""# }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string();
        storage
            .entity_store
            .ensure(&acl_json)
            .expect("ensure entity store");
    }

    #[tokio::test]
    async fn spb05_all_9_traces_read_routes_bot_allowed_uniform_404_missing_scope_403_and_pat_zero_regression()
     {
        use axum::middleware;

        use crate::contract::policy::guard::bot_assertion::{
            BOT_ASSERTION_HEADER, bot_assertion_guard,
        };

        let dir = tempfile::tempdir().expect("dir");
        let mut config = isolated_config(dir.path().join("config"));
        config.traces.enabled = true;
        config.traces.server_id = Some(SERVER_ID.to_owned());
        config.traces.public_read = false;
        config.cedar.enforcement = "enforce".to_owned();
        config.bot_auth.enabled = true;
        config.bot_auth.kid = Some("k1".to_owned());
        config.bot_auth.hmac_secret = Some(crate::config::secret::SecretString::new(
            BOT_SECRET.to_owned(),
        ));
        config.git.push_auth = Some(PushAuth::Token);
        config.git.push_tokens = vec![token("wide", "wide-secret", None)];

        let storage = test_storage_with_config(dir.path(), config).await;
        let db = storage.mono_storage().get_connection().clone();
        bind(&db, "wide").await;

        seed_bot_acl(&storage);

        let target_app = crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/app",
            None,
        )
        .await
        .expect("target app");
        let target_secret = crate::jupiter::storage::trace_target_storage::insert_active(
            &db,
            "native",
            "/project/secret",
            None,
        )
        .await
        .expect("target secret");

        let now = chrono::Utc::now().fixed_offset();
        let owner_id = Uuid::new_v4().to_string();
        crate::callisto::trace_principal::ActiveModel {
            id: Set(owner_id.clone()),
            created_at: Set(now),
        }
        .insert(&db)
        .await
        .expect("principal");

        let (stream_app, session_id_app, session_key_app, cp_app) = seed_stream_data(
            &storage,
            &owner_id,
            &target_app.id,
            "sess-app-1",
            "hello visible trace",
        )
        .await;
        let (stream_secret, session_id_secret, session_key_secret, cp_secret) = seed_stream_data(
            &storage,
            &owner_id,
            &target_secret.id,
            "sess-sec-1",
            "top secret trace",
        )
        .await;

        let state = MonoApiServiceState {
            entity_store: storage.entity_store.clone(),
            storage: storage.clone(),
            session_store: BrowserSessionStore::Anonymous,
            git_object_cache: Arc::new(GitObjectCache {
                connection: test_redis_manager().await,
                prefix: String::new(),
            }),
            listen_addr: "127.0.0.1:0".to_owned(),
        };
        let (traces_router, _) = routers().split_for_parts();
        let app: axum::Router = axum::Router::new()
            .nest("/api/v1", traces_router.with_state(state))
            .layer(middleware::from_fn_with_state(storage, bot_assertion_guard));

        let send_bot = |uri: String, jwt: String| {
            let app = app.clone();
            async move {
                let resp = app
                    .oneshot(
                        Request::get(uri)
                            .header(BOT_ASSERTION_HEADER, jwt)
                            .body(Body::empty())
                            .expect("req"),
                    )
                    .await
                    .expect("resp");
                let status = resp.status();
                let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
                    .await
                    .expect("body");
                (status, String::from_utf8(bytes.to_vec()).expect("utf8"))
            }
        };

        let bot_jwt = sign_bot_jwt(&["traces:read"], &["/project/app"], "app-reader");

        // 1. All 9 Traces read routes work for authorized Bot on /project/app.
        let ok_uris = [
            "/api/v1/traces/capabilities".to_string(),
            "/api/v1/traces/targets/resolve?path=/project/app".to_string(),
            format!("/api/v1/traces/targets/{}/streams", target_app.id),
            format!("/api/v1/traces/streams/{stream_app}/sessions"),
            format!("/api/v1/traces/streams/{stream_app}/sessions/{session_key_app}"),
            format!("/api/v1/traces/streams/{stream_app}/sessions/{session_id_app}/checkpoints"),
            format!(
                "/api/v1/traces/streams/{stream_app}/sessions/{session_id_app}/checkpoints/{cp_app}"
            ),
            format!(
                "/api/v1/traces/streams/{stream_app}/sessions/{session_id_app}/checkpoints/{cp_app}/transcript"
            ),
        ];
        for uri in ok_uris {
            let (status, body) = send_bot(uri.clone(), bot_jwt.clone()).await;
            assert_eq!(status, StatusCode::OK, "expected 200 on {uri}: {body}");
            if uri.ends_with("/transcript") {
                assert!(body.contains("hello visible trace"), "{body}");
            }
        }
        for suffix in [
            "agent=a&agent=b",
            "other=value",
            "code_commit=abcd",
            "since=invalid",
            "cursor=v1.old.key",
        ] {
            let (status, body) = send_bot(
                format!("/api/v1/traces/streams/{stream_app}/sessions?{suffix}"),
                bot_jwt.clone(),
            )
            .await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "{suffix}: {body}");
            let expected = if suffix.starts_with("cursor=") {
                "invalid_cursor"
            } else {
                "invalid_parameter"
            };
            assert!(body.contains(expected), "{body}");
        }
        // 9th route: /search (passes authz; returns 503 search_unavailable without GIN index, never 401/403/404).
        let (search_status, search_body) = send_bot(
            format!("/api/v1/traces/streams/{stream_app}/search?q=hello"),
            bot_jwt.clone(),
        )
        .await;
        assert!(
            search_status != StatusCode::UNAUTHORIZED
                && search_status != StatusCode::FORBIDDEN
                && search_status != StatusCode::NOT_FOUND,
            "authorized bot search must pass authz, got {search_status}: {search_body}"
        );

        // 2. Uniform 404 (status + exact body identical) between out-of-scope existing secret
        //    resource and completely non-existent resource across all 8 scoped routes!
        let missing_id = Uuid::new_v4().to_string();
        let pairs = [
            (
                "/api/v1/traces/targets/resolve?path=/project/secret".to_string(),
                "/api/v1/traces/targets/resolve?path=/project/does-not-exist".to_string(),
            ),
            (
                format!("/api/v1/traces/targets/{}/streams", target_secret.id),
                format!("/api/v1/traces/targets/{missing_id}/streams"),
            ),
            (
                format!("/api/v1/traces/streams/{stream_secret}/sessions"),
                format!("/api/v1/traces/streams/{missing_id}/sessions"),
            ),
            (
                format!("/api/v1/traces/streams/{stream_secret}/sessions/{session_key_secret}"),
                format!("/api/v1/traces/streams/{missing_id}/sessions/{session_key_secret}"),
            ),
            (
                format!(
                    "/api/v1/traces/streams/{stream_secret}/sessions/{session_id_secret}/checkpoints"
                ),
                format!(
                    "/api/v1/traces/streams/{missing_id}/sessions/{session_id_secret}/checkpoints"
                ),
            ),
            (
                format!(
                    "/api/v1/traces/streams/{stream_secret}/sessions/{session_id_secret}/checkpoints/{cp_secret}"
                ),
                format!(
                    "/api/v1/traces/streams/{missing_id}/sessions/{session_id_secret}/checkpoints/{cp_secret}"
                ),
            ),
            (
                format!(
                    "/api/v1/traces/streams/{stream_secret}/sessions/{session_id_secret}/checkpoints/{cp_secret}/transcript"
                ),
                format!(
                    "/api/v1/traces/streams/{missing_id}/sessions/{session_id_secret}/checkpoints/{cp_secret}/transcript"
                ),
            ),
            (
                format!("/api/v1/traces/streams/{stream_secret}/search?q=secret"),
                format!("/api/v1/traces/streams/{missing_id}/search?q=secret"),
            ),
        ];
        for (denied_uri, missing_uri) in pairs {
            let (s_denied, b_denied) = send_bot(denied_uri.clone(), bot_jwt.clone()).await;
            let (s_missing, b_missing) = send_bot(missing_uri.clone(), bot_jwt.clone()).await;
            assert_eq!(s_denied, StatusCode::NOT_FOUND, "denied {denied_uri}");
            assert_eq!(s_missing, StatusCode::NOT_FOUND, "missing {missing_uri}");
            assert_eq!(
                b_denied, b_missing,
                "404 body MUST be byte-for-byte identical between {denied_uri} and {missing_uri}"
            );
        }

        // 3. Missing traces:read scope returns 403 Forbidden from outer bot_assertion_guard.
        let wrong_scope_jwt = sign_bot_jwt(&["code:read"], &["/project/app"], "app-reader");
        for uri in [
            "/api/v1/traces/capabilities".to_string(),
            "/api/v1/traces/targets/resolve?path=/project/app".to_string(),
        ] {
            let (status, _) = send_bot(uri.clone(), wrong_scope_jwt.clone()).await;
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "missing traces:read scope must return 403 on {uri}"
            );
        }

        // 4. Existing static push token (PAT) path keeps 100% zero regression.
        let (pat_status, _) = get(
            app.clone(),
            "/api/v1/traces/targets/resolve?path=/project/app",
            Some("wide-secret"),
        )
        .await;
        assert_eq!(pat_status, StatusCode::OK);
    }

    /// Shipped read visibility: only `enabled` and `server_id` are set under
    /// `[traces]`. Cedar enforces, `/project/app` is private, and the web user
    /// has neither a binding nor any role.
    struct PublicApp {
        app: axum::Router,
        storage: Storage,
        sessions: CountingSessionStore,
        target_id: String,
        stream_id: String,
        stream_secret: String,
        session_id: String,
        session_key: String,
        checkpoint_id: String,
        _dir: tempfile::TempDir,
    }

    impl PublicApp {
        async fn new() -> Self {
            let dir = tempfile::tempdir().expect("dir");
            let mut config = isolated_config(dir.path().join("config"));
            config.traces.enabled = true;
            config.traces.server_id = Some(SERVER_ID.to_owned());
            config.cedar.enforcement = "enforce".to_owned();
            config.bot_auth.enabled = true;
            config.bot_auth.kid = Some("k1".to_owned());
            config.bot_auth.hmac_secret = Some(crate::config::secret::SecretString::new(
                BOT_SECRET.to_owned(),
            ));
            let storage = test_storage_with_config(dir.path(), config).await;
            seed_bot_acl(&storage);

            let db = storage.mono_storage().get_connection().clone();
            let target = crate::jupiter::storage::trace_target_storage::insert_active(
                &db,
                "native",
                "/project/app",
                None,
            )
            .await
            .expect("target");
            let owner_id = Uuid::new_v4().to_string();
            crate::callisto::trace_principal::ActiveModel {
                id: Set(owner_id.clone()),
                created_at: Set(chrono::Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .expect("principal");
            let (stream_id, session_id, session_key, checkpoint_id) =
                seed_stream_data(&storage, &owner_id, &target.id, "sess-1", "public trace").await;

            let secret = crate::jupiter::storage::trace_target_storage::insert_active(
                &db,
                "native",
                "/project/secret",
                None,
            )
            .await
            .expect("secret target");
            let (stream_secret, ..) = seed_stream_data(
                &storage,
                &owner_id,
                &secret.id,
                "sess-secret",
                "secret trace",
            )
            .await;

            let sessions = CountingSessionStore::new(vec![Ok(Some(LoginUser {
                website_user_id: "web-unbound".to_owned(),
                username: "web-unbound".to_owned(),
                ..LoginUser::default()
            }))]);
            let state = MonoApiServiceState {
                entity_store: storage.entity_store.clone(),
                storage: storage.clone(),
                session_store: BrowserSessionStore::Counting(sessions.clone()),
                git_object_cache: Arc::new(GitObjectCache {
                    connection: test_redis_manager().await,
                    prefix: String::new(),
                }),
                listen_addr: "127.0.0.1:0".to_owned(),
            };
            Self {
                app: routers().with_state(state).into(),
                storage,
                sessions,
                target_id: target.id,
                stream_id,
                stream_secret,
                session_id,
                session_key,
                checkpoint_id,
                _dir: dir,
            }
        }

        fn stream_uri(&self, suffix: &str) -> String {
            format!("/traces/streams/{}{suffix}", self.stream_id)
        }

        fn checkpoint_uri(&self, suffix: &str) -> String {
            self.stream_uri(&format!(
                "/sessions/{}/checkpoints/{}{suffix}",
                self.session_id, self.checkpoint_id
            ))
        }

        fn secret_uris(&self) -> [String; 2] {
            [
                "/traces/targets/resolve?path=/project/secret".to_owned(),
                format!("/traces/streams/{}/sessions", self.stream_secret),
            ]
        }

        fn search_uri(&self) -> String {
            self.stream_uri("/search?q=public")
        }

        /// Every read route except search.
        fn read_uris(&self) -> Vec<String> {
            vec![
                "/traces/capabilities".to_owned(),
                "/traces/targets/resolve?path=/project/app".to_owned(),
                format!("/traces/targets/{}/streams", self.target_id),
                self.stream_uri("/sessions"),
                self.stream_uri(&format!("/sessions/{}", self.session_key)),
                self.stream_uri(&format!("/sessions/{}/checkpoints", self.session_id)),
                self.checkpoint_uri(""),
                self.checkpoint_uri("/transcript"),
                self.checkpoint_uri("/thinking"),
            ]
        }

        async fn send(&self, uri: &str, header: Option<(&str, &str)>) -> (StatusCode, String) {
            let mut request = Request::get(uri);
            if let Some((name, value)) = header {
                request = request.header(name, value);
            }
            send(self.app.clone(), request.body(Body::empty()).unwrap()).await
        }

        /// The fixture has no trigram index, so an admitted search is 503.
        async fn assert_all_readable(&self, header: Option<(&str, &str)>) {
            for uri in self.read_uris().into_iter().chain(self.secret_uris()) {
                let (status, body) = self.send(&uri, header).await;
                assert_eq!(status, StatusCode::OK, "{header:?} {uri}: {body}");
                if uri.ends_with("/transcript") {
                    assert!(body.contains("public trace"), "{body}");
                }
            }
            let (status, body) = self.send(&self.search_uri(), header).await;
            assert_eq!(
                status,
                StatusCode::SERVICE_UNAVAILABLE,
                "{header:?}: {body}"
            );
            assert!(body.contains("search_unavailable"), "{body}");
        }

        fn reload_public_read(&self, public_read: bool) {
            let mut config = self.storage.config().as_ref().clone();
            config.traces.public_read = public_read;
            let report = self.storage.config_handle().reload(config).expect("reload");
            assert_eq!(report.applied_fields, vec!["traces.public_read"]);
            assert!(!report.requires_restart(), "{report:?}");
        }
    }

    async fn send(app: axum::Router, request: Request<Body>) -> (StatusCode, String) {
        let response = app.oneshot(request).await.expect("response");
        let status = response.status();
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("body");
        (status, String::from_utf8(bytes.to_vec()).expect("utf8"))
    }

    const WEB_COOKIE: (&str, &str) = ("cookie", "better-auth.session_token=synthetic");

    #[tokio::test]
    async fn public_read_default_serves_every_route_without_credentials() {
        let f = PublicApp::new().await;
        f.assert_all_readable(None).await;
        f.assert_all_readable(Some(("authorization", "Bearer unknown-token")))
            .await;
        let db = f.storage.mono_storage().get_connection().clone();
        let bindings = crate::callisto::trace_credential_binding::Entity::find()
            .all(&db)
            .await
            .unwrap();
        assert!(bindings.is_empty(), "{bindings:?}");

        let request = Request::post("/traces/capabilities")
            .body(Body::empty())
            .unwrap();
        let (status, _) = send(f.app.clone(), request).await;
        assert_eq!(status, StatusCode::METHOD_NOT_ALLOWED);
    }

    #[tokio::test]
    async fn public_read_serves_unbound_web_cookie_until_reload_restores_strict_auth() {
        let f = PublicApp::new().await;
        f.assert_all_readable(Some(WEB_COOKIE)).await;
        assert_eq!(f.sessions.call_count(), 0, "no session lookup is needed");
        f.storage
            .entity_store
            .swap("{")
            .expect_err("invalid snapshot marks the store dirty");
        assert!(f.storage.entity_store.is_dirty());
        f.assert_all_readable(Some(WEB_COOKIE)).await;

        // The same requests are refused once an operator turns the switch off.
        f.reload_public_read(false);
        let mut uris = f.read_uris();
        uris.push(f.search_uri());
        for uri in &uris {
            let (status, body) = f.send(uri, None).await;
            assert_eq!(status, StatusCode::UNAUTHORIZED, "{uri}: {body}");
            let (status, body) = f.send(uri, Some(WEB_COOKIE)).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{uri}: {body}");
        }
        assert_eq!(f.sessions.call_count(), uris.len());

        f.reload_public_read(true);
        f.assert_all_readable(None).await;
    }

    #[tokio::test]
    async fn public_read_keeps_missing_404_and_invalid_400() {
        let f = PublicApp::new().await;
        let missing = Uuid::new_v4().to_string();
        let scoped = |stream: &str, session: &str, checkpoint: &str| {
            let base = format!("/traces/streams/{stream}/sessions/{session}/checkpoints");
            vec![
                format!("{base}/{checkpoint}"),
                format!("{base}/{checkpoint}/transcript"),
                format!("{base}/{checkpoint}/thinking"),
            ]
        };
        let mut not_found = vec![
            "/traces/targets/resolve?path=/project/missing".to_owned(),
            format!("/traces/targets/{missing}/streams"),
            format!("/traces/streams/{missing}/sessions"),
            format!("/traces/streams/{missing}/sessions/{}", f.session_key),
            format!(
                "/traces/streams/{missing}/sessions/{}/checkpoints",
                f.session_id
            ),
            format!("/traces/streams/{missing}/search?q=public"),
            f.stream_uri("/sessions/missing"),
            f.stream_uri(&format!("/sessions/{missing}/checkpoints")),
        ];
        not_found.extend(scoped(&missing, &f.session_id, &f.checkpoint_id));
        not_found.extend(scoped(&f.stream_id, &missing, &f.checkpoint_id));
        not_found.extend(scoped(&f.stream_id, &f.session_id, &missing));
        for uri in &not_found {
            let (status, body) = f.send(uri, None).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{uri}: {body}");
        }

        let streams = format!("/traces/targets/{}/streams", f.target_id);
        let checkpoints = f.stream_uri(&format!("/sessions/{}/checkpoints", f.session_id));
        for (uri, code) in [
            ("/traces/capabilities?x=1".to_owned(), "invalid_parameter"),
            ("/traces/targets/resolve".to_owned(), "invalid_parameter"),
            (
                "/traces/targets/resolve?path=/project/../app".to_owned(),
                "invalid_parameter",
            ),
            (format!("{streams}?limit=0"), "invalid_parameter"),
            (format!("{streams}?cursor=bad"), "invalid_cursor"),
            (f.stream_uri("/sessions?other=value"), "invalid_parameter"),
            (f.stream_uri("/sessions?cursor=bad"), "invalid_cursor"),
            (
                f.stream_uri(&format!("/sessions/{}?x=1", f.session_key)),
                "invalid_parameter",
            ),
            (format!("{checkpoints}?limit=0"), "invalid_parameter"),
            (format!("{checkpoints}?cursor=bad"), "invalid_cursor"),
            (f.checkpoint_uri("?x=1"), "invalid_parameter"),
            (
                f.checkpoint_uri("/transcript?max_bytes=0"),
                "invalid_parameter",
            ),
            (f.checkpoint_uri("/transcript?cursor=bad"), "invalid_cursor"),
            (f.checkpoint_uri("/thinking?cursor=bad"), "invalid_cursor"),
            (f.stream_uri("/search?q="), "invalid_parameter"),
            (
                f.stream_uri("/search?q=public&limit=0"),
                "invalid_parameter",
            ),
        ] {
            let (status, body) = f.send(&uri, None).await;
            assert_eq!(status, StatusCode::BAD_REQUEST, "{uri}: {body}");
            assert!(body.contains(code), "{uri}: {body}");
        }

        // Deactivating the target hides it and everything below it.
        let db = f.storage.mono_storage().get_connection().clone();
        crate::jupiter::storage::trace_target_storage::deactivate_by_id(&db, &f.target_id)
            .await
            .expect("deactivate");
        let mut hidden = f.read_uris();
        hidden.retain(|uri| uri != "/traces/capabilities");
        hidden.push(f.search_uri());
        assert_eq!(hidden.len(), 9);
        for uri in &hidden {
            let (status, body) = f.send(uri, None).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{uri}: {body}");
            assert!(body.contains("unknown_scope"), "{uri}: {body}");
        }
    }

    #[tokio::test]
    async fn public_read_preserves_delegated_bot_scope_and_target_checks() {
        use std::collections::HashSet;

        use crate::contract::policy::{
            ActionEnum,
            guard::bot_assertion::{BOT_ASSERTION_HEADER, BotScope, bot_assertion_guard},
            scope::{CanonicalPathPrefix, RequestScope},
        };

        let f = PublicApp::new().await;
        let mut uris = f.read_uris();
        uris.push(f.search_uri());

        // The outer guard refuses the assertion before any handler runs.
        let guarded = axum::Router::new().nest("/api/v1", f.app.clone()).layer(
            axum::middleware::from_fn_with_state(f.storage.clone(), bot_assertion_guard),
        );
        let guarded_get = |uri: &str, scopes: &[&str]| {
            let request = Request::get(format!("/api/v1{uri}"))
                .header(
                    BOT_ASSERTION_HEADER,
                    sign_bot_jwt(scopes, &["/project/app"], "app-reader"),
                )
                .body(Body::empty())
                .unwrap();
            send(guarded.clone(), request)
        };
        for uri in &uris {
            let (status, body) = guarded_get(uri, &["code:read"]).await;
            assert_eq!(status, StatusCode::FORBIDDEN, "{uri}: {body}");
        }

        // The handlers refuse it on their own as well.
        let prefixes = vec![CanonicalPathPrefix::new("/project/app").expect("prefix")];
        let mut bot = DelegatedBotContext {
            jti: "jti-public".to_owned(),
            bot_id: "bot-public".to_owned(),
            bot_slug: "trace-reader".to_owned(),
            delegator_username: "app-reader".to_owned(),
            grant_id: "grant-public".to_owned(),
            scopes: HashSet::from([BotScope::CodeRead]),
            path_prefixes: prefixes.clone(),
            request_scope: RequestScope::restricted(
                HashSet::from([ActionEnum::ViewRepo]),
                prefixes,
            ),
            iat: 1_796_400_000,
            exp: 1_796_400_060,
            kid: "k1".to_owned(),
        };
        let direct_get = |uri: &str, bot: &DelegatedBotContext| {
            let request = Request::get(uri)
                .extension(bot.clone())
                .body(Body::empty())
                .unwrap();
            send(f.app.clone(), request)
        };
        for uri in &uris {
            let (status, body) = direct_get(uri, &bot).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{uri}: {body}");
            assert!(body.contains("unknown_scope"), "{uri}: {body}");
        }
        bot.scopes = HashSet::from([BotScope::TracesRead]);
        for uri in f.read_uris() {
            // The guard allowlist excludes thinking, even for scoped bots.
            let expected = if uri.ends_with("/thinking") {
                StatusCode::FORBIDDEN
            } else {
                StatusCode::OK
            };
            let (status, body) = guarded_get(&uri, &["traces:read"]).await;
            assert_eq!(status, expected, "{uri}: {body}");
            let (status, body) = direct_get(&uri, &bot).await;
            assert_eq!(status, StatusCode::OK, "{uri}: {body}");
        }

        let missing = "/traces/targets/resolve?path=/project/missing";
        let expected = direct_get(missing, &bot).await;
        assert_eq!(expected.0, StatusCode::NOT_FOUND);
        assert!(expected.1.contains("unknown_scope"));
        assert_eq!(guarded_get(missing, &["traces:read"]).await, expected);
        for uri in f.secret_uris() {
            assert_eq!(guarded_get(&uri, &["traces:read"]).await, expected, "{uri}");
            assert_eq!(direct_get(&uri, &bot).await, expected, "{uri}");
        }
    }
}
