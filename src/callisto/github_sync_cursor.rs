//! `SeaORM` Entity for per-binding outbound GitHub sync cursor
//! (`github_sync_cursor`, plan-20260920 / `OX-70`, `github-sync.md` Q2–Q5).

use sea_orm::entity::prelude::*;
use serde::{Deserialize, Serialize};

/// Persisted cursor lifecycle state (`idle` or `parked`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CursorState {
    Idle,
    Parked,
}

impl CursorState {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Idle => "idle",
            Self::Parked => "parked",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "idle" => Some(Self::Idle),
            "parked" => Some(Self::Parked),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
#[sea_orm(table_name = "github_sync_cursor")]
pub struct Model {
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub binding_id: String,
    #[sea_orm(column_type = "Text")]
    pub path: String,
    #[sea_orm(column_type = "Text")]
    pub remote: String,
    #[sea_orm(column_type = "Text", nullable)]
    pub last_pushed: Option<String>,
    pub generation: i64,
    #[sea_orm(column_type = "Text")]
    pub state: String,
    #[sea_orm(column_type = "Text", nullable)]
    pub park_reason: Option<String>,
    /// Creation-time canonical config identity digest (`OX-153`, `OX-71`).
    #[sea_orm(column_type = "Text", nullable)]
    pub config_identity: Option<String>,
    /// Pending push target OID recorded prior to SSH send (`OX-153`, `OX-71`).
    #[sea_orm(column_type = "Text", nullable)]
    pub in_flight_new_oid: Option<String>,
    /// Advertised remote tip captured prior to SSH send (`OX-153`, `OX-71`).
    #[sea_orm(column_type = "Text", nullable)]
    pub in_flight_remote_old: Option<String>,
    /// Optional outbox `row_id` associated with the active in-flight intent (`OX-153`).
    pub in_flight_outbox_row_id: Option<i64>,
    pub updated_at: DateTimeWithTimeZone,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}
