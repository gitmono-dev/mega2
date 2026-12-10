use anyhow::{Result, anyhow};
use axum::{
    Extension, Json,
    body::Body,
    extract::{Path, Query, State},
    response::{IntoResponse, Response},
    routing::get,
};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState,
        api_doc::SYSTEM_COMMON,
        oauth::MaybeWriteActor,
        router::{
            admin_router, artifacts_router, buck_router, cedar_admin_router, cl_router,
            commit_router, gpg_router, import_repo_router, merge_queue_router, preview_router,
            push_queue_router, repo_router, tag_router, traces_router, user_router, view_router,
            webhook_router,
        },
    },
    ceres::{api_service::ApiHandler, model::git::TreeQuery},
    common::errors::{ApiError, MegaError},
    config::PushPolicy,
    contract::policy::guard::bot_assertion::DelegatedBotContext,
};

/// Register the read-only traces API. Both trunk and review call this; the
/// routes stay absent unless `[traces].enabled` is true.
pub fn merge_traces(
    router: OpenApiRouter<MonoApiServiceState>,
    enabled: bool,
) -> OpenApiRouter<MonoApiServiceState> {
    if enabled {
        router.merge(traces_router::routers())
    } else {
        router
    }
}

/// Register the narrow `/user/token*` CRUD routes in storage-only OCI processes
/// when `oci.enabled`, `oci.accept_user_tokens`, and a non-empty website
/// session base URL all hold (ADR-OCR-03).
pub(crate) fn merge_oci_user_tokens(
    router: OpenApiRouter<MonoApiServiceState>,
    enabled: bool,
) -> OpenApiRouter<MonoApiServiceState> {
    if enabled {
        router.merge(user_router::token_routers())
    } else {
        router
    }
}

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    review_routers(true)
}

pub(crate) fn review_routers(include_artifacts: bool) -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(life_cycle_check))
        .route("/file/blob/{object_id}", get(get_blob_file))
        .route("/file/tree", get(get_tree_file))
        .merge(preview_router::routers())
        .merge(cl_router::routers())
        .merge(gpg_router::routers())
        .merge(user_router::routers())
        .merge(merge_queue_router::routers())
        .merge(push_queue_router::routers())
        .merge(commit_router::routers())
        .merge(tag_router::routers())
        .merge(repo_router::routers())
        .merge(buck_router::routers())
        .merge(admin_router::routers())
        .merge(cedar_admin_router::routers())
        .merge(artifacts_router::configured(include_artifacts))
        .merge(webhook_router::routers())
}

/// HTTP `/api/v1` surface keyed on [`PushPolicy`] (TP-18 / AW-03). Trunk is the
/// protocol subset without CL / issue / reviewer / OAuth user routers, but
/// **does** register the product writes (create-entry / delete-entry /
/// move-entry / edit/save) and, since plan-20260917 LB-04, the monorepo tag
/// routes (`tag_router`, writes gated by `git.push_auth`). Review keeps the
/// full OAuth web surface.
pub fn routers_for(policy: PushPolicy) -> OpenApiRouter<MonoApiServiceState> {
    match policy {
        PushPolicy::Trunk => storage_only_routers(),
        PushPolicy::Review => routers(),
    }
}

/// Git-adjacent surface for storage-only / trunk HTTP (no OAuth/CL/user
/// routers): read-only preview, the product writes, the tag routes,
/// (plan-20260921 AR-01) the artifacts protocol routes (writes gated by
/// `git.push_auth`), and (plan-20260923 FU-20) the ImportRepo cleanup route.
pub fn storage_only_routers() -> OpenApiRouter<MonoApiServiceState> {
    storage_only_routers_with(false)
}

/// Same as [`storage_only_routers`], optionally merging Agent Capture under
/// `/agent-capture` (public prefix `/api/v1` is applied by the outer nest).
pub fn storage_only_routers_with(
    include_agent_capture: bool,
) -> OpenApiRouter<MonoApiServiceState> {
    // The legacy Agent Capture HTTP surface has been retired.
    let _ = include_agent_capture;
    storage_only_routers_with_views(true, false)
}

pub(crate) fn storage_only_routers_with_views(
    include_artifacts: bool,
    include_views: bool,
) -> OpenApiRouter<MonoApiServiceState> {
    let router = OpenApiRouter::new()
        .routes(routes!(life_cycle_check))
        .route("/file/blob/{object_id}", get(get_blob_file))
        .route("/file/tree", get(get_tree_file))
        .merge(preview_router::readonly_routers())
        .merge(preview_router::write_routers())
        .merge(preview_router::storage_only_write_routers())
        .merge(import_repo_router::routers())
        .merge(tag_router::routers())
        .merge(artifacts_router::configured(include_artifacts));
    if include_views {
        router.merge(view_router::routers())
    } else {
        router
    }
}

/// Health Check
#[utoipa::path(
    get,
    path = "/status",
    responses(
        (status = 200, body = str, content_type = "text/plain")
    ),
    tag = SYSTEM_COMMON
)]
async fn life_cycle_check() -> Result<impl IntoResponse, ApiError> {
    Ok(Json("http ready"))
}

// Blob Objects Download
pub async fn get_blob_file(
    state: State<MonoApiServiceState>,
    Path(oid): Path<String>,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Response, ApiError> {
    preview_router::authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        "/",
    )?;
    let api_handler = state.monorepo();

    let result = api_handler.get_raw_blob_by_hash(&oid).await;
    let file_name = format!("inline; filename=\"{oid}\"");
    match result {
        Ok(data) => Ok(Response::builder()
            .header("Content-Type", "application/octet-stream")
            .header("Content-Disposition", file_name)
            .body(Body::from(data))
            .unwrap()),
        Err(e) => match e {
            MegaError::ObjStorageNotFound(_) => Err(ApiError::not_found(anyhow!("error={}", e))),
            _ => Err(ApiError::internal(anyhow!("error={}", e))),
        },
    }
}

// Tree Objects Download
pub async fn get_tree_file(
    state: State<MonoApiServiceState>,
    Query(query): Query<TreeQuery>,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Response, ApiError> {
    preview_router::authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        &query.path,
    )?;
    let data = state
        .api_handler(query.path.as_ref())
        .await?
        .get_binary_tree_by_path(std::path::Path::new(&query.path), query.oid)
        .await?;

    let file_name = format!("inline; filename=\"{}\"", "");
    Ok(Response::builder()
        .header("Content-Type", "application/octet-stream")
        .header("Content-Disposition", file_name)
        .body(Body::from(data))
        .unwrap())
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use axum::{
        body::Body,
        http::{Request, StatusCode},
    };
    use tower::ServiceExt;
    use utoipa_axum::router::OpenApiRouter;

    use super::*;
    use crate::{
        api::oauth::api_store::{BrowserSessionStore, CountingSessionStore},
        ceres::api_service::cache::GitObjectCache,
        contract::policy::entitystore::SharedEntityStore,
        jupiter::storage::Storage,
    };

    #[tokio::test]
    async fn bots_routes_are_404() {
        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "api-router-bots-404-test".to_string(),
            }),
            listen_addr: "http://127.0.0.1:0".to_string(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage: Storage::mock(),
        };

        let (router, _openapi) = OpenApiRouter::new()
            .nest("/api/v1", routers_for(PushPolicy::Review))
            .split_for_parts();
        let app = router.with_state(state);

        let response = app
            .oneshot(
                Request::builder()
                    .uri("/api/v1/bots/1/tokens")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(
            response.status(),
            StatusCode::NOT_FOUND,
            "review mode must no longer serve /api/v1/bots/* routes"
        );
    }

    #[tokio::test]
    async fn review_path_provision_returns_404() {
        let state = MonoApiServiceState {
            session_store: BrowserSessionStore::Counting(CountingSessionStore::new(vec![])),
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "api-router-path-provision-404-test".to_string(),
            }),
            listen_addr: "http://127.0.0.1:0".to_string(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage: Storage::mock(),
        };

        let (router, _openapi) = OpenApiRouter::new()
            .nest("/api/v1", routers_for(PushPolicy::Review))
            .split_for_parts();
        let app = router.with_state(state);

        let response = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/path/provision")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"path":"/org/project"}"#))
                    .expect("build POST /api/v1/path/provision request"),
            )
            .await
            .expect("review POST /api/v1/path/provision response");
        assert_eq!(
            response.status(),
            StatusCode::NOT_FOUND,
            "review mode must not serve storage-only POST /api/v1/path/provision"
        );
    }
}
