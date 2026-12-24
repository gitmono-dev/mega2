//! Per-checkpoint projection. The session key is in trace_snapshot_session.
use sea_orm::entity::prelude::*;

#[derive(Clone, Debug, PartialEq, Eq, DeriveEntityModel)]
#[sea_orm(table_name = "trace_snapshot")]
pub struct Model {
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub stream_id: String,
    #[sea_orm(primary_key, auto_increment = false)]
    pub generation: i64,
    #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
    pub checkpoint_id: String,
    pub first_seq: i64,
    pub session_id: String,
    pub agent_kind: String,
    pub capture_time: Option<i64>,
    pub code_oid: Option<String>,
    pub redacted: bool,
    pub resource_id: Option<String>,
    pub content_digest: Option<String>,
    pub byte_len: Option<i64>,
    pub status: String,
    pub capture_partial: bool,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}
