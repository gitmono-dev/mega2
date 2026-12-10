use axum::{
    Extension, Json,
    extract::{Path, State},
    http::StatusCode,
};
use serde_json::{Value, json};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState,
        api_doc::MERGE_QUEUE_TAG,
        oauth::{MaybeWriteActor, WriteActor},
        router::preview_router::authorize_bot_code_read,
    },
    callisto::sea_orm_active_enums::{PushQueueKindEnum, PushQueueStatusEnum},
    ceres::model::merge_queue::{
        AddToQueueRequest, AddToQueueResponse, QueueItem, QueueListResponse, QueueStats,
        QueueStatsResponse, QueueStatus, QueueStatusResponse,
    },
    common::errors::ApiError,
    contract::{
        api::common::CommonResult,
        policy::{
            ActionEnum,
            enforcement::Enforcement,
            guard::cedar_guard::{GuardResource, authorize_http_action},
            scope::RequestScope,
        },
    },
};

async fn authorize_merge_queue_cl(
    state: &MonoApiServiceState,
    username: &str,
    cl_link: &str,
    scope: Option<RequestScope>,
) -> Result<(), ApiError> {
    let resource = match state
        .storage
        .cl_storage()
        .get_cl(cl_link)
        .await
        .map_err(|e| ApiError::from(anyhow::Error::from(e)))?
    {
        Some(cl) => GuardResource::Path(cl.path),
        None => GuardResource::UnknownLink(cl_link.to_owned()),
    };
    let effective_scope = scope.unwrap_or(RequestScope::Unconstrained);
    authorize_http_action(
        state,
        "User",
        username,
        ActionEnum::ApproveChangeList,
        &resource,
        &effective_scope,
    )
}

fn retired_gone(feature: &str) -> ApiError {
    ApiError::with_status(
        StatusCode::GONE,
        anyhow::anyhow!(
            "{feature} is retired on MonoWriteQueue. Queue rows are not deleted (台账). Use POST /push-queue/cancel/{{id}} for a single Queued item."
        ),
    )
}

/// Creates the merge queue router with all endpoints
pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new().nest(
        "/merge-queue",
        OpenApiRouter::new()
            .routes(routes!(add_to_queue))
            .routes(routes!(remove_from_queue))
            .routes(routes!(get_queue_list))
            .routes(routes!(get_cl_queue_status))
            .routes(routes!(retry_queue_item))
            .routes(routes!(get_queue_stats))
            .routes(routes!(cancel_all_pending)),
    )
}

/// Adds a CL to the merge queue
#[utoipa::path(
    post,
    path = "/add",
    request_body = AddToQueueRequest,
    responses(
        (status = 200, body = CommonResult<AddToQueueResponse>, content_type = "application/json"),
        (status = 401, description = "Authentication required"),
        (status = 403, description = "Forbidden by path authorization")
    ),
    tag = MERGE_QUEUE_TAG
)]
async fn add_to_queue(
    WriteActor(requester): WriteActor,
    state: State<MonoApiServiceState>,
    scope: Option<Extension<RequestScope>>,
    Json(request): Json<AddToQueueRequest>,
) -> Result<Json<CommonResult<AddToQueueResponse>>, ApiError> {
    authorize_merge_queue_cl(
        &state,
        &requester.username,
        &request.cl_link,
        scope.map(|Extension(s)| s),
    )
    .await?;
    match state
        .monorepo()
        .add_to_merge_queue_as(request.cl_link.clone(), Some(requester.username))
        .await
    {
        Ok(position) => {
            let display_position = match state
                .storage
                .push_queue_service
                .storage()
                .list_merge_items_for_legacy_ui()
                .await
            {
                Ok(listed) => listed
                    .iter()
                    .position(|row| row.id == position)
                    .map(|idx| idx + 1),
                Err(e) => {
                    tracing::warn!(
                        "Failed to get display position after add for {}: {}",
                        request.cl_link,
                        e
                    );
                    None
                }
            };

            let response = AddToQueueResponse {
                success: true,
                position,
                display_position,
                message: "Merged".to_string(),
            };
            Ok(Json(CommonResult::success(Some(response))))
        }
        Err(e) => Ok(Json(CommonResult::failed(&e.to_string()))),
    }
}

/// Removes a CL from the merge queue
#[utoipa::path(
    delete,
    path = "/remove/{cl_link}",
    params(
        ("cl_link" = String, Path, description = "CL link to remove")
    ),
    responses(
        (status = 410, description = "Retired: rows are not deleted from MonoWriteQueue")
    ),
    tag = MERGE_QUEUE_TAG
)]
async fn remove_from_queue(
    _state: State<MonoApiServiceState>,
    Path(_cl_link): Path<String>,
) -> Result<Json<CommonResult<Value>>, ApiError> {
    Err(retired_gone("DELETE /merge-queue/remove"))
}

/// Gets the current merge queue list
#[utoipa::path(
    get,
    path = "/list",
    responses(
        (status = 200, body = CommonResult<QueueListResponse>, content_type = "application/json")
    ),
    tag = MERGE_QUEUE_TAG
)]
async fn get_queue_list(
    state: State<MonoApiServiceState>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<QueueListResponse>>, ApiError> {
    let rows = state
        .storage
        .push_queue_service
        .storage()
        .list_merge_items_for_legacy_ui()
        .await?;
    let enforcement = Enforcement::parse(&state.storage.config().cedar.enforcement)
        .unwrap_or(Enforcement::Enforce);
    let mut items = Vec::new();
    for row in &rows {
        if enforcement.builds() {
            let cl = state.cl_stg().get_cl(&row.operation_id).await?;
            let allowed = match cl {
                Some(cl) => authorize_bot_code_read(&state, None, actor.as_ref(), &cl.path).is_ok(),
                None => false,
            };
            if !allowed && enforcement == Enforcement::Enforce {
                continue;
            }
        }
        items.push(QueueItem::from_push_queue(row));
    }
    for (idx, item) in items.iter_mut().enumerate() {
        item.display_position = Some(idx + 1);
    }
    let total_count = items.len();
    Ok(Json(CommonResult::success(Some(QueueListResponse {
        items,
        total_count,
    }))))
}

/// Gets the status of a specific CL in the queue
#[utoipa::path(
    get,
    path = "/status/{cl_link}",
    params(
        ("cl_link" = String, Path, description = "CL link to check status")
    ),
    responses(
        (status = 200, body = CommonResult<QueueStatusResponse>, content_type = "application/json")
    ),
    tag = MERGE_QUEUE_TAG
)]
async fn get_cl_queue_status(
    state: State<MonoApiServiceState>,
    MaybeWriteActor(actor): MaybeWriteActor,
    Path(cl_link): Path<String>,
) -> Result<Json<CommonResult<QueueStatusResponse>>, ApiError> {
    let enforcement = Enforcement::parse(&state.storage.config().cedar.enforcement)
        .unwrap_or(Enforcement::Enforce);
    if enforcement.builds() {
        let cl = state.cl_stg().get_cl(&cl_link).await?;
        let path = cl.as_ref().map_or("/", |cl| cl.path.as_str());
        authorize_bot_code_read(&state, None, actor.as_ref(), path)?;
    }
    let rows = state
        .storage
        .push_queue_service
        .storage()
        .list_by_kind_and_operation(PushQueueKindEnum::Merge, &cl_link)
        .await?;
    let listed = if enforcement.builds() {
        Vec::new()
    } else {
        state
            .storage
            .push_queue_service
            .storage()
            .list_merge_items_for_legacy_ui()
            .await?
    };
    let item_opt = rows
        .first()
        .map(QueueItem::from_push_queue)
        .map(|mut item| {
            if let Some(idx) = listed.iter().position(|r| r.id == item.position) {
                item.display_position = Some(idx + 1);
            }
            item
        });
    let in_queue = item_opt
        .as_ref()
        .is_some_and(|i| matches!(i.status, QueueStatus::Waiting | QueueStatus::Merging));
    Ok(Json(CommonResult::success(Some(QueueStatusResponse {
        in_queue,
        item: item_opt,
    }))))
}

/// Retries a failed queue item
#[utoipa::path(
    post,
    path = "/retry/{cl_link}",
    params(
        ("cl_link" = String, Path, description = "The cl_link to retry")
    ),
    responses(
        (status = 200, description = "Successfully retried item", body = CommonResult<Value>),
        (status = 401, description = "Authentication required"),
        (status = 403, description = "Forbidden by path authorization"),
        (status = 404, description = "Item not found"),
        (status = 500, description = "Internal server error")
    ),
    tag = MERGE_QUEUE_TAG
)]
async fn retry_queue_item(
    WriteActor(requester): WriteActor,
    state: State<MonoApiServiceState>,
    scope: Option<Extension<RequestScope>>,
    Path(cl_link): Path<String>,
) -> Result<Json<CommonResult<Value>>, ApiError> {
    authorize_merge_queue_cl(
        &state,
        &requester.username,
        &cl_link,
        scope.map(|Extension(s)| s),
    )
    .await?;
    match state
        .monorepo()
        .retry_merge_queue_item_as(&cl_link, Some(requester.username))
        .await
    {
        Ok(success) => {
            let response = if success {
                json!({
                    "success": true,
                    "message": "Item retried"
                })
            } else {
                json!({
                    "success": false,
                    "message": "Item not found or cannot be retried"
                })
            };
            Ok(Json(CommonResult::success(Some(response))))
        }
        Err(e) => Ok(Json(CommonResult::failed(&e.to_string()))),
    }
}

/// Gets queue statistics
#[utoipa::path(
    get,
    path = "/stats",
    responses(
        (status = 200, body = CommonResult<QueueStatsResponse>, content_type = "application/json")
    ),
    tag = MERGE_QUEUE_TAG
)]
async fn get_queue_stats(
    state: State<MonoApiServiceState>,
    MaybeWriteActor(actor): MaybeWriteActor,
) -> Result<Json<CommonResult<QueueStatsResponse>>, ApiError> {
    authorize_bot_code_read(&state, None, actor.as_ref(), "/")?;
    let pq = &state.storage.push_queue_service;
    let waiting = pq
        .storage()
        .count_by_kind_and_status(PushQueueKindEnum::Merge, PushQueueStatusEnum::Queued)
        .await? as usize;
    let merging = pq
        .storage()
        .count_by_kind_and_status(PushQueueKindEnum::Merge, PushQueueStatusEnum::Running)
        .await? as usize;
    let merged = pq
        .storage()
        .count_by_kind_and_status(PushQueueKindEnum::Merge, PushQueueStatusEnum::Done)
        .await? as usize;
    let failed = pq
        .storage()
        .count_by_kind_and_status(PushQueueKindEnum::Merge, PushQueueStatusEnum::Failed)
        .await? as usize
        + pq.storage()
            .count_by_kind_and_status(PushQueueKindEnum::Merge, PushQueueStatusEnum::Cancelled)
            .await? as usize;
    let stats = QueueStats {
        total_items: waiting + merging + merged + failed,
        waiting_count: waiting,
        testing_count: 0,
        merging_count: merging,
        failed_count: failed,
        merged_count: merged,
    };
    Ok(Json(CommonResult::success(Some(QueueStatsResponse {
        stats,
    }))))
}

/// Cancels all pending queue items
#[utoipa::path(
    post,
    path = "/cancel-all",
    responses(
        (status = 410, description = "Retired: batch cancel is not supported")
    ),
    tag = MERGE_QUEUE_TAG
)]
async fn cancel_all_pending(
    _state: State<MonoApiServiceState>,
) -> Result<Json<CommonResult<Value>>, ApiError> {
    Err(retired_gone("POST /merge-queue/cancel-all"))
}

#[cfg(test)]
mod tests {
    use std::{str::FromStr, sync::Arc};

    use axum::{
        body::Body,
        http::{Request, StatusCode, header::CONTENT_TYPE},
    };
    use git_internal::{
        hash::ObjectHash,
        internal::object::{
            commit::Commit,
            tree::{Tree, TreeItem, TreeItemMode},
        },
    };
    use sea_orm::{ColumnTrait, ConnectionTrait, DbBackend, EntityTrait, QueryFilter, Statement};
    use tower::ServiceExt;
    use utoipa_axum::router::OpenApiRouter;

    use crate::{
        api::{
            MonoApiServiceState,
            oauth::{
                api_store::{BrowserSessionStore, CountingSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
        },
        callisto::{push_queue, sea_orm_active_enums::PushQueueKindEnum},
        ceres::api_service::cache::GitObjectCache,
        common::utils::MEGA_BRANCH_NAME,
        contract::policy::entitystore::SharedEntityStore,
        jupiter::storage::{Storage, base_storage::StorageConnector},
    };

    fn blob_item(name: &str, hex: &str) -> TreeItem {
        TreeItem::new(
            TreeItemMode::Blob,
            ObjectHash::from_str(hex).unwrap(),
            name.to_string(),
        )
    }

    async fn seed_mergeable_cl(storage: &Storage, link: &str) {
        let mono = storage.mono_storage();
        let old_tree = Tree::from_tree_items(vec![blob_item(
            ".gitkeep",
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )])
        .expect("old tree");
        let new_tree = Tree::from_tree_items(vec![blob_item(
            "queued.txt",
            "cccccccccccccccccccccccccccccccccccccccc",
        )])
        .expect("new tree");
        let old_commit = Commit::from_tree_id(old_tree.id, vec![], "base");
        let new_commit = Commit::from_tree_id(new_tree.id, vec![old_commit.id], "cl tip");
        mono.save_mega_trees(
            vec![old_tree.clone(), new_tree.clone()],
            old_commit.id,
            None,
        )
        .await
        .unwrap();
        mono.save_mega_commits(vec![old_commit.clone(), new_commit.clone()], None)
            .await
            .unwrap();
        mono.save_refs(
            crate::callisto::mega_refs::Model {
                id: 1,
                path: "/".to_string(),
                ref_name: MEGA_BRANCH_NAME.to_string(),
                ref_commit_hash: old_commit.id.to_string(),
                ref_tree_hash: old_tree.id.to_string(),
                created_at: chrono::Utc::now().naive_utc(),
                updated_at: chrono::Utc::now().naive_utc(),
                is_cl: false,
            },
            None,
        )
        .await
        .unwrap();
        mono.save_or_update_cl_ref(
            "/",
            &format!("refs/cl/{link}"),
            &new_commit.id.to_string(),
            &new_tree.id.to_string(),
        )
        .await
        .unwrap();
        storage
            .cl_storage()
            .new_cl_model(
                "/",
                link,
                "queue add",
                "main",
                &old_commit.id.to_string(),
                &new_commit.id.to_string(),
                "gate-tester",
            )
            .await
            .unwrap();
    }

    fn fixed_session(username: &str) -> BrowserSessionStore {
        BrowserSessionStore::Fixed(FixedUserSessionStore {
            user: LoginUser {
                username: username.to_string(),
                ..Default::default()
            },
        })
    }

    fn api_state(storage: Storage, session_store: BrowserSessionStore) -> MonoApiServiceState {
        MonoApiServiceState {
            session_store,
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open("redis://127.0.0.1:6379").expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix: "mw01-test".to_string(),
            }),
            listen_addr: "http://127.0.0.1:0".to_string(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        }
    }

    #[tokio::test]
    async fn queue_add_uses_push_queue_not_merge_queue_table() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_mergeable_cl(&storage, "MW01ADD").await;

        let (router, _api) = OpenApiRouter::new()
            .merge(super::routers())
            .split_for_parts();
        let response = router
            .with_state(api_state(storage.clone(), fixed_session("queue-requester")))
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/merge-queue/add")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(r#"{"cl_link":"MW01ADD"}"#))
                    .unwrap(),
            )
            .await
            .expect("router responds");
        assert_eq!(response.status(), StatusCode::OK);

        let pq_rows = push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(PushQueueKindEnum::Merge))
            .filter(push_queue::Column::OperationId.eq("MW01ADD"))
            .all(storage.cl_storage().get_connection())
            .await
            .expect("read push_queue");
        assert!(
            !pq_rows.is_empty(),
            "default config POST /merge-queue/add must write push_queue"
        );

        let stmt = Statement::from_string(
            DbBackend::Postgres,
            "SELECT to_regclass('merge_queue')::text AS table_name;".to_owned(),
        );
        let row = storage
            .cl_storage()
            .get_connection()
            .query_one_raw(stmt)
            .await
            .expect("query PostgreSQL catalog")
            .expect("PostgreSQL catalog query should return one row");
        let table_name: Option<String> = row
            .try_get("", "table_name")
            .expect("PostgreSQL catalog query should expose table_name");
        assert!(
            table_name.is_none(),
            "POST /merge-queue/add must not write merge_queue; the table is dropped"
        );
    }

    fn router(state: MonoApiServiceState) -> axum::Router {
        let (router, _api) = OpenApiRouter::new()
            .merge(super::routers())
            .split_for_parts();
        router.with_state(state)
    }

    async fn post_add(state: MonoApiServiceState, cl_link: &str) -> StatusCode {
        router(state)
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/merge-queue/add")
                    .header(CONTENT_TYPE, "application/json")
                    .body(Body::from(format!(r#"{{"cl_link":"{cl_link}"}}"#)))
                    .unwrap(),
            )
            .await
            .expect("router responds")
            .status()
    }

    async fn post_retry(state: MonoApiServiceState, cl_link: &str) -> StatusCode {
        router(state)
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri(format!("/merge-queue/retry/{cl_link}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .expect("router responds")
            .status()
    }

    async fn push_queue_merge_row(storage: &Storage, cl_link: &str) -> push_queue::Model {
        push_queue::Entity::find()
            .filter(push_queue::Column::Kind.eq(PushQueueKindEnum::Merge))
            .filter(push_queue::Column::OperationId.eq(cl_link))
            .one(storage.cl_storage().get_connection())
            .await
            .expect("read push_queue")
            .expect("merge row must exist")
    }

    #[tokio::test]
    async fn add_records_the_session_requester() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_mergeable_cl(&storage, "ADDREQ").await;

        let state = api_state(storage.clone(), fixed_session("queue-requester"));
        assert_eq!(post_add(state, "ADDREQ").await, StatusCode::OK);

        let row = push_queue_merge_row(&storage, "ADDREQ").await;
        assert_eq!(
            row.requester.as_deref(),
            Some("queue-requester"),
            "the enqueue must record the session subject on push_queue"
        );
    }

    #[tokio::test]
    async fn add_rejects_anonymous() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_mergeable_cl(&storage, "ANONADD").await;

        let session_store =
            BrowserSessionStore::Counting(CountingSessionStore::new(vec![Ok(None)]));
        let state = api_state(storage.clone(), session_store);
        assert_eq!(
            post_add(state, "ANONADD").await,
            StatusCode::UNAUTHORIZED,
            "anonymous POST /merge-queue/add must return 401"
        );

        let invalid_bearer_resp = router(api_state(storage, BrowserSessionStore::Anonymous))
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/merge-queue/add")
                    .header(CONTENT_TYPE, "application/json")
                    .header("authorization", "Bearer bot_invalid_token")
                    .body(Body::from(r#"{"cl_link":"ANONADD"}"#))
                    .unwrap(),
            )
            .await
            .expect("router responds");
        assert_eq!(invalid_bearer_resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn retry_rejects_anonymous() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_mergeable_cl(&storage, "ANONRETRY").await;

        let state = api_state(storage.clone(), BrowserSessionStore::Anonymous);
        assert_eq!(
            post_retry(state, "ANONRETRY").await,
            StatusCode::UNAUTHORIZED,
            "anonymous POST /merge-queue/retry/{{cl_link}} must return 401"
        );

        let invalid_bearer_resp = router(api_state(storage, BrowserSessionStore::Anonymous))
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/merge-queue/retry/ANONRETRY")
                    .header("authorization", "Bearer bot_invalid_token")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .expect("router responds");
        assert_eq!(invalid_bearer_resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn queue_rejection_keeps_rows() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_mergeable_cl(&storage, "KEEPROWS").await;

        let count_rows = || async {
            push_queue::Entity::find()
                .all(storage.cl_storage().get_connection())
                .await
                .expect("read push_queue")
                .len()
        };
        assert_eq!(count_rows().await, 0);

        let anon_state = api_state(storage.clone(), BrowserSessionStore::Anonymous);
        assert_eq!(
            post_add(anon_state.clone(), "KEEPROWS").await,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            post_retry(anon_state, "KEEPROWS").await,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            count_rows().await,
            0,
            "rejected anonymous add/retry must not insert any push_queue rows"
        );

        // Seed one authenticated row, then confirm an anonymous retry keeps row count & requester unchanged.
        let authed_state = api_state(storage.clone(), fixed_session("queue-requester"));
        assert_eq!(post_add(authed_state, "KEEPROWS").await, StatusCode::OK);
        let count_after_seed = count_rows().await;
        assert!(count_after_seed >= 1);

        let anon_retry_state = api_state(storage.clone(), BrowserSessionStore::Anonymous);
        assert_eq!(
            post_retry(anon_retry_state, "KEEPROWS").await,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            count_rows().await,
            count_after_seed,
            "rejected anonymous retry must not alter push_queue row count"
        );
        let row = push_queue_merge_row(&storage, "KEEPROWS").await;
        assert_eq!(row.requester.as_deref(), Some("queue-requester"));
    }

    #[tokio::test]
    async fn retry_records_the_session_requester() {
        let temp = tempfile::tempdir().expect("temp dir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        seed_mergeable_cl(&storage, "RETRYREQ").await;

        let state = api_state(storage.clone(), fixed_session("retry-requester"));
        assert_eq!(post_retry(state, "RETRYREQ").await, StatusCode::OK);

        let row = push_queue_merge_row(&storage, "RETRYREQ").await;
        assert_eq!(
            row.requester.as_deref(),
            Some("retry-requester"),
            "the retry must record who asked for it on push_queue"
        );
    }

    // --- CPS-06: POST /merge-queue/add Cedar ApproveChangeList ---

    fn merge_queue_cedar_acl_json() -> String {
        serde_json::json!({
            "users": {
                "User::\"root-maint\"": { "euid": "User::\"root-maint\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "User::\"org-maint\"": { "euid": "User::\"org-maint\"", "parents": ["UserGroup::\"org-maintainers\""] },
                "User::\"proj-maint\"": { "euid": "User::\"proj-maint\"", "parents": ["UserGroup::\"proj-maintainers\""] },
                "User::\"other-maint\"": { "euid": "User::\"other-maint\"", "parents": ["UserGroup::\"other-maintainers\""] },
                "User::\"root-reader\"": { "euid": "User::\"root-reader\"", "parents": ["UserGroup::\"root-readers\""] }
            },
            "repos": {
                "Repository::\"/\"": {
                    "euid": "Repository::\"/\"",
                    "is_private": true,
                    "admins": "UserGroup::\"root-admins\"",
                    "maintainers": "UserGroup::\"root-maintainers\"",
                    "readers": "UserGroup::\"root-readers\"",
                    "parents": []
                },
                "Repository::\"/org\"": {
                    "euid": "Repository::\"/org\"",
                    "is_private": true,
                    "admins": "UserGroup::\"org-admins\"",
                    "maintainers": "UserGroup::\"org-maintainers\"",
                    "readers": "UserGroup::\"org-readers\"",
                    "parents": []
                },
                "Repository::\"/org/project\"": {
                    "euid": "Repository::\"/org/project\"",
                    "is_private": true,
                    "admins": "UserGroup::\"proj-admins\"",
                    "maintainers": "UserGroup::\"proj-maintainers\"",
                    "readers": "UserGroup::\"proj-readers\"",
                    "parents": []
                },
                "Repository::\"/org/other\"": {
                    "euid": "Repository::\"/org/other\"",
                    "is_private": true,
                    "admins": "UserGroup::\"other-admins\"",
                    "maintainers": "UserGroup::\"other-maintainers\"",
                    "readers": "UserGroup::\"other-readers\"",
                    "parents": []
                }
            },
            "user_groups": {
                "UserGroup::\"root-admins\"": { "euid": "UserGroup::\"root-admins\"", "parents": ["UserGroup::\"root-maintainers\""] },
                "UserGroup::\"root-maintainers\"": { "euid": "UserGroup::\"root-maintainers\"", "parents": ["UserGroup::\"root-readers\""] },
                "UserGroup::\"root-readers\"": { "euid": "UserGroup::\"root-readers\"", "parents": [] },
                "UserGroup::\"org-admins\"": { "euid": "UserGroup::\"org-admins\"", "parents": ["UserGroup::\"org-maintainers\""] },
                "UserGroup::\"org-maintainers\"": { "euid": "UserGroup::\"org-maintainers\"", "parents": ["UserGroup::\"org-readers\""] },
                "UserGroup::\"org-readers\"": { "euid": "UserGroup::\"org-readers\"", "parents": [] },
                "UserGroup::\"proj-admins\"": { "euid": "UserGroup::\"proj-admins\"", "parents": ["UserGroup::\"proj-maintainers\""] },
                "UserGroup::\"proj-maintainers\"": { "euid": "UserGroup::\"proj-maintainers\"", "parents": ["UserGroup::\"proj-readers\""] },
                "UserGroup::\"proj-readers\"": { "euid": "UserGroup::\"proj-readers\"", "parents": [] },
                "UserGroup::\"other-admins\"": { "euid": "UserGroup::\"other-admins\"", "parents": ["UserGroup::\"other-maintainers\""] },
                "UserGroup::\"other-maintainers\"": { "euid": "UserGroup::\"other-maintainers\"", "parents": ["UserGroup::\"other-readers\""] },
                "UserGroup::\"other-readers\"": { "euid": "UserGroup::\"other-readers\"", "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string()
    }

    async fn seed_mergeable_cl_at_path(storage: &Storage, path: &str, link: &str) {
        let mono = storage.mono_storage();
        let old_tree = Tree::from_tree_items(vec![blob_item(
            ".gitkeep",
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )])
        .expect("old tree");
        let new_tree = Tree::from_tree_items(vec![blob_item(
            "queued.txt",
            "cccccccccccccccccccccccccccccccccccccccc",
        )])
        .expect("new tree");
        let old_commit = Commit::from_tree_id(old_tree.id, vec![], "base");
        let new_commit = Commit::from_tree_id(new_tree.id, vec![old_commit.id], "cl tip");
        mono.save_mega_trees(
            vec![old_tree.clone(), new_tree.clone()],
            old_commit.id,
            None,
        )
        .await
        .unwrap();
        mono.save_mega_commits(vec![old_commit.clone(), new_commit.clone()], None)
            .await
            .unwrap();
        mono.save_refs(
            crate::callisto::mega_refs::Model {
                id: 1,
                path: path.to_string(),
                ref_name: MEGA_BRANCH_NAME.to_string(),
                ref_commit_hash: old_commit.id.to_string(),
                ref_tree_hash: old_tree.id.to_string(),
                created_at: chrono::Utc::now().naive_utc(),
                updated_at: chrono::Utc::now().naive_utc(),
                is_cl: false,
            },
            None,
        )
        .await
        .unwrap();
        mono.save_or_update_cl_ref(
            path,
            &format!("refs/cl/{link}"),
            &new_commit.id.to_string(),
            &new_tree.id.to_string(),
        )
        .await
        .unwrap();
        storage
            .cl_storage()
            .new_cl_model(
                path,
                link,
                "queue add",
                "main",
                &old_commit.id.to_string(),
                &new_commit.id.to_string(),
                "gate-tester",
            )
            .await
            .unwrap();
    }

    async fn cedar_merge_queue_state(
        enforcement: &str,
        username: Option<&str>,
    ) -> (tempfile::TempDir, Storage, MonoApiServiceState) {
        let temp = tempfile::tempdir().expect("temp dir");
        let mut config = crate::config::testing::isolated_config(temp.path().join("config"));
        config.cedar.enforcement = enforcement.to_owned();
        let storage = crate::jupiter::tests::test_storage_with_config(temp.path(), config).await;
        let session_store = match username {
            Some(name) => fixed_session(name),
            None => BrowserSessionStore::Anonymous,
        };
        let state = api_state(storage.clone(), session_store);
        state
            .entity_store
            .ensure(&merge_queue_cedar_acl_json())
            .expect("ensure merge queue ACL snapshot");
        (temp, storage, state)
    }

    async fn capture_merge_queue_warn_logs_async<F, Fut, T>(f: F) -> (T, String)
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = T>,
    {
        use std::sync::Mutex;

        #[derive(Clone, Default)]
        struct BufWriter(Arc<Mutex<Vec<u8>>>);
        impl std::io::Write for BufWriter {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                self.0.lock().expect("lock").extend_from_slice(buf);
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for BufWriter {
            type Writer = Self;
            fn make_writer(&'a self) -> Self::Writer {
                self.clone()
            }
        }

        let buf = Arc::new(Mutex::new(Vec::new()));
        let subscriber = tracing_subscriber::fmt()
            .with_max_level(tracing::Level::WARN)
            .with_ansi(false)
            .with_writer(BufWriter(buf.clone()))
            .finish();
        let _guard = tracing::subscriber::set_default(subscriber);
        tracing::callsite::rebuild_interest_cache();
        let out = f().await;
        let captured = String::from_utf8(buf.lock().expect("lock").clone()).expect("utf8 logs");
        (out, captured)
    }

    #[tokio::test]
    async fn add_unknown_cl_fail_closed() {
        let (_temp, _storage, state) = cedar_merge_queue_state("enforce", Some("root-maint")).await;
        assert_eq!(
            post_add(state, "UNKNOWNCL").await,
            StatusCode::FORBIDDEN,
            "unknown cl_link must fail closed with 403 under enforce"
        );
    }

    #[tokio::test]
    async fn add_enforce_unauthorized_403() {
        for username in ["root-reader", "other-maint"] {
            let (_temp, storage, state) = cedar_merge_queue_state("enforce", Some(username)).await;
            seed_mergeable_cl_at_path(&storage, "/org/project", "CPS06DENY").await;
            assert_eq!(
                post_add(state, "CPS06DENY").await,
                StatusCode::FORBIDDEN,
                "unauthorized principal {username} must receive 403 on POST /merge-queue/add"
            );
        }
    }

    #[tokio::test]
    async fn add_enforce_403_zero_queue_effect() {
        let (_temp, storage, state) = cedar_merge_queue_state("enforce", Some("root-reader")).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS06ZERO").await;
        assert_eq!(post_add(state, "CPS06ZERO").await, StatusCode::FORBIDDEN);
        let rows = push_queue::Entity::find()
            .all(storage.cl_storage().get_connection())
            .await
            .expect("read push_queue");
        assert!(
            rows.is_empty(),
            "403 rejection on POST /merge-queue/add must insert zero push_queue rows"
        );
    }

    #[tokio::test]
    async fn add_enforce_maintainer_allow() {
        for username in ["proj-maint", "org-maint", "root-maint"] {
            let (_temp, storage, state) = cedar_merge_queue_state("enforce", Some(username)).await;
            seed_mergeable_cl_at_path(&storage, "/org/project", "CPS06ALLOW").await;
            assert_eq!(
                post_add(state, "CPS06ALLOW").await,
                StatusCode::OK,
                "maintainer/ancestor {username} must be allowed on POST /merge-queue/add"
            );
            let row = push_queue_merge_row(&storage, "CPS06ALLOW").await;
            assert_eq!(row.requester.as_deref(), Some(username));
        }
    }

    #[tokio::test]
    async fn add_off_allows() {
        let (_temp, storage, state) = cedar_merge_queue_state("off", Some("root-reader")).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS06OFF").await;
        assert_eq!(post_add(state, "CPS06OFF").await, StatusCode::OK);
    }

    #[tokio::test]
    async fn add_shadow_reader_allows() {
        let (_temp, storage, state) = cedar_merge_queue_state("shadow", Some("root-reader")).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS06SHAD").await;
        let (status, logs) =
            capture_merge_queue_warn_logs_async(|| async { post_add(state, "CPS06SHAD").await })
                .await;
        assert_eq!(status, StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow POST /merge-queue/add for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn add_unauth_401() {
        let (_temp, storage, state) = cedar_merge_queue_state("enforce", None).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS06ANON").await;
        assert_eq!(post_add(state, "CPS06ANON").await, StatusCode::UNAUTHORIZED);
    }

    // --- CPS-25: POST /merge-queue/retry/{cl_link} Cedar ApproveChangeList ---

    #[tokio::test]
    async fn retry_unknown_cl_fail_closed() {
        let (_temp, _storage, state) = cedar_merge_queue_state("enforce", Some("root-maint")).await;
        assert_eq!(
            post_retry(state, "UNKNOWNRETRY").await,
            StatusCode::FORBIDDEN,
            "unknown cl_link must fail closed with 403 under enforce on retry"
        );
    }

    #[tokio::test]
    async fn retry_enforce_unauthorized_403() {
        for username in ["root-reader", "other-maint"] {
            let (_temp, storage, state) = cedar_merge_queue_state("enforce", Some(username)).await;
            seed_mergeable_cl_at_path(&storage, "/org/project", "CPS25DENY").await;
            assert_eq!(
                post_retry(state, "CPS25DENY").await,
                StatusCode::FORBIDDEN,
                "unauthorized principal {username} must receive 403 on POST /merge-queue/retry"
            );
        }
    }

    #[tokio::test]
    async fn retry_enforce_403_zero_queue_effect() {
        let (_temp, storage, maint_state) =
            cedar_merge_queue_state("enforce", Some("proj-maint")).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS25ZERO").await;
        assert_eq!(post_add(maint_state, "CPS25ZERO").await, StatusCode::OK);
        let rows_before = push_queue::Entity::find()
            .all(storage.cl_storage().get_connection())
            .await
            .expect("read push_queue")
            .len();

        let reader_state = api_state(storage.clone(), fixed_session("root-reader"));
        reader_state
            .entity_store
            .ensure(&merge_queue_cedar_acl_json())
            .expect("ensure merge queue ACL snapshot");
        assert_eq!(
            post_retry(reader_state, "CPS25ZERO").await,
            StatusCode::FORBIDDEN
        );

        let rows_after = push_queue::Entity::find()
            .all(storage.cl_storage().get_connection())
            .await
            .expect("read push_queue")
            .len();
        assert_eq!(
            rows_after, rows_before,
            "403 rejection on POST /merge-queue/retry must not change push_queue rows"
        );
        let row = push_queue_merge_row(&storage, "CPS25ZERO").await;
        assert_eq!(row.requester.as_deref(), Some("proj-maint"));
    }

    #[tokio::test]
    async fn retry_enforce_maintainer_allow() {
        for username in ["proj-maint", "org-maint", "root-maint"] {
            let (_temp, storage, state) = cedar_merge_queue_state("enforce", Some(username)).await;
            seed_mergeable_cl_at_path(&storage, "/org/project", "CPS25ALLOW").await;
            assert_eq!(
                post_retry(state, "CPS25ALLOW").await,
                StatusCode::OK,
                "maintainer/ancestor {username} must be allowed on POST /merge-queue/retry"
            );
            let row = push_queue_merge_row(&storage, "CPS25ALLOW").await;
            assert_eq!(row.requester.as_deref(), Some(username));
        }
    }

    #[tokio::test]
    async fn retry_off_allows() {
        let (_temp, storage, state) = cedar_merge_queue_state("off", Some("root-reader")).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS25OFF").await;
        assert_eq!(post_retry(state, "CPS25OFF").await, StatusCode::OK);
    }

    #[tokio::test]
    async fn retry_shadow_reader_allows() {
        let (_temp, storage, state) = cedar_merge_queue_state("shadow", Some("root-reader")).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS25SHAD").await;
        let (status, logs) =
            capture_merge_queue_warn_logs_async(|| async { post_retry(state, "CPS25SHAD").await })
                .await;
        assert_eq!(status, StatusCode::OK);
        assert!(
            logs.contains("authz_would_deny"),
            "shadow POST /merge-queue/retry for reader must emit authz_would_deny, got: {logs}"
        );
    }

    #[tokio::test]
    async fn retry_unauth_401() {
        let (_temp, storage, state) = cedar_merge_queue_state("enforce", None).await;
        seed_mergeable_cl_at_path(&storage, "/org/project", "CPS25ANON").await;
        assert_eq!(
            post_retry(state, "CPS25ANON").await,
            StatusCode::UNAUTHORIZED
        );
    }
}
