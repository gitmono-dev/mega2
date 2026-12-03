//! Operator recovery record. Activate later accepts only a successful row
//! whose watermark matches the current storage-state watermark.

use sea_orm::entity::prelude::*;
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
#[sea_orm(table_name = "trace_typed_recovery")]
pub struct Model {
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub maintenance_id: String,
    pub db_backup_digest: Vec<u8>,
    pub object_backup_digest: Vec<u8>,
    #[sea_orm(column_type = "Text")]
    pub recovery_result: String,
    pub journal_watermark: Vec<u8>,
    pub journal_count: i64,
    pub visible_watermark: Vec<u8>,
    pub visible_count: i64,
    pub created_at: DateTimeWithTimeZone,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}
