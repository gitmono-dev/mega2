use std::ops::Deref;

use chrono::Utc;
use sea_orm::{
    ActiveModelTrait,
    ActiveValue::Set,
    ColumnTrait, ConnectionTrait, EntityTrait, QueryFilter, QuerySelect,
    prelude::DateTimeWithTimeZone,
    sea_query::{Expr, Value as SeaValue},
};

use crate::{
    callisto::{
        audit_logs,
        sea_orm_active_enums::{ActorTypeEnum, AuditActionEnum, TargetTypeEnum},
    },
    common::errors::MegaError,
    jupiter::{
        storage::base_storage::{BaseStorage, StorageConnector},
        utils::id_generator,
    },
};

#[derive(Clone)]
pub struct AuditStorage {
    pub base: BaseStorage,
}

impl Deref for AuditStorage {
    type Target = BaseStorage;

    fn deref(&self) -> &Self::Target {
        &self.base
    }
}

impl AuditStorage {
    /// Write an audit log entry for a given actor and target.
    ///
    /// `metadata` is stored as JSON for flexible, structured details per action.
    pub async fn log_audit(
        &self,
        actor_id: i64,
        actor_type: ActorTypeEnum,
        action: AuditActionEnum,
        target_type: TargetTypeEnum,
        target_id: i64,
        metadata: Option<serde_json::Value>,
    ) -> Result<audit_logs::Model, MegaError> {
        Self::log_audit_in_txn(
            self.get_connection(),
            actor_id,
            actor_type,
            action,
            target_type,
            target_id,
            metadata,
        )
        .await
    }

    /// [`Self::log_audit`] on a caller-supplied connection or transaction, so
    /// the audit row commits or rolls back with the write it records
    /// (plan-20260923 ADR-FU-08 item 1, ADR-FU-09 item 3).
    pub async fn log_audit_in_txn<C: ConnectionTrait>(
        conn: &C,
        actor_id: i64,
        actor_type: ActorTypeEnum,
        action: AuditActionEnum,
        target_type: TargetTypeEnum,
        target_id: i64,
        metadata: Option<serde_json::Value>,
    ) -> Result<audit_logs::Model, MegaError> {
        let created_at: DateTimeWithTimeZone = Utc::now().into();
        let model = audit_logs::ActiveModel {
            id: Set(id_generator::try_next_id()?),
            actor_id: Set(actor_id),
            actor_type: Set(actor_type),
            action: Set(action),
            target_type: Set(target_type),
            target_id: Set(target_id),
            metadata: Set(metadata),
            created_at: Set(created_at),
        };

        let inserted = model.insert(conn).await?;
        Ok(inserted)
    }

    /// Persist a strongly-typed `spb.audit.v1` dual-principal delegated-bot audit
    /// entry outside a caller transaction (`SPB-06`, e.g., outermost `403` deny).
    /// Fails with `Err` (never panics) if the underlying connection is disconnected.
    pub async fn log_bot_audit(
        &self,
        action: AuditActionEnum,
        target_id: i64,
        event: &BotAuditEvent,
    ) -> Result<audit_logs::Model, MegaError> {
        let conn = self.get_connection();
        conn.ping().await?;
        Self::log_bot_audit_in_txn(conn, action, target_id, event).await
    }

    /// Persist a strongly-typed `spb.audit.v1` dual-principal delegated-bot audit
    /// entry inside a caller-supplied SeaORM transaction (`SPB-06`), guaranteeing
    /// atomic commit/rollback with the accompanying CL collaboration write.
    pub async fn log_bot_audit_in_txn<C: ConnectionTrait>(
        conn: &C,
        action: AuditActionEnum,
        target_id: i64,
        event: &BotAuditEvent,
    ) -> Result<audit_logs::Model, MegaError> {
        event.validate_safe()?;
        #[cfg(test)]
        if let Some(cl_link) = event.cl_link.as_deref()
            && test_fault_injection::take_cl_link_failure(cl_link)
        {
            return Err(MegaError::Other(format!(
                "injected bot audit failure for cl_link={cl_link}"
            )));
        }
        let metadata = event.to_metadata_json()?;
        Self::log_audit_in_txn(
            conn,
            0,
            ActorTypeEnum::Bot,
            action,
            TargetTypeEnum::Repository,
            target_id,
            Some(metadata),
        )
        .await
    }

    /// Record that ImportRepo `repo_id` is mounted at `path` (its first
    /// successful attach), in the attach transaction (ADR-FU-08 item 1).
    pub async fn log_import_repo_attach_in_txn<C: ConnectionTrait>(
        conn: &C,
        repo_id: i64,
        path: &str,
    ) -> Result<audit_logs::Model, MegaError> {
        Self::log_audit_in_txn(
            conn,
            // Reserved actor: storage-only has no numeric user id.
            0,
            ActorTypeEnum::Human,
            AuditActionEnum::Create,
            TargetTypeEnum::Repository,
            repo_id,
            Some(serde_json::json!({
                "kind": IMPORT_REPO_ATTACH_KIND,
                "path": path,
            })),
        )
        .await
    }

    /// Whether ImportRepo `repo_id` has a mount provenance record for `path`.
    pub async fn has_import_repo_attach_in_txn<C: ConnectionTrait>(
        conn: &C,
        repo_id: i64,
        path: &str,
    ) -> Result<bool, MegaError> {
        let found: Option<i64> = Self::import_repo_attach_query(repo_id, path)
            .into_tuple()
            .one(conn)
            .await?;
        Ok(found.is_some())
    }

    /// The provenance lookup: `idx_audit_logs_target` narrows it to one
    /// repository's audit rows (its lifecycle events: at most one attach record
    /// per path, plus the cleanup phases), the metadata match runs in the
    /// database (PostgreSQL `->>`) and one row is enough.
    fn import_repo_attach_query(repo_id: i64, path: &str) -> sea_orm::Select<audit_logs::Entity> {
        audit_logs::Entity::find()
            .select_only()
            .column(audit_logs::Column::Id)
            .filter(audit_logs::Column::TargetType.eq(TargetTypeEnum::Repository))
            .filter(audit_logs::Column::TargetId.eq(repo_id))
            .filter(audit_logs::Column::Action.eq(AuditActionEnum::Create))
            .filter(Expr::cust_with_values(
                r#"(metadata ->> 'kind') = $1 AND (metadata ->> 'path') = $2"#,
                [
                    SeaValue::String(Some(IMPORT_REPO_ATTACH_KIND.to_owned())),
                    SeaValue::String(Some(path.to_owned())),
                ],
            ))
            .limit(1)
    }
}

/// `metadata.kind` of an ImportRepo mount provenance record.
pub const IMPORT_REPO_ATTACH_KIND: &str = "import_repo.attach";
/// `audit_logs.metadata.kind` of an ImportRepo cleanup (plan-20260923
/// ADR-FU-09 item 3); `phase` tells `detached` from `swept`.
pub const IMPORT_REPO_REMOVE_KIND: &str = "import_repo.remove";
/// Fixed schema identifier for delegated-bot dual-principal audit events (`SPB-06`).
pub const BOT_AUDIT_SCHEMA_KIND: &str = "spb.audit.v1";
/// `target_kind` discriminator for CL write audit rows stored with `TargetTypeEnum::Repository`.
pub const BOT_AUDIT_TARGET_KIND_CL: &str = "change_list";
/// Maximum per-field byte length permitted inside `BotAuditEvent` (prevents transcript payloads).
const BOT_AUDIT_MAX_FIELD_BYTES: usize = 512;

/// Strongly-typed `spb.audit.v1` JSON payload persisted in `audit_logs.metadata`
/// for delegated-bot CL collaboration writes and verified `403` denials (`SPB-06`).
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct BotAuditEvent {
    pub schema: String,
    pub bot_id: String,
    pub bot_slug: String,
    pub delegator_username: String,
    pub grant_id: String,
    pub jti: String,
    pub action: String,
    pub method: String,
    pub path: String,
    pub outcome: String,
    pub reason: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub target_kind: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cl_link: Option<String>,
}

impl BotAuditEvent {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        bot_id: impl Into<String>,
        bot_slug: impl Into<String>,
        delegator_username: impl Into<String>,
        grant_id: impl Into<String>,
        jti: impl Into<String>,
        action: impl Into<String>,
        method: impl Into<String>,
        path: impl Into<String>,
        outcome: impl Into<String>,
        reason: impl Into<String>,
    ) -> Result<Self, MegaError> {
        let event = Self {
            schema: BOT_AUDIT_SCHEMA_KIND.to_string(),
            bot_id: bot_id.into(),
            bot_slug: bot_slug.into(),
            delegator_username: delegator_username.into(),
            grant_id: grant_id.into(),
            jti: jti.into(),
            action: action.into(),
            method: method.into(),
            path: path.into(),
            outcome: outcome.into(),
            reason: reason.into(),
            target_kind: None,
            cl_link: None,
        };
        event.validate_safe()?;
        Ok(event)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn new_cl_write(
        bot_id: impl Into<String>,
        bot_slug: impl Into<String>,
        delegator_username: impl Into<String>,
        grant_id: impl Into<String>,
        jti: impl Into<String>,
        action: impl Into<String>,
        method: impl Into<String>,
        path: impl Into<String>,
        outcome: impl Into<String>,
        reason: impl Into<String>,
        cl_link: impl Into<String>,
    ) -> Result<Self, MegaError> {
        let link = cl_link.into();
        if link.trim().is_empty() {
            return Err(MegaError::Other(
                "BotAuditEvent cl_link must be non-empty for CL writes".to_string(),
            ));
        }
        let event = Self {
            schema: BOT_AUDIT_SCHEMA_KIND.to_string(),
            bot_id: bot_id.into(),
            bot_slug: bot_slug.into(),
            delegator_username: delegator_username.into(),
            grant_id: grant_id.into(),
            jti: jti.into(),
            action: action.into(),
            method: method.into(),
            path: path.into(),
            outcome: outcome.into(),
            reason: reason.into(),
            target_kind: Some(BOT_AUDIT_TARGET_KIND_CL.to_string()),
            cl_link: Some(link),
        };
        event.validate_safe()?;
        Ok(event)
    }

    /// Enforce `spb.audit.v1` schema invariants and reject JWT, secret, or
    /// transcript payloads at the construction and persistence boundary.
    pub fn validate_safe(&self) -> Result<(), MegaError> {
        if self.schema != BOT_AUDIT_SCHEMA_KIND {
            return Err(MegaError::Other(format!(
                "BotAuditEvent schema must be {BOT_AUDIT_SCHEMA_KIND}"
            )));
        }
        let required = [
            ("bot_id", self.bot_id.as_str()),
            ("bot_slug", self.bot_slug.as_str()),
            ("delegator_username", self.delegator_username.as_str()),
            ("grant_id", self.grant_id.as_str()),
            ("jti", self.jti.as_str()),
            ("action", self.action.as_str()),
            ("method", self.method.as_str()),
            ("path", self.path.as_str()),
            ("outcome", self.outcome.as_str()),
            ("reason", self.reason.as_str()),
        ];
        for (name, value) in required {
            if value.trim().is_empty() {
                return Err(MegaError::Other(format!(
                    "BotAuditEvent field '{name}' must be non-empty"
                )));
            }
            check_no_sensitive_material(name, value)?;
        }
        if let Some(target_kind) = self.target_kind.as_deref() {
            if target_kind.trim().is_empty() {
                return Err(MegaError::Other(
                    "BotAuditEvent target_kind must be non-empty when present".to_string(),
                ));
            }
            check_no_sensitive_material("target_kind", target_kind)?;
        }
        if let Some(cl_link) = self.cl_link.as_deref() {
            if cl_link.trim().is_empty() {
                return Err(MegaError::Other(
                    "BotAuditEvent cl_link must be non-empty when present".to_string(),
                ));
            }
            check_no_sensitive_material("cl_link", cl_link)?;
        }
        Ok(())
    }

    pub fn to_metadata_json(&self) -> Result<serde_json::Value, MegaError> {
        self.validate_safe()?;
        serde_json::to_value(self)
            .map_err(|err| MegaError::Other(format!("failed to serialize BotAuditEvent: {err}")))
    }
}

fn check_no_sensitive_material(field: &str, value: &str) -> Result<(), MegaError> {
    if value.len() > BOT_AUDIT_MAX_FIELD_BYTES {
        return Err(MegaError::Other(format!(
            "BotAuditEvent field '{field}' exceeds {BOT_AUDIT_MAX_FIELD_BYTES} bytes"
        )));
    }
    if value.contains('\0') {
        return Err(MegaError::Other(format!(
            "BotAuditEvent field '{field}' contains NUL byte"
        )));
    }
    let lower = value.to_ascii_lowercase();
    let blocked_markers = [
        "bearer ",
        "hmac_secret",
        "previous_hmac_secret",
        "x-mega-service-assertion",
        "-----begin ",
        "transcript_text",
        "raw_transcript",
    ];
    for marker in blocked_markers {
        if lower.contains(marker) {
            return Err(MegaError::Other(format!(
                "BotAuditEvent field '{field}' contains prohibited sensitive material"
            )));
        }
    }
    // Block JWT-shaped tokens (`eyJ<header>.<payload>.<signature>`).
    for token in value.split_whitespace() {
        let parts: Vec<&str> = token.split('.').collect();
        if parts.len() == 3
            && parts[0].starts_with("eyJ")
            && parts.iter().all(|seg| !seg.is_empty())
        {
            return Err(MegaError::Other(format!(
                "BotAuditEvent field '{field}' contains prohibited JWT token"
            )));
        }
    }
    Ok(())
}

#[cfg(test)]
pub(crate) mod test_fault_injection {
    use std::{
        collections::HashSet,
        sync::{Mutex, OnceLock},
    };

    fn armed_links() -> &'static Mutex<HashSet<String>> {
        static LINKS: OnceLock<Mutex<HashSet<String>>> = OnceLock::new();
        LINKS.get_or_init(|| Mutex::new(HashSet::new()))
    }

    pub(crate) fn arm_cl_link_failure(cl_link: &str) {
        if let Ok(mut guard) = armed_links().lock() {
            guard.insert(cl_link.to_string());
        }
    }

    pub(crate) fn take_cl_link_failure(cl_link: &str) -> bool {
        if let Ok(mut guard) = armed_links().lock() {
            guard.remove(cl_link)
        } else {
            false
        }
    }
}

// Run lease-loss regressions in their own process so the global worker stays isolated.
#[cfg(test)]
pub(crate) async fn isolated_expired_worker() -> bool {
    use crate::jupiter::redis::snowflake_worker::tests::{PrivateRedis, install_expired_worker};
    const CHILD: &str = "MEGA2_TEST_EXPIRED_STORAGE_WORKER";
    if let Ok(address) = std::env::var(CHILD) {
        let addr = address.parse::<std::net::SocketAddr>().unwrap();
        assert!(addr.ip().is_loopback());
        let client = redis::Client::open(format!("redis://{addr}")).unwrap();
        install_expired_worker(&client).await;
        return true;
    }
    let server = PrivateRedis::initialized().await;
    let output = tokio::process::Command::new(std::env::current_exe().unwrap())
        .args([std::thread::current().name().unwrap(), "--exact"])
        .env(CHILD, server.url.strip_prefix("redis://").unwrap())
        .output()
        .await
        .unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        output.status.success() && stdout.contains("1 passed;"),
        "{stdout}"
    );
    false
}

#[cfg(test)]
mod tests {
    use sea_orm::{DbBackend, QueryTrait, Statement, TransactionTrait};

    use super::*;

    #[tokio::test]
    async fn k8s_readiness_fenced_ids() {
        if !isolated_expired_worker().await {
            return;
        }
        let temp = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .unwrap();
        let txn = db.begin().await.unwrap();
        let result = AuditStorage::log_audit_in_txn(
            &txn,
            0,
            ActorTypeEnum::Human,
            AuditActionEnum::Delete,
            TargetTypeEnum::Repository,
            7,
            Some(serde_json::json!({"kind":"import_repo.remove","phase":"swept"})),
        )
        .await;
        assert!(
            matches!(result, Err(MegaError::Other(message)) if message == "Snowflake worker lease unavailable")
        );
        assert!(
            audit_logs::Entity::find()
                .one(&txn)
                .await
                .unwrap()
                .is_none()
        );
        txn.rollback().await.unwrap();
    }

    #[tokio::test]
    async fn log_audit_in_txn_rolls_back() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        let audit = storage.audit_storage();
        let conn = audit.get_connection();

        let txn = conn.begin().await.unwrap();
        AuditStorage::log_import_repo_attach_in_txn(&txn, 7, "/third-party/x")
            .await
            .unwrap();
        assert!(
            AuditStorage::has_import_repo_attach_in_txn(&txn, 7, "/third-party/x")
                .await
                .unwrap()
        );
        txn.rollback().await.unwrap();
        assert!(
            !AuditStorage::has_import_repo_attach_in_txn(conn, 7, "/third-party/x")
                .await
                .unwrap(),
            "the record rolls back with its transaction"
        );

        // Decoys on the same target: another kind, another path, another action.
        for (action, kind, path) in [
            (
                AuditActionEnum::Create,
                "import_repo.remove",
                "/third-party/x",
            ),
            (
                AuditActionEnum::Create,
                IMPORT_REPO_ATTACH_KIND,
                "/third-party/x/sub",
            ),
            (
                AuditActionEnum::Delete,
                IMPORT_REPO_ATTACH_KIND,
                "/third-party/x",
            ),
        ] {
            AuditStorage::log_audit_in_txn(
                conn,
                0,
                ActorTypeEnum::Human,
                action,
                TargetTypeEnum::Repository,
                7,
                Some(serde_json::json!({ "kind": kind, "path": path })),
            )
            .await
            .unwrap();
        }
        assert!(
            !AuditStorage::has_import_repo_attach_in_txn(conn, 7, "/third-party/x")
                .await
                .unwrap(),
            "only an exact kind + path + create row counts"
        );

        let txn = conn.begin().await.unwrap();
        let logged = AuditStorage::log_import_repo_attach_in_txn(&txn, 7, "/third-party/x")
            .await
            .unwrap();
        txn.commit().await.unwrap();
        let row = audit_logs::Entity::find_by_id(logged.id)
            .one(conn)
            .await
            .unwrap()
            .expect("committed record");
        assert_eq!(row.actor_id, 0);
        assert_eq!(row.actor_type, ActorTypeEnum::Human);
        assert_eq!(row.action, AuditActionEnum::Create);
        assert_eq!(row.target_type, TargetTypeEnum::Repository);
        assert_eq!(row.target_id, 7);
        assert_eq!(
            row.metadata,
            Some(serde_json::json!({
                "kind": IMPORT_REPO_ATTACH_KIND,
                "path": "/third-party/x",
            }))
        );
        assert!(
            AuditStorage::has_import_repo_attach_in_txn(conn, 7, "/third-party/x")
                .await
                .unwrap()
        );
        assert!(
            !AuditStorage::has_import_repo_attach_in_txn(conn, 7, "/third-party/y")
                .await
                .unwrap()
        );
        assert!(
            !AuditStorage::has_import_repo_attach_in_txn(conn, 8, "/third-party/x")
                .await
                .unwrap()
        );
    }

    #[tokio::test]
    async fn import_repo_attach_lookup_uses_target_index() {
        let temp = tempfile::TempDir::new().unwrap();
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        let audit = storage.audit_storage();
        let conn = audit.get_connection();
        // Many same-target decoys and rows of other repositories.
        for i in 0..200i64 {
            AuditStorage::log_audit_in_txn(
                conn,
                0,
                ActorTypeEnum::Human,
                AuditActionEnum::Create,
                TargetTypeEnum::Repository,
                if i % 2 == 0 { 7 } else { 1000 + i },
                Some(serde_json::json!({ "kind": "import_repo.remove", "path": format!("/third-party/{i}") })),
            )
            .await
            .unwrap();
        }
        assert!(
            !AuditStorage::has_import_repo_attach_in_txn(conn, 7, "/third-party/x")
                .await
                .unwrap()
        );
        let stmt =
            AuditStorage::import_repo_attach_query(7, "/third-party/x").build(DbBackend::Postgres);
        let txn = conn.begin().await.unwrap();
        txn.execute_unprepared("SET LOCAL enable_seqscan = off")
            .await
            .unwrap();
        let rows = txn
            .query_all_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                format!("EXPLAIN {}", stmt.sql),
                stmt.values.map(|v| v.0).unwrap_or_default(),
            ))
            .await
            .unwrap();
        txn.rollback().await.unwrap();
        let plan: Vec<String> = rows
            .iter()
            .map(|row| row.try_get::<String>("", "QUERY PLAN").unwrap())
            .collect();
        assert!(
            plan.iter()
                .any(|line| line.contains("idx_audit_logs_target")),
            "the lookup is driven by the target index: {plan:?}"
        );
    }

    #[tokio::test]
    async fn spb06_bot_audit_event_schema_blocks_secrets_and_persists_in_txn() {
        let temp = tempfile::TempDir::new().expect("tempdir");
        let storage = crate::jupiter::tests::test_storage(temp.path()).await;
        let audit = storage.audit_storage();
        let conn = audit.get_connection();

        // 1. Valid CL write event produces exact spb.audit.v1 schema with target_kind + cl_link.
        let cl_event = BotAuditEvent::new_cl_write(
            "bot-1",
            "bot-slug-1",
            "alice",
            "grant-1",
            "jti-1",
            "collaborateChangeList",
            "POST",
            "/api/v1/cl/CL001/comment",
            "allow",
            "cl_comment_created",
            "CL001",
        )
        .expect("valid cl write event");
        let json = cl_event.to_metadata_json().expect("serialize");
        assert_eq!(json["schema"], "spb.audit.v1");
        assert_eq!(json["bot_id"], "bot-1");
        assert_eq!(json["bot_slug"], "bot-slug-1");
        assert_eq!(json["delegator_username"], "alice");
        assert_eq!(json["grant_id"], "grant-1");
        assert_eq!(json["jti"], "jti-1");
        assert_eq!(json["action"], "collaborateChangeList");
        assert_eq!(json["method"], "POST");
        assert_eq!(json["path"], "/api/v1/cl/CL001/comment");
        assert_eq!(json["outcome"], "allow");
        assert_eq!(json["reason"], "cl_comment_created");
        assert_eq!(json["target_kind"], "change_list");
        assert_eq!(json["cl_link"], "CL001");

        // 2. Construction layer blocks JWTs, Bearer secrets, HMAC secret markers, PEM keys,
        //    transcript markers, and oversized payloads.
        let long_payload = "x".repeat(BOT_AUDIT_MAX_FIELD_BYTES + 1);
        for bad_reason in [
            "eyJhbGciOiJIUzI1NiJ9.eyJib3RfaWQiOiIxIn0.c2lnbmF0dXJl",
            "Bearer top_secret_pat",
            "leaked hmac_secret value",
            "-----BEGIN PRIVATE KEY-----",
            "raw_transcript leak",
            long_payload.as_str(),
        ] {
            let err = BotAuditEvent::new(
                "bot-1",
                "bot-slug-1",
                "alice",
                "grant-1",
                "jti-1",
                "viewRepo",
                "GET",
                "/api/v1/blob",
                "deny",
                bad_reason,
            )
            .expect_err("sensitive material must be rejected at construction");
            assert!(!err.to_string().is_empty());
        }

        // 3. Transaction rollback drops the audit row; commit persists exact actor/target/action.
        let txn = conn.begin().await.expect("begin rollback txn");
        let rolled_back =
            AuditStorage::log_bot_audit_in_txn(&txn, AuditActionEnum::Create, 42, &cl_event)
                .await
                .expect("insert in rollback txn");
        txn.rollback().await.expect("rollback");
        assert!(
            audit_logs::Entity::find_by_id(rolled_back.id)
                .one(conn)
                .await
                .expect("query rolled back")
                .is_none()
        );

        let txn = conn.begin().await.expect("begin commit txn");
        let committed =
            AuditStorage::log_bot_audit_in_txn(&txn, AuditActionEnum::Create, 42, &cl_event)
                .await
                .expect("insert in commit txn");
        txn.commit().await.expect("commit");
        let row = audit_logs::Entity::find_by_id(committed.id)
            .one(conn)
            .await
            .expect("query committed")
            .expect("row persisted");
        assert_eq!(row.actor_id, 0);
        assert_eq!(row.actor_type, ActorTypeEnum::Bot);
        assert_eq!(row.action, AuditActionEnum::Create);
        assert_eq!(row.target_type, TargetTypeEnum::Repository);
        assert_eq!(row.target_id, 42);
        assert_eq!(row.metadata, Some(json));
    }
}
