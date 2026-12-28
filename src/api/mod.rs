use std::{
    path::{Path, PathBuf},
    sync::Arc,
};

use axum::extract::FromRef;

use crate::{
    api::oauth::api_store::BrowserSessionStore,
    ceres::{
        api_service::{
            ApiHandler, cache::GitObjectCache, import_api_service::ImportApiService,
            mono_api_service::MonoApiService, state::ProtocolApiState,
        },
        protocol::repo::Repo,
    },
    common::errors::ProtocolError,
    contract::policy::entitystore::{EntityStore, SharedEntityStore},
    jupiter::{
        service::webhook_service::WebhookService,
        storage::{
            Storage, cl_storage::ClStorage, conversation_storage::ConversationStorage,
            gpg_storage::GpgStorage, issue_storage::IssueStorage, user_storage::UserStorage,
            webhook_storage::WebhookStorage,
        },
    },
};
pub mod api_common;
pub mod api_doc;
pub mod api_router;
pub mod api_write_auth;
pub mod oauth;
pub mod router;

#[derive(Clone)]
pub struct MonoApiServiceState {
    pub storage: Storage,
    pub session_store: BrowserSessionStore,
    pub git_object_cache: Arc<GitObjectCache>,
    pub listen_addr: String,
    pub entity_store: Arc<SharedEntityStore>,
}

impl FromRef<MonoApiServiceState> for BrowserSessionStore {
    fn from_ref(state: &MonoApiServiceState) -> Self {
        state.session_store.clone()
    }
}

impl FromRef<MonoApiServiceState> for UserStorage {
    fn from_ref(state: &MonoApiServiceState) -> Self {
        state.storage.user_storage()
    }
}

impl FromRef<MonoApiServiceState> for EntityStore {
    fn from_ref(state: &MonoApiServiceState) -> Self {
        // The guard consumes the shared snapshot's store; empty when not built
        // (off mode). UN-08 switches the guard to the three-state helper.
        state
            .entity_store
            .snapshot()
            .map(|s| s.store().clone())
            .unwrap_or_default()
    }
}

impl From<&MonoApiServiceState> for MonoApiService {
    fn from(state: &MonoApiServiceState) -> Self {
        MonoApiService {
            storage: state.storage.clone(),
            git_object_cache: state.git_object_cache.clone(),
        }
    }
}

impl FromRef<MonoApiServiceState> for ProtocolApiState {
    fn from_ref(state: &MonoApiServiceState) -> ProtocolApiState {
        ProtocolApiState {
            storage: state.storage.clone(),
            git_object_cache: state.git_object_cache.clone(),
            entity_store: state.entity_store.clone(),
        }
    }
}

impl MonoApiServiceState {
    fn monorepo(&self) -> MonoApiService {
        self.into()
    }

    fn issue_stg(&self) -> IssueStorage {
        self.storage.issue_storage()
    }

    fn gpg_stg(&self) -> GpgStorage {
        self.storage.gpg_storage()
    }

    fn cl_stg(&self) -> ClStorage {
        self.storage.cl_storage()
    }

    fn user_stg(&self) -> UserStorage {
        self.storage.user_storage()
    }

    fn conv_stg(&self) -> ConversationStorage {
        self.storage.conversation_storage()
    }

    fn webhook_stg(&self) -> WebhookStorage {
        self.storage.webhook_storage()
    }

    fn webhook_svc(&self) -> WebhookService {
        self.storage.webhook_service.clone()
    }

    async fn api_handler(&self, path: &Path) -> Result<Box<dyn ApiHandler>, ProtocolError> {
        // Normalize path to ensure it has a root component
        let path = if path.has_root() {
            path.to_path_buf()
        } else {
            PathBuf::from("/").join(path)
        };

        let import_dir = self.storage.config().monorepo.import_dir.clone();
        if path.starts_with(&import_dir)
            && path != import_dir
            && let Some(model) = self
                .storage
                .git_db_storage()
                .find_git_repo_like_path(path.to_str().unwrap())
                .await
                .unwrap()
        {
            let repo: Repo = model.into();
            return Ok(Box::new(ImportApiService {
                storage: self.storage.clone(),
                repo,
                git_object_cache: self.git_object_cache.clone(),
            }));
        }
        let ret: Box<dyn ApiHandler> = Box::<MonoApiService>::new(self.into());

        // Rust-analyzer cannot infer the type of `ret` correctly and always reports an error.
        // Use `.into()` to workaround this issue.
        #[allow(clippy::useless_conversion)]
        Ok(ret.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        api::oauth::api_store::CountingSessionStore,
        jupiter::tests::{test_redis_manager, test_storage},
    };

    #[tokio::test]
    async fn k8s_readiness_no_memory_store() -> anyhow::Result<()> {
        let dir = tempfile::tempdir()?;
        let store = CountingSessionStore::new(vec![Ok(None)]);
        let state = MonoApiServiceState {
            storage: test_storage(dir.path()).await,
            session_store: BrowserSessionStore::Counting(store.clone()),
            git_object_cache: Arc::new(GitObjectCache {
                connection: test_redis_manager().await,
                prefix: String::new(),
            }),
            listen_addr: "127.0.0.1".to_owned(),
            entity_store: Arc::new(SharedEntityStore::new()),
        };

        let extracted = BrowserSessionStore::from_ref(&state);
        assert!(extracted.load_user(None).await?.is_none());
        assert_eq!(store.call_count(), 1);
        Ok(())
    }
}
