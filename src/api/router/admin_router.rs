//! Admin-related API endpoints.

use axum::{
    Json,
    extract::{Path, State},
    http::{HeaderMap, StatusCode, header::AUTHORIZATION},
};
use serde::{Deserialize, Serialize};
use utoipa::ToSchema;
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState,
        api_common::group_permission::ensure_admin,
        api_doc::USER_TAG,
        oauth::{OptionalSessionUser, model::LoginUser},
    },
    callisto::notification_event_types,
    ceres::model::{
        notification::NotificationEventTypeInfo,
        user::{ListSSHKey, ListToken},
    },
    common::errors::ApiError,
    contract::api::common::CommonResult,
};

#[derive(Serialize, ToSchema)]
pub struct IsAdminResponse {
    pub is_admin: bool,
}

#[derive(Serialize, ToSchema)]
pub struct AdminListResponse {
    pub admins: Vec<String>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct NotificationEventTypeListResponse {
    pub event_types: Vec<NotificationEventTypeInfo>,
}

#[derive(Debug, Deserialize, ToSchema)]
pub struct UpdateNotificationEventTypeRequest {
    pub category: String,
    pub description: String,
    pub system_required: bool,
    pub default_enabled: bool,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct NotificationEventTypeResponse {
    pub event_type: NotificationEventTypeInfo,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct NotificationEventTypeInput {
    category: String,
    description: String,
    system_required: bool,
    default_enabled: bool,
}

/// Build the admin router.
pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new().nest(
        "/admin",
        OpenApiRouter::new()
            .routes(routes!(is_admin_me))
            .routes(routes!(admin_list))
            .routes(routes!(bootstrap_root_admin))
            .routes(routes!(user_credentials))
            .routes(routes!(delete_user_token))
            .routes(routes!(delete_user_ssh))
            .routes(routes!(revoke_all_credentials))
            .routes(routes!(list_notification_event_types))
            .routes(routes!(update_notification_event_type)),
    )
}

#[derive(Serialize, ToSchema)]
pub struct CredentialsResponse {
    tokens: Vec<ListToken>,
    ssh_keys: Vec<ListSSHKey>,
}

#[derive(Serialize, ToSchema)]
pub struct DeletedResponse {
    deleted: bool,
}

#[derive(Serialize, ToSchema)]
pub struct RevokedCredentialsResponse {
    revoked_tokens: u64,
    revoked_ssh_keys: u64,
}

#[utoipa::path(get, path = "/users/{username}/credentials", params(("username" = String, Path)), responses((status = 200, body = CommonResult<CredentialsResponse>)), tag = USER_TAG)]
async fn user_credentials(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Path(username): Path<String>,
) -> Result<Json<CommonResult<CredentialsResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let tokens = state
        .user_stg()
        .list_token(username.clone())
        .await?
        .into_iter()
        .map(Into::into)
        .collect();
    let ssh_keys = state
        .user_stg()
        .list_user_ssh(username)
        .await?
        .into_iter()
        .map(Into::into)
        .collect();
    Ok(Json(CommonResult::success(Some(CredentialsResponse {
        tokens,
        ssh_keys,
    }))))
}

#[utoipa::path(delete, path = "/users/{username}/tokens/{id}", params(("username" = String, Path), ("id" = i64, Path)), responses((status = 200, body = CommonResult<DeletedResponse>)), tag = USER_TAG)]
async fn delete_user_token(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Path((username, id)): Path<(String, i64)>,
) -> Result<Json<CommonResult<DeletedResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let deleted = state.user_stg().delete_user_token(&username, id).await?;
    Ok(Json(CommonResult::success(Some(DeletedResponse {
        deleted,
    }))))
}

#[utoipa::path(delete, path = "/users/{username}/ssh/{id}", params(("username" = String, Path), ("id" = i64, Path)), responses((status = 200, body = CommonResult<DeletedResponse>)), tag = USER_TAG)]
async fn delete_user_ssh(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Path((username, id)): Path<(String, i64)>,
) -> Result<Json<CommonResult<DeletedResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let deleted = state.user_stg().delete_user_ssh(&username, id).await?;
    Ok(Json(CommonResult::success(Some(DeletedResponse {
        deleted,
    }))))
}

#[utoipa::path(post, path = "/users/{username}/credentials/revoke-all", params(("username" = String, Path)), responses((status = 200, body = CommonResult<RevokedCredentialsResponse>)), tag = USER_TAG)]
async fn revoke_all_credentials(
    headers: HeaderMap,
    OptionalSessionUser(user): OptionalSessionUser,
    State(state): State<MonoApiServiceState>,
    Path(username): Path<String>,
) -> Result<Json<CommonResult<RevokedCredentialsResponse>>, ApiError> {
    use sha2::{Digest, Sha256};
    let bearer = headers
        .get(AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| {
            let (scheme, credential) = value.split_once(char::is_whitespace).unwrap_or((value, ""));
            scheme
                .eq_ignore_ascii_case("bearer")
                .then_some(credential.trim())
        });
    if let Some(presented) = bearer {
        let config = state.storage.config();
        let token = config
            .oauth
            .as_ref()
            .and_then(|oauth| oauth.internal_admin_token.as_ref())
            .ok_or_else(|| {
                ApiError::with_status(
                    StatusCode::SERVICE_UNAVAILABLE,
                    anyhow::anyhow!("internal admin token is not configured"),
                )
            })?;
        let a = Sha256::digest(presented.as_bytes());
        let b = Sha256::digest(token.expose_secret().as_bytes());
        let diff = a
            .iter()
            .zip(b.iter())
            .fold(0u8, |diff, (a, b)| diff | (a ^ b));
        if diff != 0 || presented.is_empty() {
            return Err(ApiError::forbidden(anyhow::anyhow!(
                "invalid internal admin token"
            )));
        }
    } else {
        let user = user.ok_or_else(|| {
            ApiError::with_status(StatusCode::UNAUTHORIZED, anyhow::anyhow!("login required"))
        })?;
        ensure_admin(&state, &user).await?;
    }
    let (revoked_tokens, revoked_ssh_keys) = state.user_stg().revoke_credentials(&username).await?;
    Ok(Json(CommonResult::success(Some(
        RevokedCredentialsResponse {
            revoked_tokens,
            revoked_ssh_keys,
        },
    ))))
}

#[derive(Deserialize, ToSchema)]
pub struct BootstrapRequest {
    pub username: String,
}

#[utoipa::path(post, path = "/cedar/bootstrap-root-admin", request_body = BootstrapRequest, responses((status = 200, body = CommonResult<crate::ceres::api_service::admin_bootstrap::BootstrapResponse>), (status = 403), (status = 409), (status = 503)), tag = USER_TAG)]
async fn bootstrap_root_admin(
    headers: HeaderMap,
    State(state): State<MonoApiServiceState>,
    body: axum::body::Bytes,
) -> Result<
    Json<CommonResult<crate::ceres::api_service::admin_bootstrap::BootstrapResponse>>,
    ApiError,
> {
    use sha2::{Digest, Sha256};

    use crate::ceres::api_service::admin_bootstrap::BootstrapError;
    let config = state.storage.config();
    let expected = config
        .oauth
        .as_ref()
        .and_then(|oauth| oauth.internal_admin_token.as_ref())
        .ok_or_else(|| {
            ApiError::with_status(
                StatusCode::SERVICE_UNAVAILABLE,
                anyhow::anyhow!("internal admin token unavailable"),
            )
        })?;
    let presented = headers
        .get(AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split_once(char::is_whitespace))
        .filter(|(scheme, _)| scheme.eq_ignore_ascii_case("bearer"))
        .map(|(_, value)| value.trim())
        .unwrap_or("");
    let a = Sha256::digest(presented.as_bytes());
    let b = Sha256::digest(expected.expose_secret().as_bytes());
    if presented.is_empty()
        || a.iter()
            .zip(b.iter())
            .fold(0u8, |diff, (x, y)| diff | (x ^ y))
            != 0
    {
        return Err(ApiError::forbidden(anyhow::anyhow!(
            "invalid internal admin token"
        )));
    }
    let body: BootstrapRequest = serde_json::from_slice(&body).map_err(ApiError::bad_request)?;
    let result = state
        .monorepo()
        .bootstrap_root_admin(&body.username)
        .await
        .map_err(|error| match error {
            BootstrapError::InvalidUsername => ApiError::bad_request(error),
            BootstrapError::AlreadyBootstrapped | BootstrapError::PublicationBypassBlocked(_) => {
                ApiError::with_status(StatusCode::CONFLICT, error)
            }
            BootstrapError::Failed(_) => ApiError::internal(error),
        })?;
    Ok(Json(CommonResult::success(Some(result))))
}

async fn current_root_admins(state: &MonoApiServiceState) -> Result<Vec<String>, ApiError> {
    let mode = crate::contract::policy::enforcement::Enforcement::parse(
        &state.storage.config().cedar.enforcement,
    )
    .ok_or_else(|| ApiError::internal(anyhow::anyhow!("invalid cedar.enforcement")))?;
    if !mode.builds() {
        return Ok(state.monorepo().get_all_admins().await?);
    }
    if state.entity_store.is_dirty() {
        return Err(ApiError::with_status(
            StatusCode::SERVICE_UNAVAILABLE,
            anyhow::anyhow!("authorization store is dirty"),
        ));
    }
    let snapshot = state.entity_store.snapshot().ok_or_else(|| {
        ApiError::with_status(
            StatusCode::SERVICE_UNAVAILABLE,
            anyhow::anyhow!("authorization snapshot unavailable"),
        )
    })?;
    Ok(snapshot.effective_root_admins())
}

/// GET /api/v1/admin/me
#[utoipa::path(
    get,
    path = "/me",
    responses(
        (status = 200, body = CommonResult<IsAdminResponse>),
        (status = 401, description = "Unauthorized"),
    ),
    tag = USER_TAG
)]
async fn is_admin_me(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
) -> Result<Json<CommonResult<IsAdminResponse>>, ApiError> {
    let is_admin = current_root_admins(&state).await?.contains(&user.username);

    Ok(Json(CommonResult::success(Some(IsAdminResponse {
        is_admin,
    }))))
}

/// GET /api/v1/admin/list
#[utoipa::path(
    get,
    path = "/list",
    responses(
        (status = 200, body = CommonResult<AdminListResponse>),
        (status = 401, description = "Unauthorized"),
        (status = 403, description = "Forbidden - not admin"),
    ),
    tag = USER_TAG
)]
async fn admin_list(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
) -> Result<Json<CommonResult<AdminListResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;

    let admins = current_root_admins(&state).await?;

    Ok(Json(CommonResult::success(Some(AdminListResponse {
        admins,
    }))))
}

/// GET /api/v1/admin/notification-event-types
#[utoipa::path(
    get,
    path = "/notification-event-types",
    responses(
        (status = 200, body = CommonResult<NotificationEventTypeListResponse>, content_type = "application/json"),
        (status = 401, description = "Unauthorized"),
        (status = 403, description = "Forbidden - not admin"),
    ),
    tag = USER_TAG
)]
async fn list_notification_event_types(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
) -> Result<Json<CommonResult<NotificationEventTypeListResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;

    let event_types = state
        .storage
        .notification_storage()
        .list_event_types()
        .await?;

    Ok(Json(CommonResult::success(Some(
        NotificationEventTypeListResponse {
            event_types: event_types
                .into_iter()
                .map(NotificationEventTypeInfo::from)
                .collect(),
        },
    ))))
}

/// PUT /api/v1/admin/notification-event-types/{code}
#[utoipa::path(
    put,
    path = "/notification-event-types/{code}",
    params(
        ("code" = String, Path, description = "Notification event type code")
    ),
    request_body = UpdateNotificationEventTypeRequest,
    responses(
        (status = 200, body = CommonResult<NotificationEventTypeResponse>, content_type = "application/json"),
        (status = 400, description = "Invalid notification event type payload"),
        (status = 401, description = "Unauthorized"),
        (status = 403, description = "Forbidden - not admin"),
    ),
    tag = USER_TAG
)]
async fn update_notification_event_type(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Path(code): Path<String>,
    Json(payload): Json<UpdateNotificationEventTypeRequest>,
) -> Result<Json<CommonResult<NotificationEventTypeResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;

    let code = validate_notification_event_type_code(&code)?;
    let input = normalize_notification_event_type_input(payload)?;
    let event_type = state
        .storage
        .notification_storage()
        .upsert_event_type(
            &code,
            &input.category,
            &input.description,
            input.system_required,
            input.default_enabled,
        )
        .await?;

    Ok(Json(CommonResult::success(Some(
        NotificationEventTypeResponse {
            event_type: NotificationEventTypeInfo::from(event_type),
        },
    ))))
}

impl From<notification_event_types::Model> for NotificationEventTypeInfo {
    fn from(value: notification_event_types::Model) -> Self {
        Self {
            code: value.code,
            category: value.category,
            description: value.description,
            system_required: value.system_required,
            default_enabled: value.default_enabled,
        }
    }
}

fn validate_notification_event_type_code(code: &str) -> Result<String, ApiError> {
    let code = code.trim();
    if code.is_empty() {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "notification event type code must not be empty"
        )));
    }
    Ok(code.to_string())
}

fn normalize_notification_event_type_input(
    input: UpdateNotificationEventTypeRequest,
) -> Result<NotificationEventTypeInput, ApiError> {
    let category = input.category.trim();
    if category.is_empty() {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "notification event type category must not be empty"
        )));
    }

    let description = input.description.trim();
    if description.is_empty() {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "notification event type description must not be empty"
        )));
    }

    Ok(NotificationEventTypeInput {
        category: category.to_string(),
        description: description.to_string(),
        system_required: input.system_required,
        default_enabled: input.default_enabled,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_admin_router_creation() {
        let _router = routers();
    }

    #[test]
    fn notification_event_type_info_maps_from_model() {
        let now = chrono::Utc::now().naive_utc();
        let response = NotificationEventTypeInfo::from(notification_event_types::Model {
            code: "cl.comment.created".to_string(),
            category: "cl".to_string(),
            description: "New comment on a Change List".to_string(),
            system_required: false,
            default_enabled: true,
            created_at: now,
            updated_at: now,
        });

        assert_eq!(response.code, "cl.comment.created");
        assert_eq!(response.category, "cl");
    }

    #[test]
    fn notification_event_type_input_rejects_blank_fields() {
        assert!(validate_notification_event_type_code(" ").is_err());
        assert!(
            normalize_notification_event_type_input(UpdateNotificationEventTypeRequest {
                category: " ".to_string(),
                description: "description".to_string(),
                system_required: false,
                default_enabled: true,
            })
            .is_err()
        );
    }

    async fn send_admin_req(
        state: MonoApiServiceState,
        method: axum::http::Method,
        uri: &str,
        body: Option<&str>,
    ) -> axum::http::StatusCode {
        use axum::{
            body::Body,
            http::{Request, header},
        };
        use tower::ServiceExt;

        let (router, _) = routers().with_state(state).split_for_parts();
        let mut req = Request::builder()
            .method(method)
            .uri(uri)
            .header(header::COOKIE, "better-auth.session_token=test");
        if body.is_some() {
            req = req.header(header::CONTENT_TYPE, "application/json");
        }
        router
            .oneshot(
                req.body(Body::from(body.unwrap_or("").to_owned()))
                    .expect("build admin request"),
            )
            .await
            .expect("admin response")
            .status()
    }

    #[tokio::test]
    async fn admin_router_three_sites_cedar_tri_state() {
        use axum::http::{Method, StatusCode};

        use crate::api::api_common::group_permission::test_support::{
            admin_cedar_state, custom_root_admin_acl_json, with_session_user,
        };

        let acl = custom_root_admin_acl_json();
        let put_body = r#"{"category":"cl","description":"desc","system_required":false,"default_enabled":true}"#;
        let routes: [(Method, &str, Option<&str>); 3] = [
            (Method::GET, "/admin/list", None),
            (Method::GET, "/admin/notification-event-types", None),
            (
                Method::PUT,
                "/admin/notification-event-types/cl.comment.created",
                Some(put_body),
            ),
        ];

        // off: legacy-admin passes ensure_admin; root-admin / sub-admin denied 403.
        let (_t_off, state_off) = admin_cedar_state("off", Some("legacy-admin"), Some(&acl)).await;
        for (method, uri, body) in &routes {
            assert_ne!(
                send_admin_req(state_off.clone(), method.clone(), uri, *body).await,
                StatusCode::FORBIDDEN,
                "off: legacy-admin must pass {method} {uri}"
            );
            for denied in ["root-admin", "sub-admin"] {
                let s = with_session_user(&state_off, Some(denied));
                assert_eq!(
                    send_admin_req(s, method.clone(), uri, *body).await,
                    StatusCode::FORBIDDEN,
                    "off: {denied} must be denied on {method} {uri}"
                );
            }
        }

        // Shadow admin endpoints use the live effective root-admin set.
        let (_t_sh, state_sh) = admin_cedar_state("shadow", Some("legacy-admin"), Some(&acl)).await;
        for (method, uri, body) in &routes {
            assert_eq!(
                send_admin_req(state_sh.clone(), method.clone(), uri, *body).await,
                StatusCode::FORBIDDEN
            );
            let s = with_session_user(&state_sh, Some("root-admin"));
            assert_ne!(
                send_admin_req(s, method.clone(), uri, *body).await,
                StatusCode::FORBIDDEN
            );
        }

        // enforce: direct & transitive custom root admins pass; legacy-admin & sub-admin get 403.
        let (_t_enf, state_enf) =
            admin_cedar_state("enforce", Some("root-admin"), Some(&acl)).await;
        for (method, uri, body) in &routes {
            for allowed in ["root-admin", "trans-admin"] {
                let s = with_session_user(&state_enf, Some(allowed));
                assert_ne!(
                    send_admin_req(s, method.clone(), uri, *body).await,
                    StatusCode::FORBIDDEN,
                    "enforce: {allowed} must pass {method} {uri}"
                );
            }
            for denied in ["legacy-admin", "sub-admin", "bob"] {
                let s = with_session_user(&state_enf, Some(denied));
                assert_eq!(
                    send_admin_req(s, method.clone(), uri, *body).await,
                    StatusCode::FORBIDDEN,
                    "enforce: {denied} must be denied 403 on {method} {uri}"
                );
            }
        }
    }
    #[tokio::test]
    async fn credentials_are_masked_scoped_and_revocable_by_admin_or_bearer() {
        use std::sync::Arc;

        use axum::{
            body::{Body, to_bytes},
            http::{Method, Request, StatusCode, header},
        };
        use tower::ServiceExt;

        use crate::{
            api::api_common::group_permission::test_support::{
                admin_cedar_state, custom_root_admin_acl_json,
            },
            config::{reload::ConfigHandle, secret::SecretString},
        };

        let acl = custom_root_admin_acl_json();
        let (_temp, mut state) = admin_cedar_state("enforce", Some("root-admin"), Some(&acl)).await;
        let mut config = (*state.storage.config()).clone();
        config
            .oauth
            .get_or_insert_with(Default::default)
            .internal_admin_token = Some(SecretString::new("a".repeat(40)));
        let config = Arc::new(config);
        state.storage.config_handle = ConfigHandle::from_arc(config.clone());
        state.storage.config = config;
        let alice_token = state
            .user_stg()
            .generate_token("alice".into())
            .await
            .unwrap();
        let bob_token = state.user_stg().generate_token("bob".into()).await.unwrap();
        state
            .user_stg()
            .save_ssh_key("alice".into(), "laptop", "ssh key", "finger")
            .await
            .unwrap();
        let alice_id = state.user_stg().list_token("alice".into()).await.unwrap()[0].id;
        let bob_id = state.user_stg().list_token("bob".into()).await.unwrap()[0].id;
        let ssh_id = state
            .user_stg()
            .list_user_ssh("alice".into())
            .await
            .unwrap()[0]
            .id;
        let call = |method: Method, path: String, bearer: Option<&'static str>| {
            let state = state.clone();
            async move {
                let (router, _) = routers().with_state(state).split_for_parts();
                let mut request = Request::builder()
                    .method(method)
                    .uri(path)
                    .header(header::COOKIE, "better-auth.session_token=test");
                if let Some(value) = bearer {
                    request = request.header(header::AUTHORIZATION, value);
                }
                let response = router
                    .oneshot(request.body(Body::empty()).unwrap())
                    .await
                    .unwrap();
                let status = response.status();
                let bytes = to_bytes(response.into_body(), 65536).await.unwrap();
                (
                    status,
                    serde_json::from_slice::<serde_json::Value>(&bytes).unwrap(),
                )
            }
        };
        for bearer in [None, Some("Bearer invalid")] {
            let (status, _) = call(
                Method::POST,
                "/admin/cedar/bootstrap-root-admin".into(),
                bearer,
            )
            .await;
            assert_eq!(
                status,
                StatusCode::FORBIDDEN,
                "session cannot bypass bootstrap bearer authentication"
            );
        }
        let (status, listing) =
            call(Method::GET, "/admin/users/alice/credentials".into(), None).await;
        assert_eq!(status, StatusCode::OK);
        assert_ne!(listing["data"]["tokens"][0]["token"], alice_token);
        assert_eq!(listing["data"]["ssh_keys"].as_array().unwrap().len(), 1);
        let (_, result) = call(
            Method::DELETE,
            format!("/admin/users/alice/tokens/{bob_id}"),
            None,
        )
        .await;
        assert_eq!(result["data"]["deleted"], false);
        assert!(
            state
                .user_stg()
                .check_token("bob", &bob_token)
                .await
                .unwrap()
        );
        let (_, result) = call(
            Method::DELETE,
            format!("/admin/users/alice/tokens/{alice_id}"),
            None,
        )
        .await;
        assert_eq!(result["data"]["deleted"], true);
        let (_, result) = call(
            Method::DELETE,
            format!("/admin/users/alice/ssh/{ssh_id}"),
            None,
        )
        .await;
        assert_eq!(result["data"]["deleted"], true);
        state
            .user_stg()
            .generate_token("alice".into())
            .await
            .unwrap();
        let (status, _) = call(
            Method::POST,
            "/admin/users/alice/credentials/revoke-all".into(),
            Some("Bearer invalid"),
        )
        .await;
        assert_eq!(status, StatusCode::FORBIDDEN);
        let (status, result) = call(
            Method::POST,
            "/admin/users/alice/credentials/revoke-all".into(),
            Some("Bearer aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(result["data"]["revoked_tokens"], 1);
        let (status, result) = call(
            Method::POST,
            "/admin/users/bob/credentials/revoke-all".into(),
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(result["data"]["revoked_tokens"], 1);
    }
    #[tokio::test]
    async fn bootstrap_requires_internal_bearer_and_is_sealed_after_success() {
        use std::sync::Arc;

        use axum::{
            body::Body,
            http::{Method, Request, StatusCode, header},
        };
        use tower::ServiceExt;

        use crate::{
            api::api_common::group_permission::test_support::admin_cedar_state,
            config::{reload::ConfigHandle, secret::SecretString},
        };

        let (_temp, mut state) = admin_cedar_state("off", Some("legacy-admin"), None).await;
        let send = |state: MonoApiServiceState, token: Option<&'static str>| async move {
            let (router, _) = routers().with_state(state).split_for_parts();
            let mut req = Request::builder()
                .method(Method::POST)
                .uri("/admin/cedar/bootstrap-root-admin")
                .header(header::COOKIE, "better-auth.session_token=test")
                .header(header::CONTENT_TYPE, "application/json");
            if let Some(token) = token {
                req = req.header(header::AUTHORIZATION, token);
            }
            router
                .oneshot(req.body(Body::from(r#"{"username":"fs_test"}"#)).unwrap())
                .await
                .unwrap()
                .status()
        };
        let mut config = (*state.storage.config()).clone();
        config
            .oauth
            .get_or_insert_with(Default::default)
            .internal_admin_token = None;
        let config = Arc::new(config);
        state.storage.config_handle = ConfigHandle::from_arc(config.clone());
        state.storage.config = config;
        assert_eq!(
            send(state.clone(), None).await,
            StatusCode::SERVICE_UNAVAILABLE
        );
        let mut config = (*state.storage.config()).clone();
        config
            .oauth
            .get_or_insert_with(Default::default)
            .internal_admin_token = Some(SecretString::new("a".repeat(40)));
        let config = Arc::new(config);
        state.storage.config_handle = ConfigHandle::from_arc(config.clone());
        state.storage.config = config;
        assert_eq!(send(state.clone(), None).await, StatusCode::FORBIDDEN);
        assert_eq!(
            send(state.clone(), Some("Bearer invalid")).await,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            send(
                state.clone(),
                Some("Bearer aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
            )
            .await,
            StatusCode::OK
        );
        assert_eq!(
            send(
                state,
                Some("Bearer aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
            )
            .await,
            StatusCode::CONFLICT
        );
    }
}
