//! Typed git object row for one stream. Commit and tree raw bytes live here.
//! Blob `raw_bytes` stays NULL; the body stays in object storage.

use sea_orm::entity::prelude::*;
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
#[sea_orm(table_name = "trace_git_object")]
pub struct Model {
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub stream_id: String,
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub hash_kind: String,
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub oid: String,
    #[sea_orm(column_type = "Text")]
    pub object_type: String,
    pub size_bytes: i64,
    pub raw_bytes: Option<Vec<u8>>,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}
