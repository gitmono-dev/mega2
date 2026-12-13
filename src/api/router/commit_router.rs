use std::path::PathBuf;

use axum::{
    Extension, Json,
    extract::{Path, State},
};
use serde::{Deserialize, Serialize};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState,
        api_common::group_permission::ensure_admin,
        api_doc::CODE_PREVIEW,
        oauth::{MaybeWriteActor, WriteActor, model::LoginUser},
        router::preview_router::authorize_bot_code_read,
    },
    ceres::model::{
        change_list::MuiTreeNode,
        commit::{
            CommitBindingResponse, CommitFilesChangedPage, CommitHistoryParams, CommitSummary,
            LandedChangeList,
        },
    },
    common::errors::ApiError,
    config::PushPolicy,
    contract::{
        api::common::{CommonPage, CommonResult, PageParams, Pagination},
        policy::guard::bot_assertion::DelegatedBotContext,
    },
};

#[derive(Debug, Deserialize, Serialize, utoipa::ToSchema)]
pub struct UpdateCommitBindingRequest {
    pub username: Option<String>,
    pub is_anonymous: bool,
}

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(update_commit_binding))
        .routes(routes!(list_commit_history))
        .routes(routes!(commit_mui_tree))
        .routes(routes!(commit_files_changed))
}
/// Update commit binding information
#[utoipa::path(
    put,
    path = "/commits/{sha}/binding",
    params(
        ("sha" = String, Path, description = "Git commit SHA hash")
    ),
    request_body = UpdateCommitBindingRequest,
    responses(
        (status = 200, description = "Update commit binding information successfully",
         body = CommonResult<CommitBindingResponse>, content_type = "application/json"),
        (status = 400, description = "Invalid request"),
        (status = 401, description = "Authentication required"),
        (status = 403, description = "Admin permission required"),
        (status = 404, description = "Commit not found"),
    ),
    tag = CODE_PREVIEW
)]
#[axum::debug_handler]
async fn update_commit_binding(
    WriteActor(user): WriteActor,
    State(state): State<MonoApiServiceState>,
    Path(sha): Path<String>,
    Json(request): Json<UpdateCommitBindingRequest>,
) -> Result<Json<CommonResult<CommitBindingResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;

    let commit_binding_storage = state.storage.commit_binding_storage();

    // Derive final username from request (ignore username when explicitly anonymous)
    let final_username = if request.is_anonymous {
        None
    } else {
        request.username.as_ref().and_then(|u| {
            let t = u.trim();
            if t.is_empty() || t.eq_ignore_ascii_case("anonymous") {
                None
            } else {
                Some(t.to_string())
            }
        })
    };

    // Update binding with simplified schema (no author_email)
    commit_binding_storage
        .upsert_binding(&sha, final_username.clone(), final_username.is_none())
        .await
        .map_err(|e| ApiError::from(anyhow::anyhow!("Failed to update binding: {}", e)))?;

    Ok(Json(CommonResult::success(Some(CommitBindingResponse {
        username: final_username,
    }))))
}

/// List commit history with optional refs, path filter, author filter, and pagination.
#[utoipa::path(
    post,
    path = "/commits/history",
    request_body = PageParams<CommitHistoryParams>,
    responses(
        (status = 200, description = "Commit history",
            body = CommonResult<CommonPage<CommitSummary>>, content_type = "application/json"),
    ),
    tag = CODE_PREVIEW
)]
#[axum::debug_handler]
async fn list_commit_history(
    State(state): State<MonoApiServiceState>,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
    Json(req): Json<PageParams<CommitHistoryParams>>,
) -> Result<Json<CommonResult<CommonPage<CommitSummary>>>, ApiError> {
    // Build normalized absolute path from request input.
    let raw_path = if req.additional.path.is_empty() {
        PathBuf::from("/")
    } else {
        PathBuf::from(&req.additional.path)
    };
    let abs_path = if raw_path.has_root() {
        raw_path.clone()
    } else {
        PathBuf::from("/").join(raw_path)
    };

    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        abs_path.to_str().unwrap_or("/"),
    )?;

    // Determine repository selector separately from the filter path to avoid
    // treating a subdirectory as the repository root in import repos.
    // Try to resolve an import repo by looking up the repo model using the full path.
    let path_str = abs_path.to_str().ok_or_else(|| {
        ApiError::from(anyhow::anyhow!(
            "Path contains invalid UTF-8: {:?}",
            abs_path
        ))
    })?;

    let repo_selector = if let Ok(Some(model)) = state
        .storage
        .git_db_storage()
        .find_git_repo_like_path(path_str)
        .await
    {
        PathBuf::from(model.repo_path)
    } else {
        abs_path.clone()
    };

    // Create handler using the repository selector (repo root), not the subdirectory.
    let handler = state.api_handler(&repo_selector).await?;

    let refs_opt = if req.additional.refs.is_empty() {
        None
    } else {
        Some(req.additional.refs.as_str())
    };
    // Path filter: treat both empty string and "/" as root (None);
    // otherwise, use the absolute requested path as filter (Some(&abs_path)).
    let path_filter = if req.additional.path.is_empty() || req.additional.path == "/" {
        None
    } else {
        Some(&abs_path)
    };
    // Normalize author: treat empty/whitespace as None
    let author_opt = req
        .additional
        .author
        .as_deref()
        .map(|s| s.trim())
        .filter(|t| !t.is_empty());
    let (mut items, total) = handler
        .list_commit_history(refs_opt, path_filter, author_opt, req.pagination)
        .await?;
    if repo_selector == std::path::Path::new("/") && bot_ctx.is_none() {
        attach_change_lists(&state, actor.as_ref(), &mut items).await?;
    }
    Ok(Json(CommonResult::success(Some(CommonPage {
        items,
        total,
    }))))
}

async fn attach_change_lists(
    state: &MonoApiServiceState,
    actor: Option<&LoginUser>,
    items: &mut [CommitSummary],
) -> Result<(), ApiError> {
    if state.storage.config().monorepo.push_policy == PushPolicy::Trunk {
        return Ok(());
    }
    let shas: Vec<_> = items.iter().map(|item| item.sha.as_str()).collect();
    let mut cls = state.cl_stg().merged_by_landed_commits(&shas).await?;
    for item in items {
        if let Some(cl) = cls.remove(&item.sha)
            && authorize_bot_code_read(state, None, actor, &cl.path).is_ok()
        {
            item.change_list = Some(LandedChangeList {
                link: cl.link,
                title: cl.title,
                author: cl.username,
            });
        }
    }
    Ok(())
}

/// Get commit changed files tree (MUI format)
#[utoipa::path(
    get,
    path = "/commits/{sha}/mui-tree",
    params(
        ("sha" = String, Path, description = "Commit SHA"),
        ("path" = String, Query, description = "Repository/Subrepo selector (required)")
    ),
    responses(
        (status = 200, description = "Commit changed files tree",
            body = CommonResult<Vec<MuiTreeNode>>, content_type = "application/json"),
        (status = 404, description = "Commit not found"),
    ),
    tag = CODE_PREVIEW
)]
#[axum::debug_handler]
async fn commit_mui_tree(
    State(state): State<MonoApiServiceState>,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
    Path(sha): Path<String>,
    axum::extract::Query(q): axum::extract::Query<std::collections::HashMap<String, String>>,
) -> Result<Json<CommonResult<Vec<MuiTreeNode>>>, ApiError> {
    let selector = resolve_selector_path(&q)?;
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        selector.to_str().unwrap_or("/"),
    )?;
    let handler = state.api_handler(&selector).await?;
    let tree = handler.get_commit_mui_tree(&sha, &selector).await?;
    Ok(Json(CommonResult::success(Some(tree))))
}

/// Get paginated list of files changed in a commit, scoped by repository/subrepo selector
#[utoipa::path(
    post,
    path = "/commits/{sha}/files-changed",
    params(
        ("sha" = String, Path, description = "Commit SHA"),
        ("path" = String, Query, description = "Repository/Subrepo selector (required)")
    ),
    request_body = Pagination,
    responses(
        (status = 200, description = "Commit files changed page",
            body = CommonResult<CommitFilesChangedPage>, content_type = "application/json"),
        (status = 404, description = "Commit not found"),
    ),
    tag = CODE_PREVIEW
)]
#[axum::debug_handler]
async fn commit_files_changed(
    State(state): State<MonoApiServiceState>,
    bot_ctx: Option<Extension<DelegatedBotContext>>,
    MaybeWriteActor(actor): MaybeWriteActor,
    Path(sha): Path<String>,
    axum::extract::Query(q): axum::extract::Query<std::collections::HashMap<String, String>>,
    Json(pagination): Json<Pagination>,
) -> Result<Json<CommonResult<CommitFilesChangedPage>>, ApiError> {
    let selector = resolve_selector_path(&q)?;
    authorize_bot_code_read(
        &state,
        bot_ctx.as_ref().map(|Extension(c)| c),
        actor.as_ref(),
        selector.to_str().unwrap_or("/"),
    )?;
    let handler = state.api_handler(&selector).await?;
    let mut result = handler
        .get_commit_files_changed(&sha, &selector, pagination)
        .await?;
    if selector == std::path::Path::new("/") && bot_ctx.is_none() {
        attach_change_lists(
            &state,
            actor.as_ref(),
            std::slice::from_mut(&mut result.commit),
        )
        .await?;
    }
    Ok(Json(CommonResult::success(Some(result))))
}

fn resolve_selector_path(
    query: &std::collections::HashMap<String, String>,
) -> Result<PathBuf, ApiError> {
    let raw = query.get("path").cloned().ok_or_else(|| {
        ApiError::from(anyhow::anyhow!("Missing required query parameter 'path'"))
    })?;
    if raw.is_empty() {
        Ok(PathBuf::from("/"))
    } else {
        Ok(PathBuf::from(raw))
    }
}

#[cfg(test)]
mod tests {
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };

    use axum::{
        body::{Body, to_bytes},
        http::{Method, Request, StatusCode},
    };
    use sea_orm::{ActiveModelTrait, Set};
    use tower::ServiceExt;

    use super::routers;
    use crate::{
        api::{
            MonoApiServiceState,
            oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
        },
        callisto::access_token,
        ceres::api_service::cache::GitObjectCache,
        config::reload::ConfigHandle,
        contract::policy::entitystore::SharedEntityStore,
        jupiter::{
            storage::base_storage::StorageConnector, utils::id_generator::ensure_initialized,
        },
    };

    static REDIS_PREFIX_COUNTER: AtomicUsize = AtomicUsize::new(0);
    const TEST_SHA: &str = "0123456789abcdef0123456789abcdef01234567";

    fn login_user(name: &str) -> LoginUser {
        LoginUser {
            website_user_id: format!("website-{name}"),
            username: name.to_owned(),
            avatar_url: String::new(),
            email: format!("{name}@example.invalid"),
        }
    }

    async fn commit_test_state(
        admins: Vec<&str>,
        session_store: BrowserSessionStore,
    ) -> (tempfile::TempDir, MonoApiServiceState) {
        let temp = tempfile::tempdir().expect("tempdir");
        let mut storage = crate::jupiter::tests::test_storage(temp.path()).await;
        let mut config = (*storage.config()).clone();
        config.monorepo.admin = admins.into_iter().map(str::to_owned).collect();
        let config = Arc::new(config);
        storage.config_handle = ConfigHandle::from_arc(config.clone());
        storage.config = config;

        let git_service = crate::jupiter::service::git_service::GitService {
            obj_storage: crate::jupiter::storage::object_storage::mock_object_storage(),
        };
        storage.git_service = git_service.clone();
        storage.mono_service = crate::jupiter::service::mono_service::MonoService {
            mono_storage: storage.mono_storage(),
            git_service,
        };
        storage
            .mono_service
            .init_monorepo(&storage.config().monorepo)
            .await
            .expect("init_monorepo seeds /.mega_cedar.json");

        let redis_url =
            std::env::var("MEGA_REDIS__URL").unwrap_or_else(|_| "redis://127.0.0.1:16379".into());
        let prefix = format!(
            "brh15-test-{}-{}",
            std::process::id(),
            REDIS_PREFIX_COUNTER.fetch_add(1, Ordering::Relaxed)
        );
        let state = MonoApiServiceState {
            session_store,
            git_object_cache: Arc::new(GitObjectCache {
                connection: ::redis::aio::ConnectionManager::new_lazy_with_config(
                    ::redis::Client::open(redis_url).expect("open redis client"),
                    ::redis::aio::ConnectionManagerConfig::new(),
                )
                .expect("lazy connection manager"),
                prefix,
            }),
            listen_addr: "http://127.0.0.1:0".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
            storage,
        };
        (temp, state)
    }

    async fn seed_pat(state: &MonoApiServiceState, username: &str, token: &str) {
        ensure_initialized();
        let model = access_token::ActiveModel {
            id: Set(crate::common::utils::generate_id()),
            username: Set(username.to_owned()),
            token: Set(token.to_owned()),
            created_at: Set(chrono::Utc::now().naive_utc()),
            ..Default::default()
        };
        model
            .insert(state.storage.user_storage().get_connection())
            .await
            .expect("insert access_token");
    }

    fn put_binding_request(
        sha: &str,
        body: serde_json::Value,
        cookie: Option<&str>,
        bearer: Option<&str>,
    ) -> Request<Body> {
        let mut builder = Request::builder()
            .method(Method::PUT)
            .uri(format!("/commits/{sha}/binding"))
            .header("content-type", "application/json");
        if let Some(c) = cookie {
            builder = builder.header("cookie", c);
        }
        if let Some(tok) = bearer {
            builder = builder.header("authorization", format!("Bearer {tok}"));
        }
        builder
            .body(Body::from(body.to_string()))
            .expect("build PUT binding request")
    }

    #[tokio::test]
    async fn binding_rejects_anonymous() {
        let (_temp, state) = commit_test_state(vec!["alice"], BrowserSessionStore::Anonymous).await;
        let (router, _openapi) = routers().with_state(state).split_for_parts();

        let resp = router
            .clone()
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "mallory", "is_anonymous": false}),
                None,
                None,
            ))
            .await
            .expect("anonymous PUT binding response");
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

        let invalid_bearer_resp = router
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "mallory", "is_anonymous": false}),
                None,
                Some("bot_invalid_token"),
            ))
            .await
            .expect("invalid bearer PUT binding response");
        assert_eq!(invalid_bearer_resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn binding_rejects_non_admin() {
        // Non-admin via cookie session
        let (_temp1, state1) = commit_test_state(
            vec!["alice"],
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: login_user("bob"),
            }),
        )
        .await;
        let (router1, _) = routers().with_state(state1).split_for_parts();
        let resp1 = router1
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "bob", "is_anonymous": false}),
                Some("better-auth.session_token=bob"),
                None,
            ))
            .await
            .expect("non-admin cookie PUT binding response");
        assert_eq!(resp1.status(), StatusCode::FORBIDDEN);

        // Non-admin via Mono PAT
        let (_temp2, state2) =
            commit_test_state(vec!["alice"], BrowserSessionStore::Anonymous).await;
        seed_pat(&state2, "bob", "pat_brh15_non_admin").await;
        let (router2, _) = routers().with_state(state2).split_for_parts();
        let resp2 = router2
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "bob", "is_anonymous": false}),
                None,
                Some("pat_brh15_non_admin"),
            ))
            .await
            .expect("non-admin PAT PUT binding response");
        assert_eq!(resp2.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn binding_rejection_keeps_row() {
        let (_temp, state) = commit_test_state(vec!["alice"], BrowserSessionStore::Anonymous).await;
        seed_pat(&state, "bob", "pat_brh15_keep_row").await;
        state
            .storage
            .commit_binding_storage()
            .upsert_binding(TEST_SHA, Some("original-owner".to_owned()), false)
            .await
            .expect("seed original commit binding");

        let (router, _) = routers().with_state(state.clone()).split_for_parts();

        // Anonymous attempt (401)
        let anon_resp = router
            .clone()
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "attacker", "is_anonymous": false}),
                None,
                None,
            ))
            .await
            .expect("anonymous response");
        assert_eq!(anon_resp.status(), StatusCode::UNAUTHORIZED);

        // Non-admin attempt (403)
        let non_admin_resp = router
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "attacker", "is_anonymous": false}),
                None,
                Some("pat_brh15_keep_row"),
            ))
            .await
            .expect("non-admin response");
        assert_eq!(non_admin_resp.status(), StatusCode::FORBIDDEN);

        let row = state
            .storage
            .commit_binding_storage()
            .find_by_sha(TEST_SHA)
            .await
            .expect("query commit binding")
            .expect("original commit binding row must still exist");
        assert_eq!(row.matched_username.as_deref(), Some("original-owner"));
        assert!(!row.is_anonymous);
    }

    #[tokio::test]
    async fn binding_admin_updates() {
        // Admin via cookie session
        let (_temp, state) = commit_test_state(
            vec!["alice"],
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: login_user("alice"),
            }),
        )
        .await;
        state
            .storage
            .commit_binding_storage()
            .upsert_binding(TEST_SHA, Some("original-owner".to_owned()), false)
            .await
            .expect("seed initial binding");
        let (router, _) = routers().with_state(state.clone()).split_for_parts();

        let resp = router
            .clone()
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "rebound-user", "is_anonymous": false}),
                Some("better-auth.session_token=alice"),
                None,
            ))
            .await
            .expect("admin PUT binding response");
        assert_eq!(resp.status(), StatusCode::OK);
        let body = to_bytes(resp.into_body(), 1024 * 64)
            .await
            .expect("read response body");
        let json: serde_json::Value = serde_json::from_slice(&body).expect("parse JSON");
        assert_eq!(json["req_result"], true);
        assert_eq!(json["data"]["username"], "rebound-user");

        let row = state
            .storage
            .commit_binding_storage()
            .find_by_sha(TEST_SHA)
            .await
            .expect("query updated binding")
            .expect("updated binding row");
        assert_eq!(row.matched_username.as_deref(), Some("rebound-user"));
        assert!(!row.is_anonymous);

        // Admin via Mono PAT updating to explicit anonymous
        let (_temp2, state2) =
            commit_test_state(vec!["alice"], BrowserSessionStore::Anonymous).await;
        seed_pat(&state2, "alice", "pat_brh15_admin").await;
        let (router2, _) = routers().with_state(state2.clone()).split_for_parts();
        let resp2 = router2
            .oneshot(put_binding_request(
                TEST_SHA,
                serde_json::json!({"username": "ignored", "is_anonymous": true}),
                None,
                Some("pat_brh15_admin"),
            ))
            .await
            .expect("admin PAT PUT binding response");
        assert_eq!(resp2.status(), StatusCode::OK);
        let row2 = state2
            .storage
            .commit_binding_storage()
            .find_by_sha(TEST_SHA)
            .await
            .expect("query PAT updated binding")
            .expect("PAT updated binding row");
        assert_eq!(row2.matched_username, None);
        assert!(row2.is_anonymous);
    }

    #[tokio::test]
    async fn commit_binding_write_actor_cedar_tri_state() {
        use crate::api::api_common::group_permission::test_support::{
            admin_cedar_state, custom_root_admin_acl_json, with_session_user,
        };

        let acl = custom_root_admin_acl_json();
        let body = serde_json::json!({"username": "rebound-user", "is_anonymous": false});

        // off: legacy-admin succeeds 200; root-admin & sub-admin get 403.
        let (_t_off, state_off) = admin_cedar_state("off", Some("legacy-admin"), Some(&acl)).await;
        let (r_off, _) = routers().with_state(state_off.clone()).split_for_parts();
        assert_eq!(
            r_off
                .oneshot(put_binding_request(
                    TEST_SHA,
                    body.clone(),
                    Some("better-auth.session_token=legacy-admin"),
                    None,
                ))
                .await
                .expect("off legacy-admin")
                .status(),
            StatusCode::OK
        );
        for denied in ["root-admin", "sub-admin"] {
            let s = with_session_user(&state_off, Some(denied));
            let (r, _) = routers().with_state(s).split_for_parts();
            assert_eq!(
                r.oneshot(put_binding_request(
                    TEST_SHA,
                    body.clone(),
                    Some(&format!("better-auth.session_token={denied}")),
                    None,
                ))
                .await
                .expect("off denied")
                .status(),
                StatusCode::FORBIDDEN,
                "off: {denied}"
            );
        }

        // Shadow mode uses live root-admin authorization.
        let (_t_sh, state_sh) = admin_cedar_state("shadow", Some("legacy-admin"), Some(&acl)).await;
        let (r_sh, _) = routers().with_state(state_sh.clone()).split_for_parts();
        assert_eq!(
            r_sh.oneshot(put_binding_request(
                TEST_SHA,
                body.clone(),
                Some("better-auth.session_token=legacy-admin"),
                None,
            ))
            .await
            .expect("shadow legacy-admin")
            .status(),
            StatusCode::FORBIDDEN
        );
        let s_sh_denied = with_session_user(&state_sh, Some("root-admin"));
        let (r_sh_d, _) = routers().with_state(s_sh_denied).split_for_parts();
        assert_eq!(
            r_sh_d
                .oneshot(put_binding_request(
                    TEST_SHA,
                    body.clone(),
                    Some("better-auth.session_token=root-admin"),
                    None,
                ))
                .await
                .expect("shadow root-admin")
                .status(),
            StatusCode::OK
        );

        // enforce: root-admin (PAT) & trans-admin (cookie) succeed 200; legacy-admin / sub-admin / bob get 403.
        let (_t_enf, state_enf) = admin_cedar_state("enforce", None, Some(&acl)).await;
        seed_pat(&state_enf, "root-admin", "pat_cps07_commit_admin").await;
        let (r_pat, _) = routers().with_state(state_enf.clone()).split_for_parts();
        assert_eq!(
            r_pat
                .oneshot(put_binding_request(
                    TEST_SHA,
                    body.clone(),
                    None,
                    Some("pat_cps07_commit_admin"),
                ))
                .await
                .expect("enforce PAT root-admin")
                .status(),
            StatusCode::OK
        );

        let s_trans = with_session_user(&state_enf, Some("trans-admin"));
        let (r_trans, _) = routers().with_state(s_trans).split_for_parts();
        assert_eq!(
            r_trans
                .oneshot(put_binding_request(
                    TEST_SHA,
                    body.clone(),
                    Some("better-auth.session_token=trans-admin"),
                    None,
                ))
                .await
                .expect("enforce cookie trans-admin")
                .status(),
            StatusCode::OK
        );

        for denied in ["legacy-admin", "sub-admin", "bob"] {
            let s = with_session_user(&state_enf, Some(denied));
            let (r, _) = routers().with_state(s).split_for_parts();
            assert_eq!(
                r.oneshot(put_binding_request(
                    TEST_SHA,
                    body.clone(),
                    Some(&format!("better-auth.session_token={denied}")),
                    None,
                ))
                .await
                .expect("enforce denied")
                .status(),
                StatusCode::FORBIDDEN,
                "enforce: {denied}"
            );
        }
    }
}
