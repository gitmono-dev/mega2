use std::path::PathBuf;

use axum::{Json, extract::State};
use utoipa_axum::{router::OpenApiRouter, routes};

use crate::{
    api::{
        MonoApiServiceState, api_common::group_permission::ensure_admin, api_doc::REPO_TAG,
        oauth::WriteActor,
    },
    ceres::model::change_list::CloneRepoPayload,
    common::errors::ApiError,
    contract::api::common::CommonResult,
};

pub fn routers() -> OpenApiRouter<MonoApiServiceState> {
    OpenApiRouter::new().nest(
        "/repo",
        OpenApiRouter::new().routes(routes!(clone_third_party_repo)),
    )
}

// Clone a Github Repo
#[utoipa::path(
    post,
    path = "/clone",
    request_body (
        content = CloneRepoPayload,
    ),
    responses(
        (status = 200, body = CommonResult<String>, content_type = "application/json"),
        (status = 401, description = "Authentication required"),
        (status = 403, description = "Admin permission required")
    ),
    tag = REPO_TAG
)]
async fn clone_third_party_repo(
    WriteActor(user): WriteActor,
    state: State<MonoApiServiceState>,
    Json(payload): Json<CloneRepoPayload>,
) -> Result<Json<CommonResult<String>>, ApiError> {
    ensure_admin(&state, &user).await?;

    let path = PathBuf::from(payload.path);
    state
        .monorepo()
        .sync_third_party_repo(&payload.owner, &payload.repo, path)
        .await?;

    Ok(Json(CommonResult::success(None)))
}

#[cfg(test)]
mod tests {
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };

    use axum::{
        body::Body,
        http::{Method, Request, StatusCode},
    };
    use sea_orm::{ActiveModelTrait, EntityTrait, PaginatorTrait, Set};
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
        callisto::{access_token, git_repo, import_refs},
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

    fn login_user(name: &str) -> LoginUser {
        LoginUser {
            website_user_id: format!("website-{name}"),
            username: name.to_owned(),
            avatar_url: String::new(),
            email: format!("{name}@example.invalid"),
        }
    }

    async fn repo_test_state(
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
            "brh12-test-{}-{}",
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

    fn post_clone_request(cookie: Option<&str>, bearer: Option<&str>) -> Request<Body> {
        let mut builder = Request::builder()
            .method(Method::POST)
            .uri("/repo/clone")
            .header("content-type", "application/json");
        if let Some(c) = cookie {
            builder = builder.header("cookie", c);
        }
        if let Some(tok) = bearer {
            builder = builder.header("authorization", format!("Bearer {tok}"));
        }
        builder
            .body(Body::from(
                r#"{"owner":"o","repo":"r","path":"/third-party/x"}"#,
            ))
            .expect("build POST /repo/clone request")
    }

    #[tokio::test]
    async fn clone_rejects_anonymous() {
        let (_temp, state) = repo_test_state(vec!["alice"], BrowserSessionStore::Anonymous).await;
        let (router, _) = routers().with_state(state).split_for_parts();

        let resp = router
            .clone()
            .oneshot(post_clone_request(None, None))
            .await
            .expect("anonymous POST /repo/clone response");
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

        let invalid_bearer_resp = router
            .oneshot(post_clone_request(None, Some("bot_invalid_token")))
            .await
            .expect("invalid bearer POST /repo/clone response");
        assert_eq!(invalid_bearer_resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn clone_rejects_non_admin() {
        let (_temp1, state1) = repo_test_state(
            vec!["alice"],
            BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: login_user("bob"),
            }),
        )
        .await;
        let (router1, _) = routers().with_state(state1).split_for_parts();
        let resp1 = router1
            .oneshot(post_clone_request(
                Some("better-auth.session_token=bob"),
                None,
            ))
            .await
            .expect("non-admin cookie POST /repo/clone response");
        assert_eq!(resp1.status(), StatusCode::FORBIDDEN);

        let (_temp2, state2) = repo_test_state(vec!["alice"], BrowserSessionStore::Anonymous).await;
        seed_pat(&state2, "bob", "pat_brh12_non_admin").await;
        let (router2, _) = routers().with_state(state2).split_for_parts();
        let resp2 = router2
            .oneshot(post_clone_request(None, Some("pat_brh12_non_admin")))
            .await
            .expect("non-admin PAT POST /repo/clone response");
        assert_eq!(resp2.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn clone_rejection_keeps_rows() {
        let (_temp, state) = repo_test_state(vec!["alice"], BrowserSessionStore::Anonymous).await;
        seed_pat(&state, "bob", "pat_brh12_keep_rows").await;

        let count_import_rows = || async {
            let git_stg = state.storage.git_db_storage();
            let conn = git_stg.get_connection();
            let repos = git_repo::Entity::find()
                .count(conn)
                .await
                .expect("count git_repo");
            let refs = import_refs::Entity::find()
                .count(conn)
                .await
                .expect("count import_refs");
            (repos, refs)
        };
        let before = count_import_rows().await;

        let (router, _) = routers().with_state(state.clone()).split_for_parts();
        let anon_resp = router
            .clone()
            .oneshot(post_clone_request(None, None))
            .await
            .expect("anonymous response");
        assert_eq!(anon_resp.status(), StatusCode::UNAUTHORIZED);

        let non_admin_resp = router
            .oneshot(post_clone_request(None, Some("pat_brh12_keep_rows")))
            .await
            .expect("non-admin response");
        assert_eq!(non_admin_resp.status(), StatusCode::FORBIDDEN);

        assert_eq!(
            count_import_rows().await,
            before,
            "rejected POST /repo/clone must leave git_repo and import_refs rows unchanged"
        );
    }

    #[test]
    fn clone_admin_passes_auth() {
        let lock = env_lock();
        let _https_proxy = EnvVarGuard::set(&lock, "HTTPS_PROXY", "http://127.0.0.1:1");
        let _https_proxy_lower = EnvVarGuard::set(&lock, "https_proxy", "http://127.0.0.1:1");

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");
        rt.block_on(async {
            let (_temp, state) = repo_test_state(
                vec!["alice"],
                BrowserSessionStore::Fixed(FixedUserSessionStore {
                    user: login_user("alice"),
                }),
            )
            .await;
            let (router, _) = routers().with_state(state).split_for_parts();
            let resp = router
                .oneshot(post_clone_request(
                    Some("better-auth.session_token=alice"),
                    None,
                ))
                .await
                .expect("admin POST /repo/clone response");
            assert_ne!(
                resp.status(),
                StatusCode::UNAUTHORIZED,
                "admin POST /repo/clone must pass authentication"
            );
            assert_ne!(
                resp.status(),
                StatusCode::FORBIDDEN,
                "admin POST /repo/clone must pass admin authorization"
            );
            assert_ne!(
                resp.status(),
                StatusCode::OK,
                "unreachable proxy http://127.0.0.1:1 must fail upstream sync deterministically"
            );
        });
    }

    #[test]
    fn repo_clone_write_actor_cedar_tri_state() {
        use crate::api::api_common::group_permission::test_support::{
            admin_cedar_state, custom_root_admin_acl_json, with_session_user,
        };

        let lock = env_lock();
        let _https_proxy = EnvVarGuard::set(&lock, "HTTPS_PROXY", "http://127.0.0.1:1");
        let _https_proxy_lower = EnvVarGuard::set(&lock, "https_proxy", "http://127.0.0.1:1");

        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");
        rt.block_on(async {
            let acl = custom_root_admin_acl_json();

            // off: legacy-admin passes ensure_admin (via WriteActor cookie or PAT); root-admin & sub-admin get 403.
            let (_t_off, state_off) =
                admin_cedar_state("off", Some("legacy-admin"), Some(&acl)).await;
            let (r_off, _) = routers().with_state(state_off.clone()).split_for_parts();
            let resp = r_off
                .oneshot(post_clone_request(
                    Some("better-auth.session_token=legacy-admin"),
                    None,
                ))
                .await
                .expect("off legacy-admin");
            assert_ne!(resp.status(), StatusCode::UNAUTHORIZED);
            assert_ne!(resp.status(), StatusCode::FORBIDDEN);

            for denied in ["root-admin", "sub-admin"] {
                let s = with_session_user(&state_off, Some(denied));
                let (r, _) = routers().with_state(s).split_for_parts();
                let resp = r
                    .oneshot(post_clone_request(
                        Some(&format!("better-auth.session_token={denied}")),
                        None,
                    ))
                    .await
                    .expect("off denied");
                assert_eq!(resp.status(), StatusCode::FORBIDDEN, "off: {denied}");
            }

            // Shadow mode uses live root-admin authorization.
            let (_t_sh, state_sh) =
                admin_cedar_state("shadow", Some("legacy-admin"), Some(&acl)).await;
            let (r_sh, _) = routers().with_state(state_sh.clone()).split_for_parts();
            let resp = r_sh
                .oneshot(post_clone_request(
                    Some("better-auth.session_token=legacy-admin"),
                    None,
                ))
                .await
                .expect("shadow legacy-admin");
            assert_ne!(resp.status(), StatusCode::UNAUTHORIZED);
            assert_eq!(resp.status(), StatusCode::FORBIDDEN);

            let s_sh_denied = with_session_user(&state_sh, Some("root-admin"));
            let (r_sh_d, _) = routers().with_state(s_sh_denied).split_for_parts();
            assert_ne!(
                r_sh_d
                    .oneshot(post_clone_request(
                        Some("better-auth.session_token=root-admin"),
                        None,
                    ))
                    .await
                    .expect("shadow root-admin")
                    .status(),
                StatusCode::FORBIDDEN
            );

            // enforce: root-admin (PAT) & trans-admin (cookie) pass; legacy-admin / sub-admin / bob get 403.
            let (_t_enf, state_enf) = admin_cedar_state("enforce", None, Some(&acl)).await;
            seed_pat(&state_enf, "root-admin", "pat_cps07_root_admin").await;
            let (r_pat, _) = routers().with_state(state_enf.clone()).split_for_parts();
            let resp_pat = r_pat
                .oneshot(post_clone_request(None, Some("pat_cps07_root_admin")))
                .await
                .expect("enforce PAT root-admin");
            assert_ne!(resp_pat.status(), StatusCode::UNAUTHORIZED);
            assert_ne!(resp_pat.status(), StatusCode::FORBIDDEN);

            let s_trans = with_session_user(&state_enf, Some("trans-admin"));
            let (r_trans, _) = routers().with_state(s_trans).split_for_parts();
            let resp_trans = r_trans
                .oneshot(post_clone_request(
                    Some("better-auth.session_token=trans-admin"),
                    None,
                ))
                .await
                .expect("enforce cookie trans-admin");
            assert_ne!(resp_trans.status(), StatusCode::UNAUTHORIZED);
            assert_ne!(resp_trans.status(), StatusCode::FORBIDDEN);

            for denied in ["legacy-admin", "sub-admin", "bob"] {
                let s = with_session_user(&state_enf, Some(denied));
                let (r, _) = routers().with_state(s).split_for_parts();
                assert_eq!(
                    r.oneshot(post_clone_request(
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
        });
    }
}
