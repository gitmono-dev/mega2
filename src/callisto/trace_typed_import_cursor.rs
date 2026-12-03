//! Keyset position for a typed import page. Order is stream, hash kind, oid.

use sea_orm::entity::prelude::*;
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
#[sea_orm(table_name = "trace_typed_import_cursor")]
pub struct Model {
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub stream_id: String,
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub hash_kind: String,
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub oid: String,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}
