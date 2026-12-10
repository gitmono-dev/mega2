use anyhow::anyhow;
use http::StatusCode;

use crate::{
    api::{MonoApiServiceState, oauth::model::LoginUser},
    common::errors::ApiError,
    contract::policy::{
        ActionEnum,
        enforcement::Enforcement,
        guard::cedar_guard::{GuardResource, authorize_http_action},
        scope::RequestScope,
    },
};

/// Authorize administrator access, honoring `[cedar].enforcement` and an
/// optional caller `RequestScope` (CPS-07).
///
/// - `off`: reads the current root ACL directly.
/// - `shadow`: records would-deny and uses the live root-admin snapshot.
/// - `enforce`: delegates authoritatively to Cedar root `AddAdmin` via
///   `authorize_http_action` (covering direct/transitive/custom root `admins`
///   groups, `RequestScope`, and fail-closed on missing/dirty root snapshots).
pub async fn ensure_admin_with_scope(
    state: &MonoApiServiceState,
    user: &LoginUser,
    scope: &RequestScope,
) -> Result<(), ApiError> {
    let enforcement =
        Enforcement::parse(&state.storage.config().cedar.enforcement).ok_or_else(|| {
            ApiError::with_status(
                StatusCode::INTERNAL_SERVER_ERROR,
                anyhow!("invalid cedar.enforcement"),
            )
        })?;

    let root = GuardResource::Path("/".to_owned());

    match enforcement {
        Enforcement::Enforce => authorize_http_action(
            state,
            "User",
            &user.username,
            ActionEnum::AddAdmin,
            &root,
            scope,
        ),
        Enforcement::Shadow => {
            let _ = authorize_http_action(
                state,
                "User",
                &user.username,
                ActionEnum::AddAdmin,
                &root,
                scope,
            );
            let shared = &state.entity_store;
            let snapshot = if shared.is_dirty() {
                None
            } else {
                shared.snapshot()
            };
            if scope.allows(ActionEnum::AddAdmin, "/")
                && snapshot.is_some_and(|s| s.is_root_admin(&user.username).unwrap_or(false))
            {
                Ok(())
            } else {
                Err(ApiError::forbidden(anyhow!("Admin access required")))
            }
        }
        Enforcement::Off => legacy_ensure_admin(state, user).await,
    }
}

pub async fn ensure_admin(state: &MonoApiServiceState, user: &LoginUser) -> Result<(), ApiError> {
    ensure_admin_with_scope(state, user, &RequestScope::Unconstrained).await
}

async fn legacy_ensure_admin(
    state: &MonoApiServiceState,
    user: &LoginUser,
) -> Result<(), ApiError> {
    if state.monorepo().check_is_admin(&user.username).await? {
        return Ok(());
    }

    tracing::warn!(
        actor = %user.username,
        "admin check failed: access forbidden"
    );

    Err(ApiError::with_status(
        StatusCode::FORBIDDEN,
        anyhow!("Admin access required"),
    ))
}

#[cfg(test)]
pub(crate) mod test_support {
    use std::sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
    };

    use crate::{
        api::{
            MonoApiServiceState,
            oauth::{
                api_store::{BrowserSessionStore, FixedUserSessionStore},
                model::LoginUser,
            },
        },
        ceres::api_service::cache::GitObjectCache,
        config::{PushPolicy, reload::ConfigHandle},
        contract::policy::entitystore::SharedEntityStore,
    };

    static PREFIX_COUNTER: AtomicUsize = AtomicUsize::new(0);

    pub(crate) fn login_user(name: &str) -> LoginUser {
        LoginUser {
            website_user_id: format!("website-{name}"),
            username: name.to_owned(),
            avatar_url: String::new(),
            email: format!("{name}@example.invalid"),
        }
    }

    /// Multi-repo ACL fixture where:
    /// - Root `Repository::"/"` delegates `admins` to a custom group `custom-root-admins`
    ///   with direct member `root-admin` and transitive member `trans-admin` (via `nested-ops`).
    /// - Subrepo `Repository::"/sub"` has `sub-admin` as its admin (NOT root admin).
    /// - `legacy-admin` is in `UserGroup::"admin"` (seeded in `/.mega_cedar.json` for legacy
    ///   `check_is_admin`) but NOT in `custom-root-admins`, exposing `off`/`shadow`/`enforce`
    ///   divergence cleanly.
    pub(crate) fn custom_root_admin_acl_json() -> String {
        serde_json::json!({
            "users": {
                "User::\"root-admin\"": { "euid": "User::\"root-admin\"", "parents": ["UserGroup::\"custom-root-admins\""] },
                "User::\"trans-admin\"": { "euid": "User::\"trans-admin\"", "parents": ["UserGroup::\"nested-ops\""] },
                "User::\"sub-admin\"": { "euid": "User::\"sub-admin\"", "parents": ["UserGroup::\"sub-admins\""] },
                "User::\"legacy-admin\"": { "euid": "User::\"legacy-admin\"", "parents": ["UserGroup::\"admin\""] },
                "User::\"bob\"": { "euid": "User::\"bob\"", "parents": [] }
            },
            "repos": {
                "Repository::\"/\"": {
                    "euid": "Repository::\"/\"",
                    "is_private": true,
                    "admins": "UserGroup::\"custom-root-admins\"",
                    "maintainers": "UserGroup::\"root-maintainers\"",
                    "readers": "UserGroup::\"root-readers\"",
                    "parents": []
                },
                "Repository::\"/sub\"": {
                    "euid": "Repository::\"/sub\"",
                    "is_private": true,
                    "admins": "UserGroup::\"sub-admins\"",
                    "maintainers": "UserGroup::\"sub-maintainers\"",
                    "readers": "UserGroup::\"sub-readers\"",
                    "parents": []
                }
            },
            "user_groups": {
                "UserGroup::\"custom-root-admins\"": { "euid": "UserGroup::\"custom-root-admins\"", "parents": [] },
                "UserGroup::\"nested-ops\"": { "euid": "UserGroup::\"nested-ops\"", "parents": ["UserGroup::\"custom-root-admins\""] },
                "UserGroup::\"sub-admins\"": { "euid": "UserGroup::\"sub-admins\"", "parents": [] },
                "UserGroup::\"admin\"": { "euid": "UserGroup::\"admin\"", "parents": [] },
                "UserGroup::\"root-maintainers\"": { "euid": "UserGroup::\"root-maintainers\"", "parents": [] },
                "UserGroup::\"root-readers\"": { "euid": "UserGroup::\"root-readers\"", "parents": [] },
                "UserGroup::\"sub-maintainers\"": { "euid": "UserGroup::\"sub-maintainers\"", "parents": [] },
                "UserGroup::\"sub-readers\"": { "euid": "UserGroup::\"sub-readers\"", "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string()
    }

    pub(crate) fn no_root_acl_json() -> String {
        serde_json::json!({
            "users": {
                "User::\"sub-admin\"": { "euid": "User::\"sub-admin\"", "parents": ["UserGroup::\"sub-admins\""] }
            },
            "repos": {
                "Repository::\"/sub\"": {
                    "euid": "Repository::\"/sub\"",
                    "is_private": true,
                    "admins": "UserGroup::\"sub-admins\"",
                    "maintainers": "UserGroup::\"sub-maintainers\"",
                    "readers": "UserGroup::\"sub-readers\"",
                    "parents": []
                }
            },
            "user_groups": {
                "UserGroup::\"sub-admins\"": { "euid": "UserGroup::\"sub-admins\"", "parents": [] },
                "UserGroup::\"sub-maintainers\"": { "euid": "UserGroup::\"sub-maintainers\"", "parents": [] },
                "UserGroup::\"sub-readers\"": { "euid": "UserGroup::\"sub-readers\"", "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string()
    }

    /// Build a test `MonoApiServiceState` with:
    /// - `config.monorepo.admin = ["legacy-admin"]` seeded into `/.mega_cedar.json`
    /// - `config.cedar.enforcement = enforcement`
    /// - `entity_store` hydrated with `acl_json` when `Some(...)` (or left empty when `None`).
    pub(crate) async fn admin_cedar_state(
        enforcement: &str,
        username: Option<&str>,
        acl_json: Option<&str>,
    ) -> (tempfile::TempDir, MonoApiServiceState) {
        let temp = tempfile::tempdir().expect("tempdir");
        let mut storage = crate::jupiter::tests::test_storage(temp.path()).await;
        let mut config = (*storage.config()).clone();
        config.monorepo.push_policy = PushPolicy::Review;
        config.monorepo.admin = vec!["legacy-admin".to_owned()];
        config.cedar.enforcement = enforcement.to_owned();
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

        let entity_store = Arc::new(SharedEntityStore::new());
        if let Some(json) = acl_json {
            entity_store.ensure(json).expect("hydrate entity store");
        }

        let session_store = match username {
            Some(name) => BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: login_user(name),
            }),
            None => BrowserSessionStore::Anonymous,
        };

        let redis_url =
            std::env::var("MEGA_REDIS__URL").unwrap_or_else(|_| "redis://127.0.0.1:16379".into());
        let prefix = format!(
            "cps07-test-{}-{}",
            std::process::id(),
            PREFIX_COUNTER.fetch_add(1, Ordering::Relaxed)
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
            entity_store,
            storage,
        };
        (temp, state)
    }

    pub(crate) fn with_session_user(
        state: &MonoApiServiceState,
        username: Option<&str>,
    ) -> MonoApiServiceState {
        let mut cloned = state.clone();
        cloned.session_store = match username {
            Some(name) => BrowserSessionStore::Fixed(FixedUserSessionStore {
                user: login_user(name),
            }),
            None => BrowserSessionStore::Anonymous,
        };
        cloned
    }

    #[derive(Clone, Default)]
    struct BufWriter(Arc<Mutex<Vec<u8>>>);

    impl std::io::Write for BufWriter {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().expect("lock log buf").extend_from_slice(buf);
            Ok(buf.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    pub(crate) async fn capture_warn_logs_async<F, Fut, T>(f: F) -> (T, String)
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = T>,
    {
        let buf = Arc::new(Mutex::new(Vec::new()));
        let writer = BufWriter(Arc::clone(&buf));
        let subscriber = tracing_subscriber::fmt()
            .with_max_level(tracing::Level::WARN)
            .with_ansi(false)
            .with_writer(move || writer.clone())
            .finish();
        let dispatch = tracing::Dispatch::new(subscriber);
        let out = {
            let _guard = tracing::dispatcher::set_default(&dispatch);
            tracing::callsite::rebuild_interest_cache();
            use tracing::Instrument as _;
            let span = tracing::info_span!("cps07_capture");
            tracing::dispatcher::with_default(&dispatch, || f().instrument(span)).await
        };
        let logs = String::from_utf8(buf.lock().expect("read log buf").clone()).expect("utf8 logs");
        (out, logs)
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;

    use http::StatusCode;

    use super::{
        ensure_admin, ensure_admin_with_scope,
        test_support::{
            admin_cedar_state, capture_warn_logs_async, custom_root_admin_acl_json, login_user,
            no_root_acl_json,
        },
    };
    use crate::contract::policy::{
        ActionEnum,
        scope::{CanonicalPathPrefix, RequestScope},
    };

    #[tokio::test]
    async fn ensure_admin_off_preserves_legacy_verdict() {
        let acl = custom_root_admin_acl_json();
        let (_temp, state) = admin_cedar_state("off", None, Some(&acl)).await;

        assert!(
            ensure_admin(&state, &login_user("legacy-admin"))
                .await
                .is_ok(),
            "off mode must allow legacy UserGroup::admin member"
        );
        for denied in ["root-admin", "trans-admin", "sub-admin", "bob"] {
            let err = ensure_admin(&state, &login_user(denied))
                .await
                .expect_err("off mode must deny non-legacy-admin");
            assert_eq!(err.status(), StatusCode::FORBIDDEN, "for {denied}");
        }
    }

    #[tokio::test]
    async fn ensure_admin_shadow_uses_live_root_admins_and_logs_denial() {
        let acl = custom_root_admin_acl_json();
        let (_temp, state) = admin_cedar_state("shadow", None, Some(&acl)).await;
        let _ = ensure_admin(&state, &login_user("legacy-admin")).await;
        let (res, logs) = capture_warn_logs_async(|| async {
            ensure_admin(&state, &login_user("legacy-admin")).await
        })
        .await;
        assert_eq!(res.unwrap_err().status(), StatusCode::FORBIDDEN);
        assert!(logs.contains("authz_would_deny"));
        assert!(
            ensure_admin(&state, &login_user("root-admin"))
                .await
                .is_ok()
        );
        assert!(
            ensure_admin(&state, &login_user("trans-admin"))
                .await
                .is_ok()
        );
    }

    #[tokio::test]
    async fn ensure_admin_enforce_allows_direct_transitive_and_custom_root_admins() {
        let acl = custom_root_admin_acl_json();
        let (_temp, state) = admin_cedar_state("enforce", None, Some(&acl)).await;

        for allowed in ["root-admin", "trans-admin"] {
            assert!(
                ensure_admin(&state, &login_user(allowed)).await.is_ok(),
                "enforce mode must allow root admins member {allowed}"
            );
        }
    }

    #[tokio::test]
    async fn ensure_admin_enforce_denies_subrepo_admin_legacy_admin_and_normal_user() {
        let acl = custom_root_admin_acl_json();
        let (_temp, state) = admin_cedar_state("enforce", None, Some(&acl)).await;

        for denied in ["sub-admin", "legacy-admin", "bob"] {
            let err = ensure_admin(&state, &login_user(denied))
                .await
                .expect_err("enforce mode must deny non-root-admin");
            assert_eq!(err.status(), StatusCode::FORBIDDEN, "for {denied}");
        }
    }

    #[tokio::test]
    async fn ensure_admin_enforce_fails_closed_when_snapshot_or_root_missing() {
        let (_t1, no_snap_state) = admin_cedar_state("enforce", None, None).await;
        let err = ensure_admin(&no_snap_state, &login_user("root-admin"))
            .await
            .expect_err("missing SharedEntityStore snapshot must fail closed");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        let no_root = no_root_acl_json();
        let (_t2, no_root_state) = admin_cedar_state("enforce", None, Some(&no_root)).await;
        let err = ensure_admin(&no_root_state, &login_user("sub-admin"))
            .await
            .expect_err("snapshot missing Repository::\"/\" must fail closed");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn ensure_admin_with_scope_enforces_restricted_scope() {
        let acl = custom_root_admin_acl_json();
        let (_temp, state) = admin_cedar_state("enforce", None, Some(&acl)).await;

        // Scope lacking AddAdmin action must be denied 403.
        let wrong_action_scope = RequestScope::Restricted {
            allowed_actions: HashSet::from([ActionEnum::PushRepo]),
            allowed_path_prefixes: vec![CanonicalPathPrefix::new("/").expect("root prefix")],
        };
        let err = ensure_admin_with_scope(&state, &login_user("root-admin"), &wrong_action_scope)
            .await
            .expect_err("Restricted scope without AddAdmin must fail 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        // Scope lacking root "/" prefix must be denied 403.
        let subpath_scope = RequestScope::Restricted {
            allowed_actions: HashSet::from([ActionEnum::AddAdmin]),
            allowed_path_prefixes: vec![CanonicalPathPrefix::new("/sub").expect("sub prefix")],
        };
        let err = ensure_admin_with_scope(&state, &login_user("root-admin"), &subpath_scope)
            .await
            .expect_err("Restricted scope without root prefix must fail 403");
        assert_eq!(err.status(), StatusCode::FORBIDDEN);

        // Scope covering (AddAdmin, "/") must succeed for root admin.
        let root_admin_scope = RequestScope::Restricted {
            allowed_actions: HashSet::from([ActionEnum::AddAdmin]),
            allowed_path_prefixes: vec![CanonicalPathPrefix::new("/").expect("root prefix")],
        };
        assert!(
            ensure_admin_with_scope(&state, &login_user("root-admin"), &root_admin_scope)
                .await
                .is_ok(),
            "Restricted scope covering (AddAdmin, \"/\") must allow root admin"
        );
    }
}
