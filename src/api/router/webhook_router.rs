use axum::{
    Json,
    extract::{Path, Query, State},
};
use chrono::Utc;
use sea_orm::ActiveEnum;
use serde::{Deserialize, Serialize};
use utoipa::ToSchema;
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState, api_common::group_permission::ensure_admin, api_doc::WEBHOOK_TAG,
        oauth::WriteActor,
    },
    callisto::sea_orm_active_enums::WebhookEventTypeEnum,
    common::errors::ApiError,
    contract::api::common::{CommonPage, CommonResult, Pagination},
    jupiter::{
        service::webhook_service::{
            encrypt_webhook_secret, validate_webhook_target_url_with_config,
        },
        storage::webhook_storage::WebhookWithEventTypes,
        utils::id_generator,
    },
};

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(create_webhook))
        .routes(routes!(list_webhooks))
        .routes(routes!(delete_webhook))
}

#[derive(Debug, Deserialize, ToSchema)]
pub struct CreateWebhookRequest {
    pub target_url: String,
    pub secret: String,
    /// Event types: "cl.created", "cl.updated", "cl.merged", "cl.closed", "cl.reopened", "cl.comment.created", "*"
    pub event_types: Vec<String>,
    pub path_filter: Option<String>,
    pub active: Option<bool>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct WebhookResponse {
    pub id: i64,
    pub target_url: String,
    pub event_types: Vec<String>,
    pub path_filter: Option<String>,
    pub active: bool,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, Deserialize)]
pub struct ListWebhooksQuery {
    pub page: Option<u64>,
    pub per_page: Option<u64>,
}

impl From<WebhookWithEventTypes> for WebhookResponse {
    fn from(value: WebhookWithEventTypes) -> Self {
        let m = value.webhook;
        Self {
            id: m.id,
            target_url: m.target_url,
            event_types: value
                .event_types
                .into_iter()
                .map(|e| e.to_value())
                .collect(),
            path_filter: m.path_filter,
            active: m.active,
            created_at: m.created_at.to_string(),
            updated_at: m.updated_at.to_string(),
        }
    }
}

fn parse_event_types(raw: Vec<String>) -> Result<Vec<WebhookEventTypeEnum>, ApiError> {
    raw.into_iter()
        .map(|s| {
            WebhookEventTypeEnum::try_from_value(&s)
                .map_err(|_| ApiError::bad_request(anyhow::anyhow!("invalid event type: {s}")))
        })
        .collect()
}

/// Create a webhook
#[utoipa::path(
    post,
    path = "/webhooks",
    request_body = CreateWebhookRequest,
    responses(
        (status = 200, body = CommonResult<WebhookResponse>, content_type = "application/json"),
        (status = 401, description = "Authentication required"),
        (status = 403, description = "Admin access required")
    ),
    tag = WEBHOOK_TAG
)]
async fn create_webhook(
    state: State<MonoApiServiceState>,
    WriteActor(user): WriteActor,
    Json(payload): Json<CreateWebhookRequest>,
) -> Result<Json<CommonResult<WebhookResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    validate_webhook_target_url_with_config(
        &payload.target_url,
        &state.storage.config().webhook_delivery,
    )
    .map_err(ApiError::bad_request)?;
    if payload.secret.is_empty() {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "webhook secret cannot be empty"
        )));
    }
    let encrypted_secret = encrypt_webhook_secret(&payload.secret).map_err(ApiError::internal)?;
    let (model, event_types) = webhook_model(payload, encrypted_secret)?;
    let created = state
        .webhook_stg()
        .create_webhook(model, event_types)
        .await?;
    Ok(Json(CommonResult::success(Some(created.into()))))
}

fn webhook_model(
    payload: CreateWebhookRequest,
    encrypted_secret: String,
) -> Result<
    (
        crate::callisto::mega_webhook::Model,
        Vec<WebhookEventTypeEnum>,
    ),
    ApiError,
> {
    let event_types = parse_event_types(payload.event_types)?;

    let now = Utc::now().naive_utc();
    let model = crate::callisto::mega_webhook::Model {
        id: id_generator::next_id_fenced(),
        target_url: payload.target_url,
        secret: encrypted_secret,
        event_types: serde_json::to_string(&event_types).unwrap_or_else(|_| "[]".to_string()),
        path_filter: payload.path_filter,
        active: payload.active.unwrap_or(true),
        created_at: now,
        updated_at: now,
    };

    Ok((model, event_types))
}

/// List webhooks
#[utoipa::path(
    get,
    path = "/webhooks",
    params(
        ("page" = Option<u64>, Query, description = "Page number, starts from 1. Default: 1"),
        ("per_page" = Option<u64>, Query, description = "Items per page. Default: 20")
    ),
    responses(
        (status = 200, body = CommonResult<CommonPage<WebhookResponse>>, content_type = "application/json"),
        (status = 401, description = "Authentication required"),
        (status = 403, description = "Admin access required")
    ),
    tag = WEBHOOK_TAG
)]
async fn list_webhooks(
    state: State<MonoApiServiceState>,
    WriteActor(user): WriteActor,
    Query(query): Query<ListWebhooksQuery>,
) -> Result<Json<CommonResult<CommonPage<WebhookResponse>>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let pagination = build_webhook_pagination(query)?;
    let (webhooks, total) = state.webhook_stg().list_webhooks(pagination).await?;
    let items: Vec<WebhookResponse> = webhooks.into_iter().map(|w| w.into()).collect();
    Ok(Json(CommonResult::success(Some(CommonPage {
        total,
        items,
    }))))
}

/// Delete a webhook
#[utoipa::path(
    delete,
    params(("id", description = "Webhook ID")),
    path = "/webhooks/{id}",
    responses(
        (status = 200, body = CommonResult<String>, content_type = "application/json"),
        (status = 401, description = "Authentication required"),
        (status = 403, description = "Admin access required"),
        (status = 404, description = "Webhook not found")
    ),
    tag = WEBHOOK_TAG
)]
async fn delete_webhook(
    state: State<MonoApiServiceState>,
    WriteActor(user): WriteActor,
    Path(id): Path<i64>,
) -> Result<Json<CommonResult<String>>, ApiError> {
    ensure_admin(&state, &user).await?;
    state.webhook_stg().delete_webhook(id).await?;
    Ok(Json(CommonResult::success(None)))
}

fn build_webhook_pagination(query: ListWebhooksQuery) -> Result<Pagination, ApiError> {
    let mut pagination = Pagination::default();
    if let Some(page) = query.page {
        pagination.page = page;
    }
    if let Some(per_page) = query.per_page {
        pagination.per_page = per_page;
    }

    if pagination.page == 0 {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "page must be greater than or equal to 1"
        )));
    }
    if pagination.per_page == 0 {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "per_page must be greater than or equal to 1"
        )));
    }

    Ok(pagination)
}

#[cfg(test)]
mod tests {
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };

    use axum::{
        body::{Body, to_bytes},
        http::{
            Method, Request, StatusCode,
            header::{AUTHORIZATION, CONTENT_TYPE, COOKIE},
        },
    };
    use sea_orm::{ActiveModelTrait, EntityTrait, QueryOrder, Set};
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
        callisto::{access_token, mega_webhook, sea_orm_active_enums::WebhookEventTypeEnum},
        ceres::api_service::cache::GitObjectCache,
        config::{
            reload::ConfigHandle,
            testing::{EnvVarGuard, env_lock},
        },
        contract::policy::entitystore::SharedEntityStore,
        jupiter::{
            storage::base_storage::StorageConnector, utils::id_generator::ensure_initialized,
        },
    };

    static REDIS_PREFIX_COUNTER: AtomicUsize = AtomicUsize::new(0);

    #[test]
    fn k8s_readiness_next_id_fenced() {
        crate::common::utils::tests::assert_expired_id_refused(|| {
            let request = super::CreateWebhookRequest {
                target_url: "https://hooks.example.com/events".into(),
                secret: String::new(),
                event_types: vec!["cl.created".into()],
                path_filter: None,
                active: None,
            };
            super::webhook_model(request, String::new()).unwrap().0.id
        });
    }

    fn login_user(name: &str) -> LoginUser {
        LoginUser {
            website_user_id: format!("website-{name}"),
            username: name.to_owned(),
            avatar_url: String::new(),
            email: format!("{name}@example.invalid"),
        }
    }

    async fn webhook_test_state(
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
            "brh05-test-{}-{}",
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

    fn post_webhook_request(auth_header: Option<(&'static str, String)>) -> Request<Body> {
        let mut builder = Request::builder()
            .method(Method::POST)
            .uri("/webhooks")
            .header(CONTENT_TYPE, "application/json");
        if let Some((name, value)) = auth_header {
            builder = builder.header(name, value);
        }
        builder
            .body(Body::from(
                r#"{"target_url":"https://hooks.example.com/events","secret":"whsec-test","event_types":["cl.created"]}"#,
            ))
            .unwrap()
    }

    fn get_webhooks_request(auth_header: Option<(&'static str, String)>) -> Request<Body> {
        let mut builder = Request::builder().method(Method::GET).uri("/webhooks");
        if let Some((name, value)) = auth_header {
            builder = builder.header(name, value);
        }
        builder.body(Body::empty()).unwrap()
    }

    fn delete_webhook_request(
        id: i64,
        auth_header: Option<(&'static str, String)>,
    ) -> Request<Body> {
        let mut builder = Request::builder()
            .method(Method::DELETE)
            .uri(format!("/webhooks/{id}"));
        if let Some((name, value)) = auth_header {
            builder = builder.header(name, value);
        }
        builder.body(Body::empty()).unwrap()
    }

    async fn send(state: MonoApiServiceState, request: Request<Body>) -> (StatusCode, String) {
        let (router, _api) = routers().split_for_parts();
        let response = router
            .with_state(state)
            .oneshot(request)
            .await
            .expect("router responds");
        let status = response.status();
        let body = to_bytes(response.into_body(), usize::MAX)
            .await
            .expect("read body");
        (status, String::from_utf8_lossy(&body).to_string())
    }

    async fn insert_pat(state: &MonoApiServiceState, id: i64, username: &str, token: &str) {
        access_token::ActiveModel {
            id: Set(id),
            username: Set(username.to_owned()),
            token: Set(token.to_owned()),
            created_at: Set(chrono::Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(state.storage.user_storage().get_connection())
        .await
        .expect("insert PAT");
    }

    async fn seed_webhook_row(state: &MonoApiServiceState, id: i64) {
        let now = chrono::Utc::now().naive_utc();
        let model = mega_webhook::Model {
            id,
            target_url: "https://hooks.example.com/seeded".to_owned(),
            secret: "seeded-secret".to_owned(),
            event_types: r#"["cl.created"]"#.to_owned(),
            path_filter: None,
            active: true,
            created_at: now,
            updated_at: now,
        };
        state
            .webhook_stg()
            .create_webhook(model, vec![WebhookEventTypeEnum::ClCreated])
            .await
            .expect("seed mega_webhook row");
    }

    async fn webhook_snapshot(state: &MonoApiServiceState) -> Vec<(i64, String, bool)> {
        mega_webhook::Entity::find()
            .order_by_asc(mega_webhook::Column::Id)
            .all(state.webhook_stg().get_connection())
            .await
            .expect("query mega_webhook")
            .into_iter()
            .map(|m| (m.id, m.target_url, m.active))
            .collect()
    }

    #[tokio::test]
    async fn webhook_rejects_anonymous() {
        let (_temp, state) =
            webhook_test_state(vec!["brh05-admin"], BrowserSessionStore::Anonymous).await;

        let (post_status, _) = send(state.clone(), post_webhook_request(None)).await;
        let (get_status, _) = send(state.clone(), get_webhooks_request(None)).await;
        let (del_status, _) = send(state, delete_webhook_request(50500, None)).await;

        assert_eq!(post_status, StatusCode::UNAUTHORIZED);
        assert_eq!(get_status, StatusCode::UNAUTHORIZED);
        assert_eq!(del_status, StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn webhook_rejects_non_admin() {
        let (_temp, state) = webhook_test_state(
            vec!["brh05-admin"],
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: login_user("regular-user"),
            }),
        )
        .await;

        let cookie = Some((COOKIE.as_str(), "better-auth.session_token=user".to_owned()));
        let (post_status, _) = send(state.clone(), post_webhook_request(cookie.clone())).await;
        let (get_status, _) = send(state.clone(), get_webhooks_request(cookie.clone())).await;
        let (del_status, _) = send(state.clone(), delete_webhook_request(50500, cookie)).await;

        assert_eq!(post_status, StatusCode::FORBIDDEN);
        assert_eq!(get_status, StatusCode::FORBIDDEN);
        assert_eq!(del_status, StatusCode::FORBIDDEN);

        // Also verify non-admin PAT receives 403 on all three endpoints.
        let (_temp_pat, pat_state) =
            webhook_test_state(vec!["brh05-admin"], BrowserSessionStore::Anonymous).await;
        insert_pat(&pat_state, 50502, "regular-pat-user", "brh05-non-admin-pat").await;
        let bearer = Some((
            AUTHORIZATION.as_str(),
            "Bearer brh05-non-admin-pat".to_owned(),
        ));
        let (p2, _) = send(pat_state.clone(), post_webhook_request(bearer.clone())).await;
        let (g2, _) = send(pat_state.clone(), get_webhooks_request(bearer.clone())).await;
        let (d2, _) = send(pat_state, delete_webhook_request(50500, bearer)).await;
        assert_eq!(p2, StatusCode::FORBIDDEN);
        assert_eq!(g2, StatusCode::FORBIDDEN);
        assert_eq!(d2, StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn webhook_rejections_have_no_side_effects() {
        let (_temp, anon_state) =
            webhook_test_state(vec!["brh05-admin"], BrowserSessionStore::Anonymous).await;
        seed_webhook_row(&anon_state, 50501).await;
        let before = webhook_snapshot(&anon_state).await;
        assert_eq!(before.len(), 1);

        // Anonymous POST / GET / DELETE targeting existing row.
        assert_eq!(
            send(anon_state.clone(), post_webhook_request(None)).await.0,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            send(anon_state.clone(), get_webhooks_request(None)).await.0,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            send(anon_state.clone(), delete_webhook_request(50501, None))
                .await
                .0,
            StatusCode::UNAUTHORIZED
        );

        // Non-admin PAT POST / GET / DELETE targeting the exact same seeded row.
        insert_pat(&anon_state, 50503, "non-admin", "brh05-side-effect-pat").await;
        let bearer = Some((
            AUTHORIZATION.as_str(),
            "Bearer brh05-side-effect-pat".to_owned(),
        ));
        assert_eq!(
            send(anon_state.clone(), post_webhook_request(bearer.clone()))
                .await
                .0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            send(anon_state.clone(), get_webhooks_request(bearer.clone()))
                .await
                .0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            send(anon_state.clone(), delete_webhook_request(50501, bearer))
                .await
                .0,
            StatusCode::FORBIDDEN
        );

        let after = webhook_snapshot(&anon_state).await;
        assert_eq!(
            after, before,
            "mega_webhook rows must remain unchanged after all anonymous and non-admin rejections"
        );
    }

    #[test]
    fn webhook_admin_creates() {
        ensure_initialized();
        let lock = env_lock();
        // 32 zero bytes base64-encoded for AES-256-GCM test encryption.
        let _enc_key = EnvVarGuard::set(
            &lock,
            "MEGA_WEBHOOK_SECRET_ENC_KEY",
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        );

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("build current-thread runtime");
        rt.block_on(async {
            let (_temp, state) = webhook_test_state(
                vec!["brh05-admin"],
                BrowserSessionStore::Fixed(FixedUserSessionStore {
                    user: login_user("brh05-admin"),
                }),
            )
            .await;

            let cookie = Some((
                COOKIE.as_str(),
                "better-auth.session_token=admin".to_owned(),
            ));
            let (status, body) = send(state.clone(), post_webhook_request(cookie.clone())).await;
            assert_eq!(status, StatusCode::OK, "admin POST should succeed: {body}");

            let json: serde_json::Value = serde_json::from_str(&body).expect("json body");
            assert_eq!(json["req_result"], serde_json::Value::Bool(true));
            let created_id = json["data"]["id"].as_i64().expect("created webhook id");

            let rows = webhook_snapshot(&state).await;
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0].0, created_id);
            assert_eq!(rows[0].1, "https://hooks.example.com/events");
            assert!(rows[0].2);

            // Admin GET and DELETE also succeed.
            let (list_status, _) = send(state.clone(), get_webhooks_request(cookie.clone())).await;
            assert_eq!(list_status, StatusCode::OK);
            let (del_status, _) =
                send(state.clone(), delete_webhook_request(created_id, cookie)).await;
            assert_eq!(del_status, StatusCode::OK);
            assert!(webhook_snapshot(&state).await.is_empty());
        });
    }

    #[test]
    fn webhook_router_three_sites_write_actor_cedar_tri_state() {
        use crate::api::api_common::group_permission::test_support::{
            admin_cedar_state, custom_root_admin_acl_json, with_session_user,
        };

        ensure_initialized();
        let lock = env_lock();
        let _enc_key = EnvVarGuard::set(
            &lock,
            "MEGA_WEBHOOK_SECRET_ENC_KEY",
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        );

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("build current-thread runtime");
        rt.block_on(async {
            let acl = custom_root_admin_acl_json();
            let cookie = Some((
                COOKIE.as_str(),
                "better-auth.session_token=session".to_owned(),
            ));

            // Helper checking all 3 routes (POST /webhooks, GET /webhooks, DELETE /webhooks/{id}).
            let assert_all_allowed =
                |state: MonoApiServiceState, auth: Option<(&'static str, String)>| async move {
                    let (post_st, body) =
                        send(state.clone(), post_webhook_request(auth.clone())).await;
                    assert_eq!(post_st, StatusCode::OK, "POST /webhooks failed: {body}");
                    let json: serde_json::Value = serde_json::from_str(&body).expect("json");
                    let id = json["data"]["id"].as_i64().expect("created webhook id");
                    let (get_st, _) = send(state.clone(), get_webhooks_request(auth.clone())).await;
                    assert_eq!(get_st, StatusCode::OK, "GET /webhooks failed");
                    let (del_st, _) = send(state, delete_webhook_request(id, auth)).await;
                    assert_eq!(del_st, StatusCode::OK, "DELETE /webhooks/{{id}} failed");
                };

            let assert_all_forbidden =
                |state: MonoApiServiceState, auth: Option<(&'static str, String)>| async move {
                    assert_eq!(
                        send(state.clone(), post_webhook_request(auth.clone()))
                            .await
                            .0,
                        StatusCode::FORBIDDEN
                    );
                    assert_eq!(
                        send(state.clone(), get_webhooks_request(auth.clone()))
                            .await
                            .0,
                        StatusCode::FORBIDDEN
                    );
                    assert_eq!(
                        send(state, delete_webhook_request(999999, auth)).await.0,
                        StatusCode::FORBIDDEN
                    );
                };

            // off: legacy-admin allowed on all 3; root-admin & sub-admin get 403.
            let (_t_off, state_off) =
                admin_cedar_state("off", Some("legacy-admin"), Some(&acl)).await;
            assert_all_allowed(state_off.clone(), cookie.clone()).await;
            for denied in ["root-admin", "sub-admin"] {
                assert_all_forbidden(with_session_user(&state_off, Some(denied)), cookie.clone())
                    .await;
            }

            // Shadow mode uses live root-admin authorization.
            let (_t_sh, state_sh) =
                admin_cedar_state("shadow", Some("legacy-admin"), Some(&acl)).await;
            assert_all_forbidden(state_sh.clone(), cookie.clone()).await;
            assert_all_allowed(
                with_session_user(&state_sh, Some("root-admin")),
                cookie.clone(),
            )
            .await;

            // enforce: root-admin (via PAT WriteActor) & trans-admin (cookie) allowed on all 3;
            // legacy-admin, sub-admin, and bob denied 403 on all 3 (including read-only GET).
            let (_t_enf, state_enf) = admin_cedar_state("enforce", None, Some(&acl)).await;
            insert_pat(&state_enf, 70701, "root-admin", "pat_cps07_webhook_admin").await;
            let pat_auth = Some((
                AUTHORIZATION.as_str(),
                "Bearer pat_cps07_webhook_admin".to_owned(),
            ));
            assert_all_allowed(state_enf.clone(), pat_auth).await;
            assert_all_allowed(
                with_session_user(&state_enf, Some("trans-admin")),
                cookie.clone(),
            )
            .await;

            for denied in ["legacy-admin", "sub-admin", "bob"] {
                assert_all_forbidden(with_session_user(&state_enf, Some(denied)), cookie.clone())
                    .await;
            }
        });
    }
}
