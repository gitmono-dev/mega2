//! Structured root Cedar ACL administration.
use axum::{
    Json,
    body::Bytes,
    extract::{Path, Query, State},
    http::StatusCode,
};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState, api_common::group_permission::ensure_admin, api_doc::USER_TAG,
        oauth::model::LoginUser,
    },
    ceres::api_service::cedar_acl_ops::{
        AclError, AclMutation, CedarAclSnapshotResponse, DeleteRequest, GroupRequest, ReplaceAcl,
        RepoRequest, RootAdminRequest,
    },
    common::errors::ApiError,
    contract::api::common::CommonResult,
};

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new()
        .routes(routes!(get_acl, replace_acl))
        .routes(routes!(add_root_admin))
        .routes(routes!(delete_root_admin))
        .routes(routes!(put_group, delete_group))
        .routes(routes!(put_repo, delete_repo))
}
fn error(error: AclError) -> ApiError {
    let status = match error {
        AclError::BadRequest(_) => StatusCode::BAD_REQUEST,
        AclError::Conflict(_) => StatusCode::CONFLICT,
        AclError::Forbidden => StatusCode::FORBIDDEN,
        AclError::NotFound(_) => StatusCode::NOT_FOUND,
        AclError::Internal(_) => StatusCode::INTERNAL_SERVER_ERROR,
    };
    ApiError::with_status(status, error)
}
fn combine(
    query: Option<String>,
    body: Option<String>,
    label: &str,
) -> Result<Option<String>, ApiError> {
    if query
        .as_ref()
        .zip(body.as_ref())
        .is_some_and(|(a, b)| a != b)
    {
        return Err(ApiError::bad_request(anyhow::anyhow!(
            "conflicting {label} values"
        )));
    }
    Ok(query.or(body))
}
fn delete_body(body: &[u8]) -> Result<DeleteRequest, ApiError> {
    if body.is_empty() {
        Ok(DeleteRequest::default())
    } else {
        serde_json::from_slice(body).map_err(ApiError::bad_request)
    }
}
async fn mutate(
    state: &MonoApiServiceState,
    user: &LoginUser,
    revision: Option<&str>,
    op: AclMutation,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    let mut result = state
        .monorepo()
        .mutate_cedar_acl(&user.username, revision, op)
        .await
        .map_err(error)?;
    result.dirty = state.entity_store.is_dirty();
    Ok(Json(CommonResult::success(Some(result))))
}

#[utoipa::path(get, path = "/admin/cedar", responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 401), (status = 403)), tag = USER_TAG)]
async fn get_acl(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let mut result = state.monorepo().read_cedar_acl().await.map_err(error)?;
    result.dirty = state.entity_store.is_dirty();
    Ok(Json(CommonResult::success(Some(result))))
}
#[utoipa::path(put, path = "/admin/cedar", request_body = ReplaceAcl, responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 400), (status = 403), (status = 409)), tag = USER_TAG)]
async fn replace_acl(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Json(body): Json<ReplaceAcl>,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    mutate(&state, &user, None, AclMutation::Replace(body)).await
}
#[utoipa::path(post, path = "/admin/cedar/root-admins", request_body = RootAdminRequest, responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 400), (status = 403), (status = 409)), tag = USER_TAG)]
async fn add_root_admin(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Json(body): Json<RootAdminRequest>,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    mutate(&state, &user, None, AclMutation::AddAdmin(body)).await
}
#[utoipa::path(delete, path = "/admin/cedar/root-admins/{username}", params(("username" = String, Path), ("expected_revision" = Option<String>, Query)), request_body = Option<DeleteRequest>, responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 400), (status = 403), (status = 409)), tag = USER_TAG)]
async fn delete_root_admin(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Path(username): Path<String>,
    Query(query): Query<DeleteRequest>,
    body: Bytes,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let body = delete_body(&body)?;
    let rev = combine(
        query.expected_revision,
        body.expected_revision,
        "expected_revision",
    )?;
    mutate(
        &state,
        &user,
        rev.as_deref(),
        AclMutation::RemoveAdmin(username),
    )
    .await
}
#[utoipa::path(put, path = "/admin/cedar/groups/{name}", params(("name" = String, Path)), request_body = GroupRequest, responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 400), (status = 403), (status = 409)), tag = USER_TAG)]
async fn put_group(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Path(name): Path<String>,
    Json(body): Json<GroupRequest>,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    mutate(&state, &user, None, AclMutation::PutGroup(name, body)).await
}
#[utoipa::path(delete, path = "/admin/cedar/groups/{name}", params(("name" = String, Path), ("expected_revision" = Option<String>, Query)), request_body = Option<DeleteRequest>, responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 403), (status = 409)), tag = USER_TAG)]
async fn delete_group(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Path(name): Path<String>,
    Query(query): Query<DeleteRequest>,
    body: Bytes,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let body = delete_body(&body)?;
    let rev = combine(
        query.expected_revision,
        body.expected_revision,
        "expected_revision",
    )?;
    mutate(
        &state,
        &user,
        rev.as_deref(),
        AclMutation::DeleteGroup(name),
    )
    .await
}
#[utoipa::path(put, path = "/admin/cedar/repos", request_body = RepoRequest, responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 400), (status = 403), (status = 409)), tag = USER_TAG)]
async fn put_repo(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Json(body): Json<RepoRequest>,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    mutate(&state, &user, None, AclMutation::PutRepo(body)).await
}
#[utoipa::path(delete, path = "/admin/cedar/repos", params(("path" = Option<String>, Query), ("expected_revision" = Option<String>, Query)), request_body = Option<DeleteRequest>, responses((status = 200, body = CommonResult<CedarAclSnapshotResponse>), (status = 400), (status = 403), (status = 409)), tag = USER_TAG)]
async fn delete_repo(
    user: LoginUser,
    State(state): State<MonoApiServiceState>,
    Query(query): Query<DeleteRequest>,
    body: Bytes,
) -> Result<Json<CommonResult<CedarAclSnapshotResponse>>, ApiError> {
    ensure_admin(&state, &user).await?;
    let body = delete_body(&body)?;
    let rev = combine(
        query.expected_revision,
        body.expected_revision,
        "expected_revision",
    )?;
    let path = combine(query.path, body.path, "path")?
        .ok_or_else(|| ApiError::bad_request(anyhow::anyhow!("path is required")))?;
    mutate(&state, &user, rev.as_deref(), AclMutation::DeleteRepo(path)).await
}

#[cfg(test)]
mod tests {
    use axum::{
        body::{Body, to_bytes},
        http::{Method, Request, StatusCode, header},
    };
    use serde_json::{Value, json};
    use tower::ServiceExt;

    use super::*;
    use crate::api::api_common::group_permission::test_support::{
        admin_cedar_state, with_session_user,
    };

    async fn request(
        state: MonoApiServiceState,
        method: Method,
        path: &str,
        body: Option<Value>,
    ) -> (StatusCode, Value) {
        let (router, _) = routers().with_state(state).split_for_parts();
        let mut builder = Request::builder()
            .method(method)
            .uri(path)
            .header(header::COOKIE, "better-auth.session_token=test");
        let body = if let Some(body) = body {
            builder = builder.header(header::CONTENT_TYPE, "application/json");
            body.to_string()
        } else {
            String::new()
        };
        let response = router
            .oneshot(builder.body(Body::from(body)).unwrap())
            .await
            .unwrap();
        let status = response.status();
        let bytes = to_bytes(response.into_body(), 1_000_000).await.unwrap();
        (status, serde_json::from_slice(&bytes).unwrap())
    }
    fn revision(value: &Value) -> String {
        value["data"]["revision"].as_str().unwrap().to_owned()
    }

    #[tokio::test]
    async fn acl_routes_manage_groups_repos_admins_and_revisions() {
        let (_temp, state) = admin_cedar_state("off", Some("legacy-admin"), None).await;
        let (status, initial) = request(state.clone(), Method::GET, "/admin/cedar", None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(initial["data"]["root_admins"], json!(["legacy-admin"]));
        assert!(
            initial["data"]["user_groups"]
                .as_array()
                .unwrap()
                .iter()
                .any(|g| g["name"] == "admin")
        );
        let denied = with_session_user(&state, Some("outsider"));
        assert_eq!(
            request(denied, Method::GET, "/admin/cedar", None).await.0,
            StatusCode::FORBIDDEN
        );
        let initial_revision = revision(&initial);
        let (status, _) = request(
            state.clone(),
            Method::DELETE,
            "/admin/cedar/root-admins/legacy-admin",
            None,
        )
        .await;
        assert_eq!(
            status,
            StatusCode::CONFLICT,
            "last root admin must not be removed"
        );
        let (status, added) = request(
            state.clone(),
            Method::POST,
            "/admin/cedar/root-admins",
            Some(json!({"username":"fs_123","expected_revision":initial_revision})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let stale = request(
            state.clone(),
            Method::PUT,
            "/admin/cedar/groups/ops",
            Some(json!({"parents":[],"members":[],"expected_revision":initial_revision})),
        )
        .await;
        assert_eq!(stale.0, StatusCode::CONFLICT);
        let (status,grouped)=request(state.clone(),Method::PUT,"/admin/cedar/groups/ops",Some(json!({"parents":["admin"],"members":["fs_123"],"expected_revision":revision(&added)}))).await;
        assert_eq!(status, StatusCode::OK);
        let (status, parent) = request(
            state.clone(),
            Method::PUT,
            "/admin/cedar/groups/child",
            Some(json!({"parents":["ops"],"members":[]})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            request(
                state.clone(),
                Method::DELETE,
                "/admin/cedar/groups/ops",
                None
            )
            .await
            .0,
            StatusCode::CONFLICT
        );
        let (status, removed_child) = request(
            state.clone(),
            Method::DELETE,
            "/admin/cedar/groups/child",
            Some(json!({"expected_revision":revision(&parent)})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let (status,repo)=request(state.clone(),Method::PUT,"/admin/cedar/repos",Some(json!({"path":"/demo","is_private":true,"admins":"admin","maintainers":"ops","readers":"reader","expected_revision":revision(&removed_child)}))).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            request(
                state.clone(),
                Method::DELETE,
                "/admin/cedar/groups/ops",
                None
            )
            .await
            .0,
            StatusCode::CONFLICT
        );
        assert_eq!(
            request(
                state.clone(),
                Method::DELETE,
                "/admin/cedar/repos?path=%2F",
                None
            )
            .await
            .0,
            StatusCode::CONFLICT
        );
        let (status, without_repo) = request(
            state.clone(),
            Method::DELETE,
            "/admin/cedar/repos",
            Some(json!({"path":"/demo","expected_revision":revision(&repo)})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let mut full = without_repo["data"].clone();
        full.as_object_mut()
            .unwrap()
            .retain(|k, _| ["users", "user_groups", "repos"].contains(&k.as_str()));
        for user in full["users"].as_array_mut().unwrap() {
            if user["username"] == "fs_123" {
                user["groups"]
                    .as_array_mut()
                    .unwrap()
                    .retain(|group| group != "admin");
            }
        }
        full["expected_revision"] = revision(&without_repo).into();
        full["commit_message"] = "Update structured ACL".into();
        let (status, replaced) =
            request(state.clone(), Method::PUT, "/admin/cedar", Some(full)).await;
        assert_eq!(status, StatusCode::OK);
        let commit = state
            .storage
            .mono_storage()
            .get_commit_by_hash(&revision(&replaced))
            .await
            .unwrap()
            .unwrap();
        assert!(commit.author.as_deref().unwrap().contains("legacy-admin"));
        assert!(
            commit
                .committer
                .as_deref()
                .unwrap()
                .contains("legacy-admin")
        );
        assert!(
            replaced["data"]["root_admins"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| v == "fs_123")
        );
        // Removing an effective admin also removes memberships that confer it.
        let (status, removed_inherited) = request(
            state.clone(),
            Method::DELETE,
            "/admin/cedar/root-admins/fs_123",
            None,
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            removed_inherited["data"]["root_admins"],
            json!(["legacy-admin"])
        );
        let (status, readded) = request(
            state.clone(),
            Method::POST,
            "/admin/cedar/root-admins",
            Some(json!({"username":"fs_123","expected_revision":revision(&removed_inherited)})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let (status, final_acl) = request(
            state.clone(),
            Method::DELETE,
            "/admin/cedar/root-admins/legacy-admin",
            Some(json!({"expected_revision":revision(&readded)})),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(final_acl["data"]["root_admins"], json!(["fs_123"]));
        let fs = with_session_user(&state, Some("fs_123"));
        assert_eq!(
            request(fs, Method::GET, "/admin/cedar", None).await.0,
            StatusCode::OK
        );
        let _ = grouped;
    }
}

#[cfg(test)]
#[test]
fn review_openapi_exposes_structured_acl_and_retires_legacy_groups() {
    let (_, api) = crate::api::api_router::review_routers(true).split_for_parts();
    for path in [
        "/admin/cedar",
        "/admin/cedar/root-admins",
        "/admin/cedar/root-admins/{username}",
        "/admin/cedar/groups/{name}",
        "/admin/cedar/repos",
    ] {
        assert!(api.paths.paths.contains_key(path), "missing {path}");
    }
    assert!(
        !api.paths
            .paths
            .keys()
            .any(|path| path.starts_with("/admin/groups")
                || path.ends_with("/groups") && path.starts_with("/admin/users/"))
    );
}
