use axum::http::{HeaderMap, header::AUTHORIZATION};
use base64::{Engine, engine::general_purpose::STANDARD};

use crate::{
    ceres::oci::error::OciError,
    common::oci_name::valid_repository_component,
    config::{GitConfig, PushAuth, PushTokenConfig},
    contract::git_protocol::{lookup_push_token, token_covers_repo},
    jupiter::storage::user_storage::{AuthenticatedAccessToken, UserStorage},
};

#[derive(Debug, PartialEq, Eq)]
enum Credentials {
    Missing,
    Invalid,
    Token(String),
}

pub(crate) enum ResolvedCredentials<'a> {
    Missing,
    Invalid,
    Static(&'a PushTokenConfig),
    User(AuthenticatedAccessToken),
}

/// Parses OCI's supported credential formats.
///
/// Bearer credentials contain the token directly. For Basic credentials the
/// password is the token and the username is intentionally ignored.
pub fn token_from_authorization(headers: &HeaderMap) -> Option<String> {
    match credentials(headers) {
        Credentials::Token(token) => Some(token),
        Credentials::Missing | Credentials::Invalid => None,
    }
}

/// Allows a repository read when the anonymous-read, static-token, or
/// user-token policy permits it.
pub async fn authorize_repo_read(
    git: &GitConfig,
    user_storage: &UserStorage,
    headers: &HeaderMap,
    repo: &str,
) -> Result<(), OciError> {
    let resolved = resolve_credentials(git, user_storage, headers).await?;
    authorize_resolved_read(git, &resolved, repo)
}

/// Applies storage-only write policy to an OCI repository.
pub async fn authorize_repo_write(
    git: &GitConfig,
    user_storage: &UserStorage,
    headers: &HeaderMap,
    repo: &str,
) -> Result<(), OciError> {
    if matches!(git.push_auth, Some(PushAuth::None)) {
        return Ok(());
    }
    let resolved = resolve_credentials(git, user_storage, headers).await?;
    authorize_resolved_write(git, &resolved, repo)
}

/// Validates `/v2/` ping credentials without applying repository-level scope.
pub async fn registry_ping_allowed(
    git: &GitConfig,
    user_storage: &UserStorage,
    headers: &HeaderMap,
) -> Result<(), OciError> {
    match resolve_credentials(git, user_storage, headers).await? {
        ResolvedCredentials::Missing if git.anonymous_access => Ok(()),
        ResolvedCredentials::Missing | ResolvedCredentials::Invalid => Err(OciError::Unauthorized),
        ResolvedCredentials::Static(_) | ResolvedCredentials::User(_) => Ok(()),
    }
}

pub(crate) fn authorize_resolved_read(
    git: &GitConfig,
    resolved: &ResolvedCredentials<'_>,
    repo: &str,
) -> Result<(), OciError> {
    match resolved {
        ResolvedCredentials::Missing if git.anonymous_access => Ok(()),
        ResolvedCredentials::Missing | ResolvedCredentials::Invalid => Err(OciError::Unauthorized),
        ResolvedCredentials::Static(_) => Ok(()),
        ResolvedCredentials::User(user_token) => match git.push_auth {
            Some(PushAuth::Token) | None => {
                if user_token_covers_repo(user_token.username(), repo) {
                    Ok(())
                } else {
                    Err(OciError::Denied)
                }
            }
            Some(PushAuth::None) => Ok(()),
        },
    }
}

pub(crate) fn authorize_resolved_write(
    git: &GitConfig,
    resolved: &ResolvedCredentials<'_>,
    repo: &str,
) -> Result<(), OciError> {
    match git.push_auth {
        Some(PushAuth::None) => Ok(()),
        Some(PushAuth::Token) => match resolved {
            ResolvedCredentials::Missing | ResolvedCredentials::Invalid => {
                Err(OciError::Unauthorized)
            }
            ResolvedCredentials::Static(token) => {
                let repo_path = format!("/{repo}");
                if token_covers_repo(token, &repo_path) {
                    Ok(())
                } else {
                    Err(OciError::Denied)
                }
            }
            ResolvedCredentials::User(user_token) => {
                if user_token_covers_repo(user_token.username(), repo) {
                    Ok(())
                } else {
                    Err(OciError::Denied)
                }
            }
        },
        None => match resolved {
            ResolvedCredentials::Missing | ResolvedCredentials::Invalid => {
                Err(OciError::Unauthorized)
            }
            ResolvedCredentials::Static(_) => Err(OciError::Unauthorized),
            ResolvedCredentials::User(user_token) => {
                if user_token_covers_repo(user_token.username(), repo) {
                    Ok(())
                } else {
                    Err(OciError::Denied)
                }
            }
        },
    }
}

fn user_token_covers_repo(username: &str, repo: &str) -> bool {
    valid_repository_component(username) && repo.split('/').next() == Some(username)
}

pub(crate) async fn resolve_credentials<'a>(
    git: &'a GitConfig,
    user_storage: &UserStorage,
    headers: &HeaderMap,
) -> Result<ResolvedCredentials<'a>, OciError> {
    match credentials(headers) {
        Credentials::Missing => Ok(ResolvedCredentials::Missing),
        Credentials::Invalid => Ok(ResolvedCredentials::Invalid),
        Credentials::Token(secret) => {
            if let Some(static_token) = lookup_push_token(&git.push_tokens, &secret) {
                return Ok(ResolvedCredentials::Static(static_token));
            }
            match user_storage.authenticate_traces_access_token(&secret).await {
                Ok(Some(user_token)) => Ok(ResolvedCredentials::User(user_token)),
                Ok(None) => Err(OciError::Unauthorized),
                Err(err) => {
                    tracing::error!(error = %err, "OCI access token lookup failed");
                    Err(OciError::Unauthorized)
                }
            }
        }
    }
}

fn credentials(headers: &HeaderMap) -> Credentials {
    let Some(value) = headers.get(AUTHORIZATION) else {
        return Credentials::Missing;
    };
    let Ok(value) = value.to_str() else {
        return Credentials::Invalid;
    };

    if let Some(token) = value
        .strip_prefix("Bearer ")
        .or_else(|| value.strip_prefix("bearer "))
    {
        let token = token.trim();
        return if !token.is_empty() {
            Credentials::Token(token.to_owned())
        } else {
            Credentials::Invalid
        };
    }

    let Some(encoded) = value
        .strip_prefix("Basic ")
        .or_else(|| value.strip_prefix("basic "))
    else {
        return Credentials::Invalid;
    };
    let Ok(decoded) = STANDARD.decode(encoded.trim()) else {
        return Credentials::Invalid;
    };
    let Ok(decoded) = String::from_utf8(decoded) else {
        return Credentials::Invalid;
    };
    let Some((_, password)) = decoded.split_once(':') else {
        return Credentials::Invalid;
    };
    if !password.is_empty() {
        Credentials::Token(password.to_owned())
    } else {
        Credentials::Invalid
    }
}

#[cfg(test)]
mod tests {
    use std::{
        io::Write,
        sync::{
            Arc, Mutex,
            atomic::{AtomicUsize, Ordering},
        },
    };

    use axum::http::{HeaderMap, HeaderValue, header::AUTHORIZATION};
    use base64::{Engine, engine::general_purpose::STANDARD};
    use sea_orm::{ActiveModelTrait, Database, Set};
    use tracing::instrument::WithSubscriber;

    use super::{
        authorize_repo_read, authorize_repo_write, registry_ping_allowed, token_from_authorization,
    };
    use crate::{
        callisto::access_token,
        ceres::oci::error::OciError,
        config::{GitConfig, PushAuth, PushTokenConfig},
        jupiter::{
            migration::apply_migrations,
            storage::{
                base_storage::{BaseStorage, StorageConnector},
                user_storage::UserStorage,
            },
            tests::{
                TestSchemaGuard, test_blank_db_connection, test_db_config, test_db_connection,
            },
        },
    };

    fn token_git(anonymous_access: bool) -> GitConfig {
        GitConfig {
            anonymous_access,
            push_auth: Some(PushAuth::Token),
            push_tokens: vec![PushTokenConfig {
                name: "ci".to_owned(),
                token: "secret".to_owned(),
                paths: Some(vec!["/team".to_owned()]),
            }],
            ssh_receive_pack: Some(false),
        }
    }

    fn bearer(token: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!("Bearer {token}")).expect("header"),
        );
        headers
    }

    fn basic(username: &str, password: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!(
                "Basic {}",
                STANDARD.encode(format!("{username}:{password}"))
            ))
            .expect("header"),
        );
        headers
    }

    async fn user_storage_fixture() -> (tempfile::TempDir, UserStorage) {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.expect("apply migrations");
        (
            temp,
            UserStorage {
                base: BaseStorage::new(Arc::new(db)),
            },
        )
    }

    async fn counted_user_storage_fixture() -> (
        tempfile::TempDir,
        TestSchemaGuard,
        UserStorage,
        Arc<AtomicUsize>,
    ) {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let (db_config, schema) = test_db_config(temp.path()).await;
        let mut db = Database::connect(&db_config.db_url)
            .await
            .expect("connect test db");
        apply_migrations(&db, true).await.expect("apply migrations");
        let query_count = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&query_count);
        db.set_metric_callback(move |_| {
            counter.fetch_add(1, Ordering::SeqCst);
        });
        (
            temp,
            schema,
            UserStorage {
                base: BaseStorage::new(Arc::new(db)),
            },
            query_count,
        )
    }

    async fn insert_access_token(storage: &UserStorage, id: i64, username: &str, token: &str) {
        access_token::ActiveModel {
            id: Set(id),
            username: Set(username.into()),
            token: Set(token.into()),
            created_at: Set(chrono::Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(storage.get_connection())
        .await
        .expect("insert access_token");
    }

    #[derive(Clone)]
    struct CapturedLogs(Arc<Mutex<Vec<u8>>>);

    impl Write for CapturedLogs {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().expect("lock").extend_from_slice(bytes);
            Ok(bytes.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    #[tokio::test]
    async fn auth_matrix() {
        let (_temp, user_storage) = user_storage_fixture().await;
        let no_headers = HeaderMap::new();
        let git = token_git(true);
        assert!(
            authorize_repo_read(&git, &user_storage, &no_headers, "team/image")
                .await
                .is_ok()
        );
        assert!(
            registry_ping_allowed(&git, &user_storage, &no_headers)
                .await
                .is_ok()
        );
        assert_eq!(
            authorize_repo_write(&git, &user_storage, &no_headers, "team/image").await,
            Err(OciError::Unauthorized)
        );
        assert_eq!(
            authorize_repo_write(&git, &user_storage, &bearer("secret"), "other/image").await,
            Err(OciError::Denied)
        );
        assert!(
            authorize_repo_write(&git, &user_storage, &bearer("secret"), "team/image")
                .await
                .is_ok()
        );

        let closed = token_git(false);
        assert_eq!(
            authorize_repo_read(&closed, &user_storage, &no_headers, "team/image").await,
            Err(OciError::Unauthorized)
        );
        assert!(
            authorize_repo_read(&closed, &user_storage, &bearer("secret"), "team/image")
                .await
                .is_ok()
        );
        assert_eq!(
            registry_ping_allowed(&git, &user_storage, &bearer("wrong")).await,
            Err(OciError::Unauthorized)
        );

        let basic_headers = basic("any-user", "secret");
        assert_eq!(
            token_from_authorization(&basic_headers).as_deref(),
            Some("secret")
        );

        let no_auth = GitConfig {
            push_auth: Some(PushAuth::None),
            ..GitConfig::default()
        };
        assert!(
            authorize_repo_write(&no_auth, &user_storage, &no_headers, "any/image")
                .await
                .is_ok()
        );
    }

    #[tokio::test]
    async fn user_token_ping_accepts_single_row() {
        let (_temp, user_storage) = user_storage_fixture().await;
        let valid_secret = "ocr01-valid-user-token";
        insert_access_token(&user_storage, 1001, "alice", valid_secret).await;

        // AC1: anonymous_access=false & push_auth=token, single row with non-empty username -> 200
        let closed = token_git(false);
        assert!(
            registry_ping_allowed(&closed, &user_storage, &bearer(valid_secret))
                .await
                .is_ok()
        );
        assert!(
            registry_ping_allowed(&closed, &user_storage, &basic("ignored-user", valid_secret))
                .await
                .is_ok()
        );

        // AC3: anonymous_access=true & unmatched secret -> 401
        let open = token_git(true);
        assert_eq!(
            registry_ping_allowed(&open, &user_storage, &bearer("no-such-token")).await,
            Err(OciError::Unauthorized)
        );
        assert_eq!(
            registry_ping_allowed(&open, &user_storage, &basic("alice", "no-such-token")).await,
            Err(OciError::Unauthorized)
        );

        // Duplicate rows and empty username fail closed as 401.
        insert_access_token(&user_storage, 1002, "bob", "ocr01-duplicate-token").await;
        insert_access_token(&user_storage, 1003, "carol", "ocr01-duplicate-token").await;
        assert_eq!(
            registry_ping_allowed(&open, &user_storage, &bearer("ocr01-duplicate-token")).await,
            Err(OciError::Unauthorized)
        );
        insert_access_token(&user_storage, 1004, "", "ocr01-empty-user-token").await;
        assert_eq!(
            registry_ping_allowed(&open, &user_storage, &bearer("ocr01-empty-user-token")).await,
            Err(OciError::Unauthorized)
        );

        // Deleting the token row makes the secret unmatched -> 401.
        user_storage
            .delete_token("alice".to_owned(), 1001)
            .await
            .expect("delete token");
        assert_eq!(
            registry_ping_allowed(&closed, &user_storage, &bearer(valid_secret)).await,
            Err(OciError::Unauthorized)
        );
        assert_eq!(
            registry_ping_allowed(&open, &user_storage, &bearer(valid_secret)).await,
            Err(OciError::Unauthorized)
        );
    }

    #[tokio::test]
    async fn user_token_denied_until_scope() {
        let (_temp, _schema, user_storage, query_count) = counted_user_storage_fixture().await;
        let user_secret = "ocr01-scoped-user-token";
        insert_access_token(&user_storage, 2001, "alice", user_secret).await;
        // Also seed the same secret as the static push token to verify static precedence skips DB.
        insert_access_token(&user_storage, 2002, "shadow", "secret").await;

        let token_mode = token_git(false);
        let token_open = token_git(true);
        let none_mode = GitConfig {
            anonymous_access: false,
            push_auth: Some(PushAuth::None),
            push_tokens: vec![PushTokenConfig {
                name: "ci".to_owned(),
                token: "secret".to_owned(),
                paths: Some(vec!["/team".to_owned()]),
            }],
            ssh_receive_pack: Some(false),
        };

        // AC2: static push token hit performs zero access_token queries.
        query_count.store(0, Ordering::SeqCst);
        assert!(
            registry_ping_allowed(&token_mode, &user_storage, &bearer("secret"))
                .await
                .is_ok()
        );
        assert!(
            authorize_repo_read(&token_mode, &user_storage, &bearer("secret"), "team/app")
                .await
                .is_ok()
        );
        assert!(
            authorize_repo_write(&token_mode, &user_storage, &bearer("secret"), "team/app")
                .await
                .is_ok()
        );
        assert_eq!(
            query_count.load(Ordering::SeqCst),
            0,
            "static push token match must not query access_token"
        );

        // AC4: database lookup error on GET /v2/ returns 401 and does not log the secret.
        let blank_temp = tempfile::TempDir::new().expect("blank temp dir");
        let blank_db = test_blank_db_connection(blank_temp.path()).await;
        let broken_storage = UserStorage {
            base: BaseStorage::new(Arc::new(blank_db)),
        };
        let leaked_sentinel = "ocr01-sentinel-secret-do-not-log";
        let captured = Arc::new(Mutex::new(Vec::new()));
        let writer = CapturedLogs(Arc::clone(&captured));
        let subscriber = tracing_subscriber::fmt()
            .with_ansi(false)
            .with_writer(move || writer.clone())
            .finish();
        let err_closed =
            registry_ping_allowed(&token_mode, &broken_storage, &bearer(leaked_sentinel))
                .with_subscriber(subscriber)
                .await;
        assert_eq!(err_closed, Err(OciError::Unauthorized));
        assert_eq!(
            registry_ping_allowed(&token_open, &broken_storage, &bearer(leaked_sentinel)).await,
            Err(OciError::Unauthorized)
        );
        let logs = String::from_utf8(captured.lock().expect("lock").clone()).expect("utf8 logs");
        assert!(
            !logs.contains(leaked_sentinel),
            "DB error logs must never contain the token secret"
        );

        // AC5: push_auth=none allows writes even with an invalid/unmatched secret.
        query_count.store(0, Ordering::SeqCst);
        assert!(
            authorize_repo_write(
                &none_mode,
                &user_storage,
                &bearer("invalid-secret"),
                "any/app"
            )
            .await
            .is_ok()
        );
        assert_eq!(
            query_count.load(Ordering::SeqCst),
            0,
            "push_auth=none write must not inspect credentials or query access_token"
        );

        // OCR-03: push_auth=token scopes user token reads and writes to
        // repositories whose first path segment equals the username; other
        // segments remain DENIED.
        assert!(
            authorize_repo_read(
                &token_mode,
                &user_storage,
                &bearer(user_secret),
                "alice/app"
            )
            .await
            .is_ok()
        );
        assert_eq!(
            authorize_repo_read(
                &token_mode,
                &user_storage,
                &bearer(user_secret),
                "other/app"
            )
            .await,
            Err(OciError::Denied)
        );

        assert!(
            authorize_repo_write(
                &token_mode,
                &user_storage,
                &bearer(user_secret),
                "alice/app"
            )
            .await
            .is_ok()
        );
        assert_eq!(
            authorize_repo_write(
                &token_mode,
                &user_storage,
                &bearer(user_secret),
                "other/app"
            )
            .await,
            Err(OciError::Denied)
        );

        // Non-canonical usernames (uppercase or containing `/`) fail closed as DENIED.
        insert_access_token(&user_storage, 2003, "Alice", "ocr03-uppercase-user-token").await;
        insert_access_token(&user_storage, 2004, "alice/team", "ocr03-slash-user-token").await;
        assert_eq!(
            authorize_repo_write(
                &token_mode,
                &user_storage,
                &bearer("ocr03-uppercase-user-token"),
                "alice/app"
            )
            .await,
            Err(OciError::Denied)
        );
        assert_eq!(
            authorize_repo_write(
                &token_mode,
                &user_storage,
                &bearer("ocr03-slash-user-token"),
                "alice/team/app"
            )
            .await,
            Err(OciError::Denied)
        );

        // OCR-03: push_auth=none does not scope valid user token repository reads.
        assert!(
            authorize_repo_read(&none_mode, &user_storage, &bearer(user_secret), "alice/app")
                .await
                .is_ok()
        );
        assert!(
            authorize_repo_read(&none_mode, &user_storage, &bearer(user_secret), "other/app")
                .await
                .is_ok()
        );
        assert!(
            query_count.load(Ordering::SeqCst) > 0,
            "user token lookups must exercise the query counter"
        );
    }
}
