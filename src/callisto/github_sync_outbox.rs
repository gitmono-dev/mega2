//! `SeaORM` Entity for the transactional GitHub sync outbox
//! (`github_sync_outbox`, plan-20260920 / `OX-67`).

use sea_orm::entity::prelude::*;
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
#[sea_orm(table_name = "github_sync_outbox")]
pub struct Model {
    /// Stable monotonic row id allocated inside the `MONO_WRITE_LOCK`-serialized
    /// B3 transaction (`OX-67`).
    #[sea_orm(primary_key)]
    pub row_id: i64,
    pub queue_id: i64,
    #[sea_orm(column_type = "Text")]
    pub binding_id: String,
    /// Opaque serialized event payload (byte-for-byte roundtrip preserved).
    #[sea_orm(column_type = "VarBinary(StringLen::None)")]
    pub payload: Vec<u8>,
    pub completed_at: Option<DateTimeWithTimeZone>,
    pub created_at: DateTimeWithTimeZone,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}
