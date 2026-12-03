//! Admission singleton, volume readings, and publish completion rows.
//! The migration leaves the singleton and the publish table empty.

use sea_orm::entity::prelude::*;
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
#[sea_orm(table_name = "trace_typed_admission")]
pub struct Model {
    #[sea_orm(primary_key, auto_increment = false)]
    pub singleton: bool,
    pub archive_delay_seconds: Option<i32>,
    #[sea_orm(column_type = "Text")]
    pub archive_gate: Option<String>,
    pub reserved_bytes: Option<i64>,
    pub reserved_byte_limit: Option<i64>,
    pub data_free_bytes: Option<i64>,
    pub wal_free_bytes: Option<i64>,
    #[sea_orm(column_type = "Text")]
    pub data_probe_id: Option<String>,
    #[sea_orm(column_type = "Text")]
    pub wal_probe_id: Option<String>,
    pub probe_fresh_seconds: Option<i32>,
    pub instance_limit: Option<i32>,
    pub wal_coefficient: Option<i32>,
    pub external_wal_bytes: Option<i64>,
    pub data_coefficient: Option<i32>,
    pub external_data_bytes: Option<i64>,
    pub data_sampled_at: Option<DateTimeWithTimeZone>,
    pub wal_sampled_at: Option<DateTimeWithTimeZone>,
    pub sample_admitted_count: Option<i64>,
    pub sample_closed: Option<bool>,
    pub last_finished_at: Option<DateTimeWithTimeZone>,
    pub data_unconfirmed_bytes: Option<i64>,
    pub wal_unconfirmed_bytes: Option<i64>,
    pub data_seen_relation_bytes: Option<i64>,
    pub wal_seen_directory_bytes: Option<i64>,
    pub data_fixed_bytes: Option<i64>,
    pub data_per_object_bytes: Option<i64>,
    pub wal_fixed_bytes: Option<i64>,
    pub wal_per_object_bytes: Option<i64>,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}

pub mod volume_reading {
    use sea_orm::entity::prelude::*;
    use serde::{Deserialize, Serialize};

    #[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
    #[sea_orm(table_name = "mega2_volume_reading")]
    pub struct Model {
        #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
        pub probe_id: String,
        pub free_bytes: i64,
        pub used_bytes: i64,
        #[sea_orm(primary_key, auto_increment = false)]
        pub sampled_at: DateTimeWithTimeZone,
        #[sea_orm(column_type = "Text")]
        pub volume_id: String,
    }

    #[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
    pub enum Relation {}

    impl ActiveModelBehavior for ActiveModel {}
}

pub mod publish {
    use sea_orm::entity::prelude::*;
    use serde::{Deserialize, Serialize};

    #[derive(Clone, Debug, PartialEq, DeriveEntityModel, Eq, Serialize, Deserialize)]
    #[sea_orm(table_name = "mega2_admission_publish")]
    pub struct Model {
        #[sea_orm(primary_key, auto_increment = false, column_type = "Text")]
        pub reservation_id: String,
        #[sea_orm(column_type = "Text")]
        pub status: String,
        pub finished_at: Option<DateTimeWithTimeZone>,
        pub counted_at: Option<DateTimeWithTimeZone>,
        pub transaction_id: Option<i64>,
        #[sea_orm(column_type = "Text")]
        pub stream_id: String,
        #[sea_orm(column_type = "Text")]
        pub idempotency_key: String,
        pub commit_tree_raw_bytes: i64,
        #[sea_orm(column_type = "Text")]
        pub journal_id: Option<String>,
        pub object_count: i64,
        pub started: bool,
    }

    #[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
    pub enum Relation {}

    impl ActiveModelBehavior for ActiveModel {}
}
