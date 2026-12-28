//! Database migration module for the Jupiter application.
//!
//! This module provides database migration functionality using SeaORM's migration framework.
//! It contains all migration files and utilities for managing database schema changes.
//!
//! # Overview
//!
//! The migrator handles database schema evolution through versioned migration files.
//! Each migration is represented as a separate module and implements the `MigrationTrait`.
//!
//! # Migration Files
//!
//! - `m20250314_025943_init` - Initial database schema setup
//! - `m20250427_031332_add_mr_refs_tag` - Adds merge request reference tagging
//! - `m20250605_013340_alter_mega_mr_index` - Modifies merge request indexing
//! - `m20250610_000001_add_vault_storage` - Adds vault storage functionality
//! - `m20250613_033821_alter_user_id` - Alters user ID column definitions
//! - `m20250618_065050_add_label` - Adds label functionality to issues
//!
//! # Usage
//!
//! ```rust,ignore
//! use crate::jupiter::migrator::apply_migrations;
//!
//! // Apply pending migrations
//! apply_migrations(&db, false).await?;
//!
//! // Refresh all migrations (development only)
//! apply_migrations(&db, true).await?;
//! ```
use sea_orm_migration::{prelude::*, schema::big_integer};

mod m20250314_025943_init;
mod m20250427_031332_add_mr_refs_tag;
mod m20250605_013340_alter_mega_mr_index;
mod m20250610_000001_add_vault_storage;
mod m20250613_033821_alter_user_id;
mod m20250618_065050_add_label;
mod m20250628_025312_add_username_in_conversation;
mod m20250702_072055_add_item_assignees;
mod m20250710_073119_create_reactions;
mod m20250725_103004_add_note;
mod m20250804_151214_alter_builds_end_at;
mod m20250812_022434_alter_mega_mr;
mod m20250815_075653_remove_commit_id;
mod m20250819_025231_alter_builds;
mod m20250820_102133_gpgkey;
mod m20250821_083749_add_checks;
mod m20250828_092459_remove_gpg_table;
mod m20250828_092729_create_standalone_table;
mod m20250903_013904_create_task_table;
mod m20250903_071928_add_issue_refs;
mod m20250904_074945_modify_tasks_and_builds;
mod m20250904_120000_add_commit_auths;
mod m20250905_163011_add_mr_reviewer;
mod m20250910_153212_add_username_to_reviewer;
mod m20250930_024736_mr_to_cl;
mod m20251011_091944_tasks_mr_id_to_cl_id;
mod m20251012_071700_mr_to_cl_batch;
mod m20251021_073817_rename_mr_sync_to_cl_sync;
mod m20251026_065433_drop_user_table;
mod m20251027_062734_add_metadata_to_object;
mod m20251107_025431_add_cl_commits;
mod m20251109_073000_add_merge_queue;
mod m20251117_101804_add_commit_id_in_mega_tree;
mod m20251117_181240_add_system_required_field_for_reviewer;
mod m20251119_145041_add_draft_status;
mod m20251125_135032_add_draft_conv_type;
mod m20251128_000001_create_buck_session;
mod m20251203_013745_add_dynamic_sidebar;
mod m20251210_113942_remove_unique_constraint_from_order_index;
mod m20260106_070511_add_retry_time;
mod m20260106_070515_remove_relay_mq_lfs_raw_table;
mod m20260108_085945_remove_splited_in_lfs_objects;
mod m20260108_105158_remove_storage_type_enum;
mod m20260115_000000_create_targets_table;
mod m20260119_060233_add_mega_code_review;
mod m20260127_081517_create_build_triggers;
mod m20260128_080549_add_mega_code_review_anchor_and_position;
mod m20260130_065535_refactor_orion_module;
mod m20260208_012349_change_build_events;
mod m20260209_064016_remove_default_dynamic_sidebar;
mod m20260210_062050_create_target_state_history;
mod m20260216_013852_create_group_permission_tables;
mod m20260224_142019_create_target_build_status;
mod m20260224_230000_create_notification_center;
mod m20260228_100254_change_build_target_and_add_index_for_build_event_start_at;
include!("m20260302_082846_register.rs");
mod m20260304_013434_seed_cla_sign_check_config;
mod m20260306_121829_create_bots_related_table;
mod m20260308_191753_create_webhook;
mod m20260308_220000_add_base_branch_to_mega_cl;
mod m20260308_230000_normalize_webhook_event_types;
mod m20260316_120000_add_bot_tokens_token_hash_index;
mod m20260324_024559_add_notes;
mod m20260324_033322_fix_migration;
mod m20260327_034553_drop_legacy_tasks;
mod m20260413_033315_create_artifact_tables;
mod m20260529_013000_chat_foundations;
mod m20260529_023000_channel_chat;
mod m20260618_063000_add_preferred_locale_to_notification_settings;
mod m20260618_064500_create_email_job_attachments;
mod m20260619_120000_create_user_inbox_notifications;
mod m20260623_050000_chat_index_hardening;
mod m20260623_060000_attachment_soft_delete;
mod m20260630_000000_seed_notification_event_types;
mod m20260701_000000_fix_reaction_unique_nulls;
mod m20260731_000000_drop_chat_and_notes;
pub(crate) mod m20260731_000001_drop_email_jobs;
mod m20260815_000000_unique_mega_cl_link;
mod m20260815_000100_merge_queue_requester;
mod m20260831_000000_drop_mega_issue_tables;
mod m20260902_000100_add_oci_tables;
pub(crate) mod m20260905_000100_add_push_queue;
mod m20260905_000200_mega_cl_revision;
mod m20260905_000300_add_mega_ref_tombstones;
mod m20260905_000400_add_authz_outbox;
mod m20260905_000500_add_blob_paths;
mod m20260905_000600_mega_refs_path_pattern;
mod m20260910_000100_drop_merge_queue;
mod m20260912_000100_drop_orion_build_tables;
mod m20260913_000100_add_agent_capture_tables;
mod m20260916_000100_add_mst2_verified_object;
mod m20260917_000100_add_mst2_retention;
mod m20260917_000200_add_mst2_publication;
mod m20260918_000100_fix_mst2_publication_unique;
mod m20260918_000100_mega_tag_path;
mod m20260918_000200_drop_notification_settings_delivery_columns;
pub(crate) mod m20260919_000100_drop_user_inbox_notifications;
mod m20260919_000200_drop_dynamic_sidebar;
pub(crate) mod m20260919_000300_drop_reactions;
pub(crate) mod m20260919_000400_drop_mega_cl_reviewer;
pub(crate) mod m20260919_000500_delete_code_review_check_rows;
pub(crate) mod m20260919_000600_drop_mega_code_review;
pub(crate) mod m20260919_000700_drop_label_tables;
pub(crate) mod m20260919_000800_delete_cla_sign_check_rows;
pub(crate) mod m20260919_000900_drop_cla_status;
mod m20260921_000100_fix_git_tag_unique;
mod m20260923_000100_import_repo_cleanups;
mod m20260923_000200_canonicalize_import_repo_paths;
mod m20260925_000100_media_paging;
mod m20261005_000100_add_mst2_publication_request_digest;
mod m20261005_000100_add_mst2_retention_durability;
mod m20261005_000200_add_mst2_native_head;
mod m20261005_000200_harden_mst2_retention_graph;
mod m20261005_000300_add_mst2_metadata_install;
mod m20261006_000100_add_view_tables;
mod m20261007_000100_add_mst2_snapshot_sessions;
mod m20261007_000200_add_mst2_metadata_generations;
mod m20261007_000300_add_mst2_metadata_lifetime_history;
mod m20261007_000400_add_mst2_qualified_metadata_gc;
mod m20261007_000500_add_mst2_install_capability;
mod m20261007_000600_add_mst2_storage_routes;
mod m20261008_000100_add_mst2_chunk_maps;
mod m20261008_000200_add_mst2_rooted_qualified_family;
mod m20261008_000300_add_mst2_chunk_map_retention;
mod m20261008_000400_add_mst2_reader_retention;
mod m20261008_000500_fix_mst2_native_runtime;
mod m20261008_000600_fix_mst2_descriptor_wire;
mod m20261009_000100_upgrade_qualified_publication_handoff;
mod m20261015_000100_trace_identity;
mod m20261015_000200_trace_publication;
mod m20261015_000300_trace_projection;
mod m20261015_000400_trace_legacy_purge;
mod m20261111_000100_trace_legacy_fence_schema;
mod m20261124_000100_add_cl_ci_check_columns;
mod m20261128_000100_drop_bot_tables;
mod m20261129_000100_vault_create_once;
mod m20261129_000200_github_sync_outbox;
mod m20261129_000300_github_sync_outbox_fifo_lease;
mod m20261129_000400_github_sync_cursor;
mod m20261129_000500_github_sync_intent;
mod m20261129_000700_rename_idx_mr_path_link;
mod m20261202_000100_trace_typed_objects;
mod m20261202_000200_trace_typed_object_immutable;
mod m20261202_000300_trace_typed_storage_state;
mod m20261202_000400_trace_typed_activation;
mod m20261202_000500_trace_typed_fence_hardening;
mod m20261202_000600_trace_typed_admission;
mod m20261202_000700_trace_typed_reservation;
mod m20261210_000100_access_token_expiry;
mod m20261222_000100_mst2_lease_authorization;
mod m20261222_000100_trace_snapshot;
mod m20261222_000200_mst2_storage_locator_and_projection;
mod m20261222_000300_mst2_composite_namespaces;
mod m20261222_000400_mst2_publication_writers_and_scopes;
mod m20261222_000500_mst2_retention_gc_log;
pub(crate) mod qualified_native_runtime_upgrade;
mod runner;
pub mod traces_maintenance;
pub use m20260905_000100_add_push_queue::ensure_queue_control_seed;
pub use runner::apply_migrations;

#[cfg(test)]
pub(crate) async fn test_upgrade_reader_retention(
    connection: &sea_orm::DatabaseConnection,
) -> Result<(), sea_orm::DbErr> {
    use sea_orm::TransactionTrait;
    use sea_orm_migration::{MigrationTrait, SchemaManager};

    let txn = connection.begin().await?;
    let result = async {
        m20261008_000400_add_mst2_reader_retention::Migration
            .up(&SchemaManager::new(&txn))
            .await?;
        m20261008_000600_fix_mst2_descriptor_wire::Migration
            .up(&SchemaManager::new(&txn))
            .await
    }
    .await;
    match result {
        Ok(()) => txn.commit().await,
        Err(error) => {
            txn.rollback().await?;
            Err(error)
        }
    }
}

#[cfg(test)]
pub(crate) async fn test_upgrade_native_runtime(
    connection: &sea_orm::DatabaseConnection,
) -> Result<(), sea_orm::DbErr> {
    use sea_orm_migration::{MigrationTrait, SchemaManager};

    // FIX-OX-26: these native-runtime upgrade migrations take `ACCESS EXCLUSIVE`
    // DDL locks interplayed with advisory locks and can deadlock (`40P01`) under a
    // concurrent bootstrap; retry on the documented transient codes (see
    // `retry_migration_upgrade`).
    retry_migration_upgrade(connection, |txn| {
        Box::pin(async move {
            m20261008_000500_fix_mst2_native_runtime::Migration
                .up(&SchemaManager::new(txn))
                .await?;
            m20261008_000600_fix_mst2_descriptor_wire::Migration
                .up(&SchemaManager::new(txn))
                .await
        })
    })
    .await
}

/// Primary key `BIGINT` (not DB auto-increment); the application assigns `id` (e.g. `idgenerator::IdInstance::next_id`).
fn pk_bigint<T: IntoIden>(name: T) -> ColumnDef {
    big_integer(name).primary_key().take()
}

/// The main migrator struct that implements the migration trait.
///
/// This struct is responsible for managing all database migrations in the correct order.
pub struct Migrator;

#[async_trait::async_trait]
impl MigratorTrait for Migrator {
    fn migrations() -> Vec<Box<dyn MigrationTrait>> {
        vec![
            Box::new(m20250314_025943_init::Migration),
            Box::new(m20250427_031332_add_mr_refs_tag::Migration),
            Box::new(m20250605_013340_alter_mega_mr_index::Migration),
            Box::new(m20250610_000001_add_vault_storage::Migration),
            Box::new(m20250613_033821_alter_user_id::Migration),
            Box::new(m20250618_065050_add_label::Migration),
            Box::new(m20250628_025312_add_username_in_conversation::Migration),
            Box::new(m20250702_072055_add_item_assignees::Migration),
            Box::new(m20250710_073119_create_reactions::Migration),
            Box::new(m20250725_103004_add_note::Migration),
            Box::new(m20250804_151214_alter_builds_end_at::Migration),
            Box::new(m20250812_022434_alter_mega_mr::Migration),
            Box::new(m20250815_075653_remove_commit_id::Migration),
            Box::new(m20250819_025231_alter_builds::Migration),
            Box::new(m20250820_102133_gpgkey::Migration),
            Box::new(m20250821_083749_add_checks::Migration),
            Box::new(m20250828_092459_remove_gpg_table::Migration),
            Box::new(m20250828_092729_create_standalone_table::Migration),
            Box::new(m20250903_013904_create_task_table::Migration),
            Box::new(m20250903_071928_add_issue_refs::Migration),
            Box::new(m20250904_074945_modify_tasks_and_builds::Migration),
            Box::new(m20250904_120000_add_commit_auths::Migration),
            Box::new(m20250905_163011_add_mr_reviewer::Migration),
            Box::new(m20250910_153212_add_username_to_reviewer::Migration),
            Box::new(m20250930_024736_mr_to_cl::Migration),
            Box::new(m20251011_091944_tasks_mr_id_to_cl_id::Migration),
            Box::new(m20251012_071700_mr_to_cl_batch::Migration),
            Box::new(m20251021_073817_rename_mr_sync_to_cl_sync::Migration),
            Box::new(m20251026_065433_drop_user_table::Migration),
            Box::new(m20251027_062734_add_metadata_to_object::Migration),
            Box::new(m20251107_025431_add_cl_commits::Migration),
            Box::new(m20251109_073000_add_merge_queue::Migration),
            Box::new(m20251117_101804_add_commit_id_in_mega_tree::Migration),
            Box::new(m20251117_181240_add_system_required_field_for_reviewer::Migration),
            Box::new(m20251119_145041_add_draft_status::Migration),
            Box::new(m20251125_135032_add_draft_conv_type::Migration),
            Box::new(m20251128_000001_create_buck_session::Migration),
            Box::new(m20251203_013745_add_dynamic_sidebar::Migration),
            Box::new(m20251210_113942_remove_unique_constraint_from_order_index::Migration),
            Box::new(m20260106_070511_add_retry_time::Migration),
            Box::new(m20260106_070515_remove_relay_mq_lfs_raw_table::Migration),
            Box::new(m20260108_085945_remove_splited_in_lfs_objects::Migration),
            Box::new(m20260108_105158_remove_storage_type_enum::Migration),
            Box::new(m20260115_000000_create_targets_table::Migration),
            Box::new(m20260119_060233_add_mega_code_review::Migration),
            Box::new(m20260127_081517_create_build_triggers::Migration),
            Box::new(m20260128_080549_add_mega_code_review_anchor_and_position::Migration),
            Box::new(m20260130_065535_refactor_orion_module::Migration),
            Box::new(m20260208_012349_change_build_events::Migration),
            Box::new(m20260209_064016_remove_default_dynamic_sidebar::Migration),
            Box::new(m20260210_062050_create_target_state_history::Migration),
            Box::new(m20260216_013852_create_group_permission_tables::Migration),
            Box::new(m20260224_142019_create_target_build_status::Migration),
            Box::new(m20260224_230000_create_notification_center::Migration),
            Box::new(m20260228_100254_change_build_target_and_add_index_for_build_event_start_at::Migration),
            cla_status_create_migration(),
            Box::new(m20260304_013434_seed_cla_sign_check_config::Migration),
            Box::new(m20260306_121829_create_bots_related_table::Migration),
            Box::new(m20260308_191753_create_webhook::Migration),
            Box::new(m20260308_220000_add_base_branch_to_mega_cl::Migration),
            Box::new(m20260308_230000_normalize_webhook_event_types::Migration),
            Box::new(m20260316_120000_add_bot_tokens_token_hash_index::Migration),
            Box::new(m20260324_024559_add_notes::Migration),
            Box::new(m20260324_033322_fix_migration::Migration),
            Box::new(m20260327_034553_drop_legacy_tasks::Migration),
            Box::new(m20260413_033315_create_artifact_tables::Migration),
            Box::new(m20260529_013000_chat_foundations::Migration),
            Box::new(m20260529_023000_channel_chat::Migration),
            Box::new(m20260618_063000_add_preferred_locale_to_notification_settings::Migration),
            Box::new(m20260618_064500_create_email_job_attachments::Migration),
            Box::new(m20260619_120000_create_user_inbox_notifications::Migration),
            Box::new(m20260623_050000_chat_index_hardening::Migration),
            Box::new(m20260623_060000_attachment_soft_delete::Migration),
            Box::new(m20260630_000000_seed_notification_event_types::Migration),
            Box::new(m20260701_000000_fix_reaction_unique_nulls::Migration),
            Box::new(m20260731_000000_drop_chat_and_notes::Migration),
            Box::new(m20260731_000001_drop_email_jobs::Migration),
            Box::new(m20260815_000000_unique_mega_cl_link::Migration),
            Box::new(m20260815_000100_merge_queue_requester::Migration),
            Box::new(m20260831_000000_drop_mega_issue_tables::Migration),
            Box::new(m20260905_000100_add_push_queue::Migration),
            Box::new(m20260905_000200_mega_cl_revision::Migration),
            Box::new(m20260905_000300_add_mega_ref_tombstones::Migration),
            Box::new(m20260905_000400_add_authz_outbox::Migration),
            Box::new(m20260905_000500_add_blob_paths::Migration),
            Box::new(m20260905_000600_mega_refs_path_pattern::Migration),
            Box::new(m20260910_000100_drop_merge_queue::Migration),
            Box::new(m20260902_000100_add_oci_tables::Migration),
            Box::new(m20260912_000100_drop_orion_build_tables::Migration),
            Box::new(m20260913_000100_add_agent_capture_tables::Migration),
            Box::new(m20260916_000100_add_mst2_verified_object::Migration),
            Box::new(m20260917_000100_add_mst2_retention::Migration),
            Box::new(m20260917_000200_add_mst2_publication::Migration),
            Box::new(m20260918_000100_mega_tag_path::Migration),
            Box::new(m20260918_000100_fix_mst2_publication_unique::Migration),
            Box::new(m20260918_000200_drop_notification_settings_delivery_columns::Migration),
            Box::new(m20260919_000100_drop_user_inbox_notifications::Migration),
            Box::new(m20260919_000200_drop_dynamic_sidebar::Migration),
            Box::new(m20260919_000300_drop_reactions::Migration),
            Box::new(m20260919_000400_drop_mega_cl_reviewer::Migration),
            Box::new(m20260919_000500_delete_code_review_check_rows::Migration),
            Box::new(m20260919_000600_drop_mega_code_review::Migration),
            Box::new(m20260919_000700_drop_label_tables::Migration),
            Box::new(m20260919_000800_delete_cla_sign_check_rows::Migration),
            Box::new(m20260919_000900_drop_cla_status::Migration),
            Box::new(m20260921_000100_fix_git_tag_unique::Migration),
            Box::new(m20260923_000100_import_repo_cleanups::Migration),
            Box::new(m20260923_000200_canonicalize_import_repo_paths::Migration),
            Box::new(m20260925_000100_media_paging::Migration),
            Box::new(m20261005_000100_add_mst2_publication_request_digest::Migration),
            Box::new(m20261005_000200_add_mst2_native_head::Migration),
            Box::new(m20261005_000100_add_mst2_retention_durability::Migration),
            Box::new(m20261005_000200_harden_mst2_retention_graph::Migration),
            Box::new(m20261005_000300_add_mst2_metadata_install::Migration),
            Box::new(m20261006_000100_add_view_tables::Migration),
            Box::new(m20261007_000100_add_mst2_snapshot_sessions::Migration),
            Box::new(m20261007_000200_add_mst2_metadata_generations::Migration),
            Box::new(m20261007_000300_add_mst2_metadata_lifetime_history::Migration),
            Box::new(m20261007_000400_add_mst2_qualified_metadata_gc::Migration),
            Box::new(m20261007_000500_add_mst2_install_capability::Migration),
            Box::new(m20261007_000600_add_mst2_storage_routes::Migration),
            Box::new(m20261008_000100_add_mst2_chunk_maps::Migration),
            Box::new(m20261008_000200_add_mst2_rooted_qualified_family::Migration),
            Box::new(m20261008_000300_add_mst2_chunk_map_retention::Migration),
            Box::new(m20261008_000400_add_mst2_reader_retention::Migration),
            Box::new(m20261008_000500_fix_mst2_native_runtime::Migration),
            Box::new(m20261008_000600_fix_mst2_descriptor_wire::Migration),
            Box::new(m20261009_000100_upgrade_qualified_publication_handoff::Migration),
            Box::new(m20261015_000100_trace_identity::Migration),
            Box::new(m20261015_000200_trace_publication::Migration),
            Box::new(m20261015_000300_trace_projection::Migration),
            Box::new(m20261015_000400_trace_legacy_purge::Migration),
            Box::new(m20261111_000100_trace_legacy_fence_schema::Migration),
            Box::new(m20261124_000100_add_cl_ci_check_columns::Migration),
            Box::new(m20261129_000100_vault_create_once::Migration),
            Box::new(m20261129_000200_github_sync_outbox::Migration),
            Box::new(m20261129_000300_github_sync_outbox_fifo_lease::Migration),
            Box::new(m20261129_000400_github_sync_cursor::Migration),
            Box::new(m20261129_000500_github_sync_intent::Migration),
            Box::new(m20261128_000100_drop_bot_tables::Migration),
            Box::new(m20261129_000700_rename_idx_mr_path_link::Migration),
            Box::new(m20261202_000100_trace_typed_objects::Migration),
            Box::new(m20261202_000200_trace_typed_object_immutable::Migration),
            Box::new(m20261202_000300_trace_typed_storage_state::Migration),
            Box::new(m20261202_000400_trace_typed_activation::Migration),
            Box::new(m20261202_000500_trace_typed_fence_hardening::Migration),
            Box::new(m20261202_000600_trace_typed_admission::Migration),
            Box::new(m20261202_000700_trace_typed_reservation::Migration),
            Box::new(m20261210_000100_access_token_expiry::Migration),
            Box::new(m20261222_000100_mst2_lease_authorization::Migration),
            Box::new(m20261222_000200_mst2_storage_locator_and_projection::Migration),
            Box::new(m20261222_000300_mst2_composite_namespaces::Migration),
            Box::new(m20261222_000400_mst2_publication_writers_and_scopes::Migration),
            Box::new(m20261222_000500_mst2_retention_gc_log::Migration),
            Box::new(m20261222_000100_trace_snapshot::Migration),
        ]
    }
}

/// FIX-OX-26: the publication-handoff migration takes `LOCK TABLE ... IN ACCESS
/// EXCLUSIVE MODE` interplayed with database-level advisory locks, so a
/// concurrent test bootstrap can abort it with `40P01`/`55P03` (deadlock / lock
/// not available). The migration is idempotent and runs in its own transaction,
/// so a bounded retry is safe and does not weaken any assertion or skip a step.
const MIGRATION_RETRY_ATTEMPTS: u32 = 5;

async fn retry_migration_upgrade(
    connection: &sea_orm::DatabaseConnection,
    mut run: impl FnMut(
        &sea_orm::DatabaseTransaction,
    ) -> std::pin::Pin<
        Box<dyn std::future::Future<Output = Result<(), sea_orm::DbErr>> + '_>,
    >,
) -> Result<(), sea_orm::DbErr> {
    use sea_orm::TransactionTrait;
    for attempt in 0..MIGRATION_RETRY_ATTEMPTS {
        let txn = connection.begin().await?;
        let result = run(&txn).await;
        match result {
            Ok(()) => return txn.commit().await,
            Err(error)
                if runner::migration_retryable(&error)
                    && attempt + 1 < MIGRATION_RETRY_ATTEMPTS =>
            {
                txn.rollback().await?;
                tokio::time::sleep(std::time::Duration::from_millis(250)).await;
            }
            Err(error) => {
                txn.rollback().await?;
                return Err(error);
            }
        }
    }
    unreachable!("bounded retry loop returns or errors inside")
}

pub(crate) async fn test_upgrade_publication_handoff(
    connection: &sea_orm::DatabaseConnection,
) -> Result<(), sea_orm::DbErr> {
    use sea_orm_migration::{MigrationTrait, SchemaManager};

    retry_migration_upgrade(connection, |txn| {
        Box::pin(async move {
            m20261009_000100_upgrade_qualified_publication_handoff::Migration
                .up(&SchemaManager::new(txn))
                .await
        })
    })
    .await
}

pub(crate) async fn test_upgrade_publication_writers(
    connection: &sea_orm::DatabaseConnection,
) -> Result<(), sea_orm::DbErr> {
    use sea_orm_migration::{MigrationTrait, SchemaManager};

    retry_migration_upgrade(connection, |txn| {
        Box::pin(async move {
            m20261222_000400_mst2_publication_writers_and_scopes::Migration
                .up(&SchemaManager::new(txn))
                .await
        })
    })
    .await
}

/// Test-only: run the publication-handoff migration with the post-install fault enabled.
#[cfg(test)]
pub(crate) async fn test_upgrade_publication_handoff_with_fault(
    connection: &sea_orm::DatabaseConnection,
) -> Result<(), sea_orm::DbErr> {
    use qualified_native_runtime_upgrade as engine;
    use sea_orm_migration::SchemaManager;

    retry_migration_upgrade(connection, |txn| {
        Box::pin(async move {
            let manager = SchemaManager::new(txn);
            engine::upgrade_publication_handoff_with_fault(&manager, true).await
        })
    })
    .await
}

#[cfg(test)]
mod tests {
    use sea_orm::{
        ActiveModelTrait, ConnectionTrait, DbBackend, EntityTrait, Set, Statement, TransactionTrait,
    };
    use sea_orm_migration::prelude::*;

    use super::{
        Migrator, m20260923_000100_import_repo_cleanups,
        m20260923_000200_canonicalize_import_repo_paths::{
            self, AliasRewrite, canonicalize_import_repo_paths,
        },
        m20261006_000100_add_view_tables,
    };
    use crate::{
        callisto::{
            mega_view, mega_view_commit_map, mega_view_filter, mega_view_object,
            mega_view_object_ref, mega_view_register_log, mega_view_root_chain,
            mega_view_root_chain_scan,
        },
        jupiter::{migration::apply_migrations, tests::test_db_connection},
    };

    const VIEW_MIGRATION_NAME: &str = "m20261006_000100_add_view_tables";
    const VIEW_TABLES: [&str; 8] = [
        "mega_view_filter",
        "mega_view",
        "mega_view_root_chain",
        "mega_view_root_chain_scan",
        "mega_view_commit_map",
        "mega_view_object",
        "mega_view_object_ref",
        "mega_view_register_log",
    ];

    fn migration_names() -> Vec<String> {
        Migrator::migrations()
            .iter()
            .map(|m| m.name().to_owned())
            .collect()
    }

    async fn scalar_bool(db: &sea_orm::DatabaseConnection, sql: &str) -> bool {
        db.query_one_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .unwrap()
            .unwrap()
            .try_get("", "v")
            .unwrap()
    }

    async fn scalar_i64(db: &sea_orm::DatabaseConnection, sql: &str) -> i64 {
        db.query_one_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .unwrap()
            .unwrap()
            .try_get("", "v")
            .unwrap()
    }

    async fn catalog_strings(db: &sea_orm::DatabaseConnection, sql: String) -> Vec<String> {
        db.query_all_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .unwrap()
            .into_iter()
            .map(|row| row.try_get("", "v").unwrap())
            .collect()
    }

    async fn view_db() -> sea_orm::DatabaseConnection {
        let temp = tempfile::TempDir::new().unwrap();
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.unwrap();
        db
    }

    fn view_tables_sql_list() -> String {
        VIEW_TABLES
            .iter()
            .map(|table| format!("'{table}'"))
            .collect::<Vec<_>>()
            .join(", ")
    }

    async fn view_catalog_snapshot(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let tables = view_tables_sql_list();
        let mut rows = catalog_strings(
            db,
            format!(
                "SELECT 'column|' || table_name || '|' || column_name || '|' || ordinal_position \
                 || '|' || data_type || '|' || is_nullable || '|' || COALESCE(column_default, '') AS v \
                 FROM information_schema.columns WHERE table_schema = current_schema() \
                 AND table_name IN ({tables}) ORDER BY table_name, ordinal_position"
            ),
        )
        .await;
        rows.extend(
            catalog_strings(
                db,
                format!(
                    "SELECT 'index|' || tablename || '|' || indexname || '|' || indexdef AS v \
                     FROM pg_indexes WHERE schemaname = current_schema() \
                     AND tablename IN ({tables}) ORDER BY tablename, indexname"
                ),
            )
            .await,
        );
        rows.extend(
            catalog_strings(
                db,
                format!(
                    "SELECT 'constraint|' || t.relname || '|' || c.conname || '|' \
                     || pg_get_constraintdef(c.oid) AS v FROM pg_constraint c \
                     JOIN pg_class t ON t.oid = c.conrelid \
                     JOIN pg_namespace n ON n.oid = t.relnamespace \
                     WHERE n.nspname = current_schema() AND t.relname IN ({tables}) \
                     ORDER BY t.relname, c.conname"
                ),
            )
            .await,
        );
        rows
    }

    async fn existing_catalog_snapshot(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let tables = view_tables_sql_list();
        let mut rows = catalog_strings(
            db,
            format!(
                "SELECT 'column|' || table_name || '|' || column_name || '|' || ordinal_position \
                 || '|' || data_type || '|' || is_nullable || '|' || COALESCE(column_default, '') AS v \
                 FROM information_schema.columns WHERE table_schema = current_schema() \
                 AND table_name NOT IN ({tables}, 'seaql_migrations') \
                 ORDER BY table_name, ordinal_position"
            ),
        )
        .await;
        rows.extend(
            catalog_strings(
                db,
                format!(
                    "SELECT 'index|' || tablename || '|' || indexname || '|' || indexdef AS v \
                     FROM pg_indexes WHERE schemaname = current_schema() \
                     AND tablename NOT IN ({tables}, 'seaql_migrations') \
                     ORDER BY tablename, indexname"
                ),
            )
            .await,
        );
        rows.extend(
            catalog_strings(
                db,
                format!(
                    "SELECT 'constraint|' || t.relname || '|' || c.conname || '|' \
                     || pg_get_constraintdef(c.oid) AS v FROM pg_constraint c \
                     JOIN pg_class t ON t.oid = c.conrelid \
                     JOIN pg_namespace n ON n.oid = t.relnamespace \
                     WHERE n.nspname = current_schema() \
                     AND t.relname NOT IN ({tables}, 'seaql_migrations') \
                     ORDER BY t.relname, c.conname"
                ),
            )
            .await,
        );
        rows
    }

    async fn view_row_counts(db: &sea_orm::DatabaseConnection) -> Vec<(String, i64)> {
        let mut counts = Vec::new();
        for table in VIEW_TABLES {
            counts.push((
                table.to_owned(),
                scalar_i64(db, &format!("SELECT count(*)::bigint AS v FROM {table}")).await,
            ));
        }
        counts
    }

    #[tokio::test]
    async fn view_tables_match_design_schema() {
        let db = view_db().await;
        let tables = view_tables_sql_list();
        let actual_columns = catalog_strings(
            &db,
            format!(
                "SELECT table_name || '|' || column_name || '|' || data_type || '|' \
                 || is_nullable || '|' || CASE WHEN column_default IS NULL THEN 'none' ELSE 'default' END AS v \
                 FROM information_schema.columns WHERE table_schema = current_schema() \
                 AND table_name IN ({tables}) ORDER BY table_name, ordinal_position"
            ),
        )
        .await;
        let mut expected_columns = vec![
            ("mega_view_filter", "id", "bigint", "NO", "none"),
            ("mega_view_filter", "filter_id", "text", "NO", "none"),
            ("mega_view_filter", "canonical_spec", "text", "NO", "none"),
            ("mega_view_filter", "algo_version", "smallint", "NO", "none"),
            ("mega_view_filter", "object_format", "text", "NO", "none"),
            ("mega_view_filter", "src_paths", "jsonb", "NO", "none"),
            ("mega_view_filter", "push_enabled", "boolean", "NO", "none"),
            (
                "mega_view_filter",
                "projected_seq",
                "bigint",
                "NO",
                "default",
            ),
            ("mega_view_filter", "ready_seq", "bigint", "YES", "none"),
            (
                "mega_view_filter",
                "warming_since",
                "timestamp without time zone",
                "YES",
                "none",
            ),
            (
                "mega_view_filter",
                "last_access_at",
                "timestamp without time zone",
                "YES",
                "none",
            ),
            (
                "mega_view_filter",
                "created_at",
                "timestamp without time zone",
                "NO",
                "none",
            ),
            ("mega_view", "id", "bigint", "NO", "none"),
            ("mega_view", "name", "text", "NO", "none"),
            ("mega_view", "version", "integer", "NO", "none"),
            ("mega_view", "filter_pk", "bigint", "NO", "none"),
            ("mega_view", "created_by", "text", "NO", "none"),
            (
                "mega_view",
                "created_at",
                "timestamp without time zone",
                "NO",
                "none",
            ),
            ("mega_view_root_chain", "seq", "bigint", "NO", "none"),
            ("mega_view_root_chain", "commit_id", "text", "NO", "none"),
            ("mega_view_root_chain", "tree_id", "text", "NO", "none"),
            ("mega_view_root_chain_scan", "pos", "bigint", "NO", "none"),
            (
                "mega_view_root_chain_scan",
                "commit_id",
                "text",
                "NO",
                "none",
            ),
            ("mega_view_root_chain_scan", "tree_id", "text", "NO", "none"),
            (
                "mega_view_root_chain_scan",
                "parent_count",
                "smallint",
                "NO",
                "none",
            ),
            (
                "mega_view_root_chain_scan",
                "first_parent",
                "text",
                "YES",
                "none",
            ),
            ("mega_view_commit_map", "filter_pk", "bigint", "NO", "none"),
            ("mega_view_commit_map", "seq_from", "bigint", "NO", "none"),
            ("mega_view_commit_map", "view_commit", "text", "YES", "none"),
            ("mega_view_commit_map", "view_tree", "text", "NO", "none"),
            ("mega_view_object", "object_id", "text", "NO", "none"),
            ("mega_view_object", "kind", "smallint", "NO", "none"),
            ("mega_view_object", "data", "bytea", "NO", "none"),
            (
                "mega_view_object",
                "created_at",
                "timestamp without time zone",
                "NO",
                "none",
            ),
            (
                "mega_view_object",
                "gc_marked_at",
                "timestamp without time zone",
                "YES",
                "none",
            ),
            ("mega_view_object_ref", "filter_pk", "bigint", "NO", "none"),
            ("mega_view_object_ref", "object_id", "text", "NO", "none"),
            ("mega_view_register_log", "id", "bigint", "NO", "default"),
            ("mega_view_register_log", "requester", "text", "NO", "none"),
            (
                "mega_view_register_log",
                "created_at",
                "timestamp without time zone",
                "NO",
                "default",
            ),
        ]
        .into_iter()
        .map(|(table, column, ty, nullable, default)| {
            format!("{table}|{column}|{ty}|{nullable}|{default}")
        })
        .collect::<Vec<_>>();
        expected_columns.sort();
        let mut actual_columns = actual_columns;
        actual_columns.sort();
        assert_eq!(actual_columns, expected_columns);

        assert_eq!(
            catalog_strings(
                &db,
                format!(
                    "SELECT table_name || '|' || column_name || '|' || column_default AS v \
                     FROM information_schema.columns WHERE table_schema = current_schema() \
                     AND table_name IN ({tables}) AND column_default IS NOT NULL \
                     AND NOT (table_name = 'mega_view_register_log' AND column_name = 'id') \
                     ORDER BY table_name, column_name"
                ),
            )
            .await,
            vec![
                "mega_view_filter|projected_seq|0".to_owned(),
                "mega_view_register_log|created_at|now()".to_owned(),
            ]
        );
        assert_eq!(
            catalog_strings(
                &db,
                "SELECT c.column_default AS v FROM information_schema.columns c \
                 WHERE c.table_schema = current_schema() \
                 AND c.table_name = 'mega_view_register_log' AND c.column_name = 'id'"
                    .to_owned(),
            )
            .await,
            vec!["nextval('mega_view_register_log_id_seq'::regclass)".to_owned()]
        );
        assert!(
            scalar_bool(
                &db,
                "SELECT pg_get_serial_sequence('mega_view_register_log', 'id') IS NOT NULL AS v",
            )
            .await,
            "register-log id owns its BIGSERIAL sequence"
        );

        let mut actual_indexes = catalog_strings(
            &db,
            format!(
                "SELECT t.relname || '|' || CASE WHEN i.indisprimary THEN 'P' \
                 WHEN i.indisunique THEN 'U' ELSE 'I' END || '|' \
                 || string_agg(a.attname, ',' ORDER BY key_column.ordinality) AS v \
                 FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid \
                 JOIN pg_namespace n ON n.oid = t.relnamespace \
                 JOIN unnest(i.indkey) WITH ORDINALITY AS key_column(attnum, ordinality) ON true \
                 JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = key_column.attnum \
                 WHERE n.nspname = current_schema() AND t.relname IN ({tables}) \
                 GROUP BY t.relname, i.indexrelid, i.indisprimary, i.indisunique \
                 ORDER BY t.relname, i.indexrelid"
            ),
        )
        .await;
        actual_indexes.sort();
        let mut expected_indexes = vec![
            "mega_view_filter|P|id",
            "mega_view_filter|U|filter_id",
            "mega_view|P|id",
            "mega_view|U|name,version",
            "mega_view|I|filter_pk",
            "mega_view_root_chain|P|seq",
            "mega_view_root_chain|U|commit_id",
            "mega_view_root_chain_scan|P|pos",
            "mega_view_commit_map|P|filter_pk,seq_from",
            "mega_view_commit_map|U|filter_pk,view_commit",
            "mega_view_object|P|object_id",
            "mega_view_object_ref|P|filter_pk,object_id",
            "mega_view_object_ref|I|object_id",
            "mega_view_register_log|P|id",
            "mega_view_register_log|I|requester,created_at",
        ]
        .into_iter()
        .map(str::to_owned)
        .collect::<Vec<_>>();
        expected_indexes.sort();
        assert_eq!(actual_indexes, expected_indexes);

        db.execute_unprepared(
            "INSERT INTO mega_view_commit_map (filter_pk, seq_from, view_commit, view_tree) \
             VALUES (1, 1, NULL, 'tree-a'), (1, 2, NULL, 'tree-b')",
        )
        .await
        .unwrap();
    }

    #[tokio::test]
    async fn view_tables_have_no_foreign_keys() {
        let db = view_db().await;
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM pg_constraint c \
                     JOIN pg_class source ON source.oid = c.conrelid \
                     JOIN pg_namespace source_ns ON source_ns.oid = source.relnamespace \
                     JOIN pg_class target ON target.oid = c.confrelid \
                     JOIN pg_namespace target_ns ON target_ns.oid = target.relnamespace \
                     WHERE c.contype = 'f' AND ((source_ns.nspname = current_schema() \
                     AND source.relname IN ({})) OR (target_ns.nspname = current_schema() \
                     AND target.relname IN ({})))",
                    view_tables_sql_list(),
                    view_tables_sql_list()
                ),
            )
            .await,
            0,
            "view tables do not use foreign keys"
        );
    }

    #[tokio::test]
    async fn view_tables_migration_up_replays_over_existing_schema() {
        let db = view_db().await;
        db.execute_unprepared(
            "INSERT INTO mega_view_filter \
             (id, filter_id, canonical_spec, algo_version, object_format, src_paths, push_enabled, created_at) \
             VALUES (1, 'filter', ':/src', 1, 'sha1', '[]'::jsonb, false, now())",
        )
        .await
        .unwrap();
        db.execute_unprepared(
            "INSERT INTO mega_view (id, name, version, filter_pk, created_by, created_at) \
             VALUES (1, 'named', 1, 1, 'token', now())",
        )
        .await
        .unwrap();
        db.execute_unprepared(
            "INSERT INTO mega_view_root_chain (seq, commit_id, tree_id) VALUES (1, 'commit', 'tree')",
        )
        .await
        .unwrap();
        db.execute_unprepared(
            "INSERT INTO mega_view_root_chain_scan (pos, commit_id, tree_id, parent_count) \
             VALUES (1, 'scan-commit', 'scan-tree', 0)",
        )
        .await
        .unwrap();
        db.execute_unprepared(
            "INSERT INTO mega_view_commit_map (filter_pk, seq_from, view_commit, view_tree) \
             VALUES (1, 1, 'view-commit', 'view-tree')",
        )
        .await
        .unwrap();
        db.execute_unprepared(
            "INSERT INTO mega_view_object (object_id, kind, data, created_at) \
             VALUES ('object', 2, decode('00', 'hex'), now())",
        )
        .await
        .unwrap();
        db.execute_unprepared(
            "INSERT INTO mega_view_object_ref (filter_pk, object_id) VALUES (1, 'object')",
        )
        .await
        .unwrap();
        db.execute_unprepared("INSERT INTO mega_view_register_log (requester) VALUES ('token')")
            .await
            .unwrap();

        let before_catalog = view_catalog_snapshot(&db).await;
        let before_counts = view_row_counts(&db).await;
        m20261006_000100_add_view_tables::Migration
            .up(&SchemaManager::new(&db))
            .await
            .unwrap();
        assert_eq!(view_catalog_snapshot(&db).await, before_catalog);
        assert_eq!(view_row_counts(&db).await, before_counts);
    }

    #[tokio::test]
    async fn view_tables_leave_existing_schema_unchanged() {
        let temp = tempfile::TempDir::new().unwrap();
        let db = test_db_connection(temp.path()).await;
        let migration_position = migration_names()
            .iter()
            .position(|name| name == VIEW_MIGRATION_NAME)
            .expect("view migration is registered");
        Migrator::up(&db, Some(migration_position.try_into().unwrap()))
            .await
            .unwrap();
        let before = existing_catalog_snapshot(&db).await;

        Migrator::up(&db, Some(1)).await.unwrap();

        assert_eq!(existing_catalog_snapshot(&db).await, before);
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM information_schema.tables \
                     WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' \
                     AND table_name IN ({})",
                    view_tables_sql_list()
                ),
            )
            .await,
            VIEW_TABLES.len() as i64
        );
    }

    fn view_fixture_time() -> chrono::NaiveDateTime {
        chrono::NaiveDate::from_ymd_opt(2026, 10, 6)
            .unwrap()
            .and_hms_micro_opt(1, 2, 3, 456_789)
            .unwrap()
    }

    #[tokio::test]
    async fn view_entities_round_trip() {
        let db = view_db().await;
        let timestamp = view_fixture_time();

        let filter = mega_view_filter::ActiveModel {
            id: Set(1),
            filter_id: Set("filter-id".to_owned()),
            canonical_spec: Set(":/src".to_owned()),
            algo_version: Set(1),
            object_format: Set("sha1".to_owned()),
            src_paths: Set(serde_json::json!(["/src"])),
            push_enabled: Set(false),
            projected_seq: Set(0),
            ready_seq: Set(None),
            warming_since: Set(None),
            last_access_at: Set(None),
            created_at: Set(timestamp),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view_filter::Entity::find_by_id(1)
                .one(&db)
                .await
                .unwrap(),
            Some(filter)
        );

        let view = mega_view::ActiveModel {
            id: Set(2),
            name: Set("agent/task".to_owned()),
            version: Set(1),
            filter_pk: Set(1),
            created_by: Set("token-name".to_owned()),
            created_at: Set(timestamp),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view::Entity::find_by_id(2).one(&db).await.unwrap(),
            Some(view)
        );

        let root_chain = mega_view_root_chain::ActiveModel {
            seq: Set(1),
            commit_id: Set("root-commit".to_owned()),
            tree_id: Set("root-tree".to_owned()),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view_root_chain::Entity::find_by_id(1)
                .one(&db)
                .await
                .unwrap(),
            Some(root_chain)
        );

        let scan = mega_view_root_chain_scan::ActiveModel {
            pos: Set(1),
            commit_id: Set("scan-commit".to_owned()),
            tree_id: Set("scan-tree".to_owned()),
            parent_count: Set(1),
            first_parent: Set(Some("parent".to_owned())),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view_root_chain_scan::Entity::find_by_id(1)
                .one(&db)
                .await
                .unwrap(),
            Some(scan)
        );

        let commit_map = mega_view_commit_map::ActiveModel {
            filter_pk: Set(1),
            seq_from: Set(1),
            view_commit: Set(Some("view-commit".to_owned())),
            view_tree: Set("view-tree".to_owned()),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view_commit_map::Entity::find_by_id((1, 1))
                .one(&db)
                .await
                .unwrap(),
            Some(commit_map)
        );

        let object = mega_view_object::ActiveModel {
            object_id: Set("object-id".to_owned()),
            kind: Set(2),
            data: Set(vec![0, 1, 2]),
            created_at: Set(timestamp),
            gc_marked_at: Set(None),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view_object::Entity::find_by_id("object-id")
                .one(&db)
                .await
                .unwrap(),
            Some(object)
        );

        let object_ref = mega_view_object_ref::ActiveModel {
            filter_pk: Set(1),
            object_id: Set("object-id".to_owned()),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view_object_ref::Entity::find_by_id((1, "object-id".to_owned()))
                .one(&db)
                .await
                .unwrap(),
            Some(object_ref)
        );

        let register_log = mega_view_register_log::ActiveModel {
            id: Default::default(),
            requester: Set("token-name".to_owned()),
            created_at: Set(timestamp),
        }
        .insert(&db)
        .await
        .unwrap();
        assert_eq!(
            mega_view_register_log::Entity::find_by_id(register_log.id)
                .one(&db)
                .await
                .unwrap(),
            Some(register_log)
        );
    }

    #[tokio::test]
    async fn view_tables_migration_rolls_back_and_recovers() {
        let temp = tempfile::TempDir::new().unwrap();
        let db = crate::jupiter::tests::test_blank_db_connection(temp.path()).await;
        db.execute_unprepared("CREATE VIEW mega_view_register_log AS SELECT 1 AS id")
            .await
            .unwrap();

        assert!(
            apply_migrations(&db, false).await.is_err(),
            "the final register-log index must reject a same-named view"
        );
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM information_schema.tables \
                     WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' \
                     AND table_name IN ({})",
                    view_tables_sql_list()
                ),
            )
            .await,
            0,
            "the failed migration leaves no partial view tables"
        );
        assert!(
            scalar_bool(
                &db,
                &format!(
                    "SELECT NOT EXISTS (SELECT 1 FROM seaql_migrations \
                     WHERE version = '{VIEW_MIGRATION_NAME}') AS v"
                ),
            )
            .await,
            "the failed migration is not recorded"
        );

        db.execute_unprepared("DROP VIEW mega_view_register_log")
            .await
            .unwrap();
        apply_migrations(&db, false).await.unwrap();
        assert_eq!(
            scalar_i64(
                &db,
                &format!(
                    "SELECT count(*)::bigint AS v FROM information_schema.tables \
                     WHERE table_schema = current_schema() AND table_type = 'BASE TABLE' \
                     AND table_name IN ({})",
                    view_tables_sql_list()
                ),
            )
            .await,
            VIEW_TABLES.len() as i64
        );
        assert!(
            scalar_bool(
                &db,
                &format!(
                    "SELECT EXISTS (SELECT 1 FROM seaql_migrations \
                     WHERE version = '{VIEW_MIGRATION_NAME}') AS v"
                ),
            )
            .await
        );
    }

    #[tokio::test]
    async fn import_repo_cleanups_migration_applies() {
        let names = migration_names();
        let at = names
            .iter()
            .position(|name| name == "m20260923_000100_import_repo_cleanups")
            .expect("registered");
        assert_eq!(
            names[at - 1],
            "m20260921_000100_fix_git_tag_unique",
            "appended after the migrations it was written against"
        );

        let temp = tempfile::TempDir::new().unwrap();
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.unwrap();
        assert!(
            scalar_bool(
                &db,
                "SELECT to_regclass('import_repo_cleanups') IS NOT NULL AS v"
            )
            .await
        );
        let index: String = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() \
                 AND tablename = 'import_repo_cleanups' \
                 AND indexname = 'idx_import_repo_cleanups_path_state_id'",
            ))
            .await
            .unwrap()
            .expect("the (path, state, id) index exists")
            .try_get("", "indexdef")
            .unwrap();
        assert!(index.ends_with("(path, state, id)"), "{index}");
        assert!(
            db.execute_unprepared(
                "INSERT INTO import_repo_cleanups (id, path, repo_id, state, requester) \
                 VALUES (1, '/third-party/x', 1, 'pending', 'anonymous')"
            )
            .await
            .is_err(),
            "state is only detached or swept"
        );

        // Re-running `up` over the existing table and index is a no-op.
        let manager = SchemaManager::new(&db);
        m20260923_000100_import_repo_cleanups::Migration
            .up(&manager)
            .await
            .unwrap();

        // `down` keeps a ledger that still has rows, including one whose
        // insert is still in flight on another connection when `down` starts.
        let exists = "SELECT to_regclass('import_repo_cleanups') IS NOT NULL AS v";
        let insert = "INSERT INTO import_repo_cleanups (id, path, repo_id, state, requester) \
                      VALUES (1, '/third-party/x', 1, 'detached', 'anonymous')";
        let txn = db.begin().await.unwrap();
        txn.execute_unprepared(insert).await.unwrap();
        let down_db = db.clone();
        let down = tokio::spawn(async move {
            m20260923_000100_import_repo_cleanups::Migration
                .down(&SchemaManager::new(&down_db))
                .await
        });
        // Commit only once `down` is queued on the table lock.
        let mut waiting = false;
        for _ in 0..200 {
            let row = txn
                .query_one_raw(Statement::from_string(
                    DbBackend::Postgres,
                    "SELECT EXISTS (SELECT 1 FROM pg_locks \
                     WHERE relation = 'import_repo_cleanups'::regclass AND NOT granted \
                     AND database = (SELECT oid FROM pg_database WHERE datname = current_database())) \
                     AS v",
                ))
                .await
                .unwrap()
                .unwrap();
            if row.try_get::<bool>("", "v").unwrap() {
                waiting = true;
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        assert!(waiting, "down waits for the open insert");
        txn.commit().await.unwrap();
        assert!(
            down.await.unwrap().is_err(),
            "down sees the committed row and refuses"
        );
        assert!(scalar_bool(&db, exists).await);
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (SELECT 1 FROM import_repo_cleanups) AS v"
            )
            .await
        );

        // An empty ledger is dropped, and `up` recreates it.
        db.execute_unprepared("DELETE FROM import_repo_cleanups")
            .await
            .unwrap();
        m20260923_000100_import_repo_cleanups::Migration
            .down(&manager)
            .await
            .unwrap();
        assert!(!scalar_bool(&db, exists).await);
        m20260923_000100_import_repo_cleanups::Migration
            .down(&manager)
            .await
            .unwrap();
        m20260923_000100_import_repo_cleanups::Migration
            .up(&manager)
            .await
            .unwrap();
        assert!(scalar_bool(&db, exists).await);
    }

    async fn alias_db() -> sea_orm::DatabaseConnection {
        let temp = tempfile::TempDir::new().unwrap();
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, true).await.unwrap();
        db
    }

    async fn insert_repo(db: &sea_orm::DatabaseConnection, id: i64, path: &str) {
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO git_repo (id, repo_path, repo_name, created_at, updated_at) \
             VALUES ($1, $2, 'r', now(), now())",
            [id.into(), path.into()],
        ))
        .await
        .unwrap();
    }

    async fn repo_paths(db: &sea_orm::DatabaseConnection) -> Vec<(i64, String)> {
        db.query_all_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT id, repo_path FROM git_repo ORDER BY id",
        ))
        .await
        .unwrap()
        .iter()
        .map(|row| {
            (
                row.try_get("", "id").unwrap(),
                row.try_get("", "repo_path").unwrap(),
            )
        })
        .collect()
    }

    async fn run_alias_migration(db: &sea_orm::DatabaseConnection) {
        let txn = db.begin().await.unwrap();
        m20260923_000200_canonicalize_import_repo_paths::Migration
            .up(&SchemaManager::new(&txn))
            .await
            .unwrap();
        txn.commit().await.unwrap();
    }

    async fn rewrite_aliases(db: &sea_orm::DatabaseConnection) -> AliasRewrite {
        let txn = db.begin().await.unwrap();
        let summary = canonicalize_import_repo_paths(&txn).await.unwrap();
        txn.commit().await.unwrap();
        summary
    }

    #[tokio::test]
    async fn import_repo_alias_rows_canonicalized() {
        let names = migration_names();
        let expected = [
            "m20260923_000200_canonicalize_import_repo_paths",
            "m20260925_000100_media_paging",
            "m20261005_000100_add_mst2_publication_request_digest",
            "m20261005_000200_add_mst2_native_head",
            "m20261005_000100_add_mst2_retention_durability",
            "m20261005_000200_harden_mst2_retention_graph",
            "m20261005_000300_add_mst2_metadata_install",
            VIEW_MIGRATION_NAME,
            "m20261007_000100_add_mst2_snapshot_sessions",
            "m20261007_000200_add_mst2_metadata_generations",
            "m20261007_000300_add_mst2_metadata_lifetime_history",
            "m20261007_000400_add_mst2_qualified_metadata_gc",
            "m20261007_000500_add_mst2_install_capability",
            "m20261007_000600_add_mst2_storage_routes",
            "m20261008_000100_add_mst2_chunk_maps",
            "m20261008_000200_add_mst2_rooted_qualified_family",
            "m20261008_000300_add_mst2_chunk_map_retention",
            "m20261008_000400_add_mst2_reader_retention",
            "m20261008_000500_fix_mst2_native_runtime",
            "m20261008_000600_fix_mst2_descriptor_wire",
            "m20261009_000100_upgrade_qualified_publication_handoff",
            "m20261015_000100_trace_identity",
            "m20261015_000200_trace_publication",
            "m20261015_000300_trace_projection",
            "m20261015_000400_trace_legacy_purge",
            "m20261111_000100_trace_legacy_fence_schema",
            "m20261124_000100_add_cl_ci_check_columns",
            "m20261129_000100_vault_create_once",
            "m20261129_000200_github_sync_outbox",
            "m20261129_000300_github_sync_outbox_fifo_lease",
            "m20261129_000400_github_sync_cursor",
            "m20261129_000500_github_sync_intent",
            "m20261128_000100_drop_bot_tables",
            "m20261129_000700_rename_idx_mr_path_link",
            "m20261202_000100_trace_typed_objects",
            "m20261202_000200_trace_typed_object_immutable",
            "m20261202_000300_trace_typed_storage_state",
            "m20261202_000400_trace_typed_activation",
            "m20261202_000500_trace_typed_fence_hardening",
            "m20261202_000600_trace_typed_admission",
            "m20261202_000700_trace_typed_reservation",
            "m20261210_000100_access_token_expiry",
            "m20261222_000100_mst2_lease_authorization",
            "m20261222_000200_mst2_storage_locator_and_projection",
            "m20261222_000300_mst2_composite_namespaces",
            "m20261222_000400_mst2_publication_writers_and_scopes",
            "m20261222_000500_mst2_retention_gc_log",
            "m20261222_000100_trace_snapshot",
        ]
        .map(str::to_owned);
        assert_eq!(
            &names[names.len() - expected.len()..],
            expected.as_slice(),
            "the complete native migration suffix follows media paging in registered order"
        );
        let db = alias_db().await;
        insert_repo(&db, 1, "/third-party//a").await;
        insert_repo(&db, 2, "/third-party/b/").await;
        insert_repo(&db, 3, "/third-party/./c").await;
        insert_repo(&db, 4, "/third-party/d").await;
        db.execute_unprepared(
            "INSERT INTO import_refs \
             (id, repo_id, ref_name, ref_git_id, ref_type, default_branch, created_at, updated_at) \
             VALUES (100, 1, 'refs/heads/main', 'aaaa', 'branch', true, now(), now())",
        )
        .await
        .unwrap();

        let summary = rewrite_aliases(&db).await;
        assert_eq!(
            summary,
            AliasRewrite {
                rewritten: 3,
                collisions: 0,
                invalid: 0,
            }
        );
        assert_eq!(
            repo_paths(&db).await,
            vec![
                (1, "/third-party/a".to_owned()),
                (2, "/third-party/b".to_owned()),
                (3, "/third-party/c".to_owned()),
                (4, "/third-party/d".to_owned()),
            ]
        );
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (SELECT 1 FROM import_refs WHERE id = 100 AND repo_id = 1) AS v"
            )
            .await,
            "refs stay with the same repo_id"
        );
    }

    #[tokio::test]
    async fn import_repo_alias_collision_left_untouched() {
        use std::{
            io::Write,
            sync::{Arc, Mutex},
        };

        #[derive(Clone)]
        struct Capture(Arc<Mutex<Vec<u8>>>);
        impl Write for Capture {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                self.0.lock().unwrap().extend_from_slice(buf);
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for Capture {
            type Writer = Capture;
            fn make_writer(&'a self) -> Self::Writer {
                self.clone()
            }
        }
        let buffer = Arc::new(Mutex::new(Vec::new()));
        let subscriber = tracing_subscriber::fmt()
            .with_writer(Capture(buffer.clone()))
            .with_max_level(tracing::Level::WARN)
            .with_ansi(false)
            .finish();
        // Thread-local: the rewrite runs on this test's single-threaded runtime.
        let _capture = tracing::subscriber::set_default(subscriber);
        // Only this migration's events: sqlx's slow-statement WARNs land on
        // the same thread under load.
        let target = format!(
            "WARN {}:",
            module_path!().replace(
                "::tests",
                "::m20260923_000200_canonicalize_import_repo_paths"
            )
        );
        let warnings = || -> Vec<String> {
            String::from_utf8(buffer.lock().unwrap().clone())
                .unwrap()
                .lines()
                .filter(|line| line.contains(&target))
                .map(str::to_owned)
                .collect()
        };

        let db = alias_db().await;
        insert_repo(&db, 10, "/third-party/x").await;
        insert_repo(&db, 11, "/third-party//x").await;
        let summary = rewrite_aliases(&db).await;
        assert_eq!(
            summary,
            AliasRewrite {
                rewritten: 0,
                collisions: 1,
                invalid: 0,
            }
        );
        assert_eq!(
            repo_paths(&db).await,
            vec![
                (10, "/third-party/x".to_owned()),
                (11, "/third-party//x".to_owned()),
            ]
        );
        // One warning per collision, naming only the repo_id and the canonical
        // path, never the stored alias (GC-FU-05).
        let logged = warnings();
        assert_eq!(logged.len(), 1, "{logged:?}");
        assert!(
            logged[0].contains("repo_id=11") && logged[0].contains("canonical=/third-party/x"),
            "{logged:?}"
        );
        assert!(!logged[0].contains("//x"), "{logged:?}");

        // Two aliases of a free canonical path: the older one takes it.
        insert_repo(&db, 13, "/third-party//y").await;
        insert_repo(&db, 14, "/third-party/y/").await;
        let summary = rewrite_aliases(&db).await;
        assert_eq!((summary.rewritten, summary.collisions), (1, 2));
        let paths = repo_paths(&db).await;
        assert!(
            paths.contains(&(13, "/third-party/y".to_owned())),
            "{paths:?}"
        );
        assert!(
            paths.contains(&(14, "/third-party/y/".to_owned())),
            "{paths:?}"
        );

        // Paths with no canonical form stay as they are, counted apart, and
        // the warning names only the repo_id.
        insert_repo(&db, 15, "/third-party/../z").await;
        insert_repo(&db, 16, "/third-party\\w").await;
        let summary = rewrite_aliases(&db).await;
        assert_eq!(
            (summary.rewritten, summary.collisions, summary.invalid),
            (0, 2, 2)
        );
        let paths = repo_paths(&db).await;
        assert!(
            paths.contains(&(15, "/third-party/../z".to_owned())),
            "{paths:?}"
        );
        assert!(
            paths.contains(&(16, "/third-party\\w".to_owned())),
            "{paths:?}"
        );
        let logged = warnings();
        for id in ["repo_id=15", "repo_id=16"] {
            assert!(logged.iter().any(|line| line.contains(id)), "{logged:?}");
        }
        assert!(
            logged.iter().all(|line| !line.contains("//")
                && !line.contains("/third-party/y/")
                && !line.contains("../z")
                && !line.contains("\\w")),
            "{logged:?}"
        );

        // An alias whose insert is still open on another connection when the
        // rewrite starts is not missed: the rewrite waits for it.
        let txn = db.begin().await.unwrap();
        txn.execute_unprepared(
            "INSERT INTO git_repo (id, repo_path, repo_name, created_at, updated_at) \
             VALUES (17, '/third-party//late', 'r', now(), now())",
        )
        .await
        .unwrap();
        let rewrite_db = db.clone();
        let rewrite = tokio::spawn(async move { rewrite_aliases(&rewrite_db).await });
        let mut waiting = false;
        for _ in 0..200 {
            let row = txn
                .query_one_raw(Statement::from_string(
                    DbBackend::Postgres,
                    "SELECT EXISTS (SELECT 1 FROM pg_locks \
                     WHERE relation = 'git_repo'::regclass AND NOT granted \
                     AND database = (SELECT oid FROM pg_database WHERE datname = current_database())) \
                     AS v",
                ))
                .await
                .unwrap()
                .unwrap();
            if row.try_get::<bool>("", "v").unwrap() {
                waiting = true;
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        assert!(waiting, "the rewrite waits for the open insert");
        txn.commit().await.unwrap();
        assert_eq!(rewrite.await.unwrap().rewritten, 1);
        assert!(
            repo_paths(&db)
                .await
                .contains(&(17, "/third-party/late".to_owned()))
        );
    }

    #[tokio::test]
    async fn import_repo_alias_migration_idempotent() {
        let db = alias_db().await;
        insert_repo(&db, 1, "/third-party//a/").await;
        insert_repo(&db, 2, "/third-party/b").await;
        run_alias_migration(&db).await;
        let snapshot = "SELECT string_agg(id || '=' || repo_path || '@' || updated_at, ',' ORDER BY id) \
                        AS v FROM git_repo";
        let read = |db: &sea_orm::DatabaseConnection| {
            let db = db.clone();
            async move {
                db.query_one_raw(Statement::from_string(DbBackend::Postgres, snapshot))
                    .await
                    .unwrap()
                    .unwrap()
                    .try_get::<String>("", "v")
                    .unwrap()
            }
        };
        let first = read(&db).await;
        run_alias_migration(&db).await;
        assert_eq!(read(&db).await, first, "a second run changes nothing");
        assert_eq!(rewrite_aliases(&db).await, AliasRewrite::default());
        assert_eq!(
            repo_paths(&db).await,
            vec![
                (1, "/third-party/a".to_owned()),
                (2, "/third-party/b".to_owned()),
            ]
        );
    }

    #[tokio::test]
    async fn import_repo_alias_non_default_import_dir() {
        use crate::jupiter::storage::{
            base_storage::{BaseStorage, StorageConnector},
            git_db_storage::GitDbStorage,
        };

        let db = alias_db().await;
        insert_repo(&db, 21, "/vendor//lib/").await;
        run_alias_migration(&db).await;
        let git_db = GitDbStorage {
            base: BaseStorage::new(std::sync::Arc::new(db)),
        };
        let found = git_db
            .find_git_repo_exact_match("/vendor/lib")
            .await
            .unwrap()
            .expect("canonical lookup hits the rewritten row");
        assert_eq!(found.id, 21);
    }

    // ---- BRH-11 (EX-BRH-01): 19 atomic schema verification gates ----

    const DROP_BOT_TABLES_MIGRATION_NAME: &str = "m20261128_000100_drop_bot_tables";

    async fn brh11_current_schema(db: &sea_orm::DatabaseConnection) -> String {
        db.query_one_raw(Statement::from_string(
            DbBackend::Postgres,
            "SELECT current_schema() AS s",
        ))
        .await
        .unwrap()
        .unwrap()
        .try_get::<String>("", "s")
        .unwrap()
    }

    async fn brh11_table_exists_in_schema(
        db: &sea_orm::DatabaseConnection,
        schema: &str,
        table: &str,
    ) -> bool {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = $1 AND table_name = $2
                 ) AS present",
                [schema.into(), table.into()],
            ))
            .await
            .unwrap()
            .unwrap();
        row.try_get::<bool>("", "present").unwrap()
    }

    async fn brh11_type_exists_in_schema(
        db: &sea_orm::DatabaseConnection,
        schema: &str,
        type_name: &str,
    ) -> bool {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT EXISTS (
                    SELECT 1 FROM pg_type t
                    JOIN pg_namespace n ON n.oid = t.typnamespace
                    WHERE n.nspname = $1 AND t.typname = $2
                 ) AS present",
                [schema.into(), type_name.into()],
            ))
            .await
            .unwrap()
            .unwrap();
        row.try_get::<bool>("", "present").unwrap()
    }

    async fn brh11_migrate_to_prior(db: &sea_orm::DatabaseConnection) {
        let all = Migrator::migrations();
        let idx = all
            .iter()
            .position(|m| m.name() == DROP_BOT_TABLES_MIGRATION_NAME)
            .expect("BRH-11 migration must be registered");
        Migrator::up(db, Some(idx as u32))
            .await
            .expect("migrations prior to BRH-11 should apply");
    }

    async fn brh11_assert_rollback_keeps_table(table: &str) {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_blank_db_connection(root.path()).await;
        brh11_migrate_to_prior(&db).await;
        let schema = brh11_current_schema(&db).await;

        // Fault injection: create a dependent view on `bots` so the final
        // `DROP TABLE bots` inside the migration's single transaction fails.
        db.execute_unprepared("CREATE VIEW v_brh11_block_bots AS SELECT id FROM bots")
            .await
            .expect("create dependent view on bots");

        let err = Migrator::up(&db, None).await;
        assert!(
            err.is_err(),
            "dependent view on bots must cause BRH-11 migration to fail and roll back"
        );
        assert!(
            brh11_table_exists_in_schema(&db, &schema, table).await,
            "after single-transaction rollback, {table} must still exist in {schema}"
        );
    }

    /// Preserves BRH-11's historical ordering slot immediately after
    /// `m20261129_000500_github_sync_intent` (the test name is retained for
    /// BRH-11's `--exact` verification command; MRCL-02 later appended
    /// `m20261129_000700_rename_idx_mr_path_link` after BRH-11).
    #[test]
    fn drop_bot_tables_is_last() {
        let names = migration_names();
        let intent_pos = names
            .iter()
            .position(|n| n == "m20261129_000500_github_sync_intent")
            .expect("m20261129_000500_github_sync_intent must be registered");
        let drop_pos = names
            .iter()
            .position(|n| n == DROP_BOT_TABLES_MIGRATION_NAME)
            .expect("BRH-11 migration must be registered");
        assert_eq!(
            drop_pos,
            intent_pos + 1,
            "BRH-11 migration must remain registered immediately after m20261129_000500_github_sync_intent"
        );
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_bot_installations() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_table_exists_in_schema(&db, &schema, "bot_installations").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_bot_tokens() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_table_exists_in_schema(&db, &schema, "bot_tokens").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_bot_keys() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_table_exists_in_schema(&db, &schema, "bot_keys").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_bots() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_table_exists_in_schema(&db, &schema, "bots").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_bot_status_enum() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_type_exists_in_schema(&db, &schema, "bot_status_enum").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_permission_scope_enum() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_type_exists_in_schema(&db, &schema, "permission_scope_enum").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_installation_target_type_enum() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_type_exists_in_schema(&db, &schema, "installation_target_type_enum").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_removes_installation_bot_status_enum() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(!brh11_type_exists_in_schema(&db, &schema, "installation_bot_status_enum").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_keeps_actor_type_enum() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(brh11_type_exists_in_schema(&db, &schema, "actor_type_enum").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_keeps_target_type_enum() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(brh11_type_exists_in_schema(&db, &schema, "target_type_enum").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_keeps_audit_action_enum() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();
        let schema = brh11_current_schema(&db).await;
        assert!(brh11_type_exists_in_schema(&db, &schema, "audit_action_enum").await);
    }

    #[tokio::test]
    async fn drop_bot_tables_keeps_audit_rows() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_blank_db_connection(root.path()).await;
        brh11_migrate_to_prior(&db).await;

        db.execute_unprepared(
            "INSERT INTO audit_logs \
             (id, actor_id, actor_type, action, target_type, target_id, metadata, created_at) \
             VALUES (911001, 42, 'bot'::actor_type_enum, 'create'::audit_action_enum, \
                     'bot'::target_type_enum, 42, NULL, now())",
        )
        .await
        .expect("seed bot audit row prior to BRH-11");

        Migrator::up(&db, None)
            .await
            .expect("BRH-11 migration must apply with existing bot audit rows");

        let row = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT actor_type::text AS actor_type, target_type::text AS target_type \
                 FROM audit_logs WHERE id = 911001",
            ))
            .await
            .unwrap()
            .expect("audit row must remain readable after BRH-11");
        assert_eq!(row.try_get::<String>("", "actor_type").unwrap(), "bot");
        assert_eq!(row.try_get::<String>("", "target_type").unwrap(), "bot");
    }

    #[tokio::test]
    async fn drop_bot_tables_sql_is_idempotent() {
        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_db_connection(root.path()).await;
        apply_migrations(&db, true).await.unwrap();

        // Execute BRH-11 up SQL directly a second time on an already-migrated schema,
        // and verify forward-only down() is a no-op.
        let manager = SchemaManager::new(&db);
        super::m20261128_000100_drop_bot_tables::Migration
            .up(&manager)
            .await
            .expect("re-running BRH-11 up SQL must succeed idempotently");
        super::m20261128_000100_drop_bot_tables::Migration
            .down(&manager)
            .await
            .expect("BRH-11 down must be a forward-only no-op");
    }

    #[tokio::test]
    async fn drop_bot_tables_is_schema_scoped() {
        const TABLES: [&str; 4] = ["bot_installations", "bot_tokens", "bot_keys", "bots"];
        const ENUMS: [&str; 4] = [
            "bot_status_enum",
            "permission_scope_enum",
            "installation_target_type_enum",
            "installation_bot_status_enum",
        ];

        let root = tempfile::tempdir().unwrap();
        let db = crate::jupiter::tests::test_blank_db_connection(root.path()).await;
        brh11_migrate_to_prior(&db).await;
        let schema = brh11_current_schema(&db).await;
        assert_ne!(
            schema, "public",
            "test_blank_db_connection must isolate active schema ahead of public on search_path"
        );

        // Seed all 4 bot tables and all 4 bot-only enum types in `public`, which sits
        // directly behind `schema` on search_path (`{schema},public`) in this isolated test DB.
        db.execute_unprepared(
            "CREATE TYPE public.bot_status_enum AS ENUM ('enabled'); \
             CREATE TYPE public.permission_scope_enum AS ENUM ('read_only'); \
             CREATE TYPE public.installation_target_type_enum AS ENUM ('repository'); \
             CREATE TYPE public.installation_bot_status_enum AS ENUM ('enabled'); \
             CREATE TABLE public.bots (id BIGINT PRIMARY KEY); \
             CREATE TABLE public.bot_keys (id BIGINT PRIMARY KEY); \
             CREATE TABLE public.bot_tokens (id BIGINT PRIMARY KEY); \
             CREATE TABLE public.bot_installations (id BIGINT PRIMARY KEY);",
        )
        .await
        .expect("seed same-named bot tables and enums in public schema");

        // Run BRH-11 via Migrator::up (drops objects in `schema`), then invoke up() a second
        // time after `schema` is empty so any unqualified DROP TABLE/TYPE would fall through
        // search_path into `public` and fail this test.
        let run_result = Migrator::up(&db, None).await;
        let second_run_result = if run_result.is_ok() {
            super::m20261128_000100_drop_bot_tables::Migration
                .up(&SchemaManager::new(&db))
                .await
        } else {
            Ok(())
        };

        let mut active_tables = Vec::with_capacity(TABLES.len());
        let mut public_tables = Vec::with_capacity(TABLES.len());
        for table in TABLES {
            active_tables.push((
                table,
                brh11_table_exists_in_schema(&db, &schema, table).await,
            ));
            public_tables.push((
                table,
                brh11_table_exists_in_schema(&db, "public", table).await,
            ));
        }

        let mut active_enums = Vec::with_capacity(ENUMS.len());
        let mut public_enums = Vec::with_capacity(ENUMS.len());
        for ty in ENUMS {
            active_enums.push((ty, brh11_type_exists_in_schema(&db, &schema, ty).await));
            public_enums.push((ty, brh11_type_exists_in_schema(&db, "public", ty).await));
        }

        // ER-13: always clean up seeded `public` objects before asserting.
        db.execute_unprepared(
            "DROP TABLE IF EXISTS public.bot_installations; \
             DROP TABLE IF EXISTS public.bot_tokens; \
             DROP TABLE IF EXISTS public.bot_keys; \
             DROP TABLE IF EXISTS public.bots; \
             DROP TYPE IF EXISTS public.bot_status_enum; \
             DROP TYPE IF EXISTS public.permission_scope_enum; \
             DROP TYPE IF EXISTS public.installation_target_type_enum; \
             DROP TYPE IF EXISTS public.installation_bot_status_enum;",
        )
        .await
        .expect("clean up seeded public objects");

        run_result.expect("BRH-11 migration should succeed");
        second_run_result.expect("second schema-qualified BRH-11 up should succeed");
        for (table, exists) in active_tables {
            assert!(!exists, "{table} must be dropped in active schema {schema}");
        }
        for (ty, exists) in active_enums {
            assert!(!exists, "{ty} must be dropped in active schema {schema}");
        }
        for (table, exists) in public_tables {
            assert!(
                exists,
                "same-named table public.{table} on search_path must remain untouched"
            );
        }
        for (ty, exists) in public_enums {
            assert!(
                exists,
                "same-named enum public.{ty} on search_path must remain untouched"
            );
        }
    }

    #[tokio::test]
    async fn drop_bot_tables_rollback_keeps_bot_installations() {
        brh11_assert_rollback_keeps_table("bot_installations").await;
    }

    #[tokio::test]
    async fn drop_bot_tables_rollback_keeps_bot_tokens() {
        brh11_assert_rollback_keeps_table("bot_tokens").await;
    }

    #[tokio::test]
    async fn drop_bot_tables_rollback_keeps_bot_keys() {
        brh11_assert_rollback_keeps_table("bot_keys").await;
    }

    #[tokio::test]
    async fn drop_bot_tables_rollback_keeps_bots() {
        brh11_assert_rollback_keeps_table("bots").await;
    }

    #[tokio::test]
    async fn vault_create_once_registered_and_replayable() {
        use crate::jupiter::{
            storage::{
                base_storage::{BaseStorage, StorageConnector},
                vault_storage::VaultStorage,
            },
            tests::test_blank_db_connection,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        // Apply all migrations prior to vault_create_once so we can seed pre-existing vault rows.
        let all = Migrator::migrations();
        let target_name = "m20261129_000100_vault_create_once";
        let target_idx = all
            .iter()
            .position(|m| m.name() == target_name)
            .expect("vault_create_once migration must be registered");
        let prior_count = target_idx as u32;
        Migrator::up(&db, Some(prior_count))
            .await
            .expect("apply prior migrations");

        let vault = VaultStorage {
            base: BaseStorage::new(std::sync::Arc::new(db.clone())),
        };
        vault
            .save("preexisting/key-a", b"ciphertext-a".to_vec())
            .await
            .expect("seed existing vault row a");
        vault
            .save("preexisting/key-b", b"ciphertext-b".to_vec())
            .await
            .expect("seed existing vault row b");

        // First non-destructive apply creates vault_create_once and preserves existing vault rows.
        apply_migrations(&db, false)
            .await
            .expect("first apply_migrations");
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'vault_create_once'
                      AND column_name = 'logical_name'
                ) AND EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'vault_create_once'
                      AND column_name = 'created_at'
                ) AS v"
            )
            .await,
            "vault_create_once table must have logical_name and created_at columns"
        );
        assert_eq!(
            vault
                .load("preexisting/key-a")
                .await
                .expect("load a")
                .expect("row a")
                .value,
            b"ciphertext-a"
        );
        assert_eq!(
            vault
                .load("preexisting/key-b")
                .await
                .expect("load b")
                .expect("row b")
                .value,
            b"ciphertext-b"
        );

        // Replay is idempotent and preserves existing vault rows.
        apply_migrations(&db, false)
            .await
            .expect("replay apply_migrations");
        assert_eq!(
            vault
                .load("preexisting/key-a")
                .await
                .expect("load a after replay")
                .expect("row a")
                .value,
            b"ciphertext-a"
        );
        assert_eq!(
            vault
                .load("preexisting/key-b")
                .await
                .expect("load b after replay")
                .expect("row b")
                .value,
            b"ciphertext-b"
        );
    }

    #[tokio::test]
    async fn vault_create_once_retry_preserves_existing_vault() {
        use crate::jupiter::{
            storage::{
                base_storage::{BaseStorage, StorageConnector},
                vault_storage::VaultStorage,
            },
            tests::test_blank_db_connection,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000100_vault_create_once")
            .expect("vault_create_once registered");
        let prior_count = target_idx as u32;
        Migrator::up(&db, Some(prior_count))
            .await
            .expect("apply prior migrations");

        let vault = VaultStorage {
            base: BaseStorage::new(std::sync::Arc::new(db.clone())),
        };
        vault
            .save("preexisting/retry-key", b"ciphertext-retry".to_vec())
            .await
            .expect("seed existing vault row");

        // Inject a CREATE TABLE collision via a conflicting domain of the same name
        // (a domain occupies pg_type without pg_class, so CREATE TABLE IF NOT EXISTS fails).
        db.execute_unprepared("CREATE DOMAIN vault_create_once AS INT")
            .await
            .expect("inject conflicting domain");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "migration must fail when vault_create_once name is blocked by a conflicting domain"
        );
        assert_eq!(
            vault
                .load("preexisting/retry-key")
                .await
                .expect("load after failure")
                .expect("row after failure")
                .value,
            b"ciphertext-retry"
        );

        // Repair the conflicting object and retry forward-only migration.
        db.execute_unprepared("DROP DOMAIN vault_create_once")
            .await
            .expect("remove conflicting domain");
        apply_migrations(&db, false)
            .await
            .expect("retry apply_migrations after repair");
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.tables
                    WHERE table_schema = current_schema()
                      AND table_name = 'vault_create_once'
                ) AS v"
            )
            .await
        );
        assert_eq!(
            vault
                .load("preexisting/retry-key")
                .await
                .expect("load after retry")
                .expect("row after retry")
                .value,
            b"ciphertext-retry"
        );
    }

    async fn seed_push_queue_row_for_outbox_migration_test(
        db: &sea_orm::DatabaseConnection,
        operation_id: &str,
        path: &str,
    ) -> i64 {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO push_queue (kind, operation_id, path, old_id, new_id, payload, status, heartbeat_at, enqueued_at, updated_at)
                 VALUES ('push'::push_queue_kind_enum, $1, $2, $3, $4, '{}'::jsonb, 'Done'::push_queue_status_enum, now(), now(), now())
                 RETURNING id",
                [
                    operation_id.into(),
                    path.into(),
                    "0".repeat(40).into(),
                    "1".repeat(40).into(),
                ],
            ))
            .await
            .expect("seed push_queue row")
            .expect("returning id");
        row.try_get::<i64>("", "id").expect("id column")
    }

    async fn snapshot_push_queue_rows(
        db: &sea_orm::DatabaseConnection,
    ) -> Vec<(i64, String, String, String, String)> {
        let rows = db
            .query_all_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT id, operation_id, path, old_id, new_id FROM push_queue ORDER BY id",
            ))
            .await
            .expect("query push_queue snapshot");
        rows.into_iter()
            .map(|r| {
                (
                    r.try_get::<i64>("", "id").unwrap(),
                    r.try_get::<String>("", "operation_id").unwrap(),
                    r.try_get::<String>("", "path").unwrap(),
                    r.try_get::<String>("", "old_id").unwrap(),
                    r.try_get::<String>("", "new_id").unwrap(),
                )
            })
            .collect()
    }

    async fn snapshot_table_schema(
        db: &sea_orm::DatabaseConnection,
        table_name: &str,
    ) -> Vec<(String, String, String)> {
        let rows = db
            .query_all_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT column_name, data_type, is_nullable
                 FROM information_schema.columns
                 WHERE table_schema = current_schema() AND table_name = $1
                 ORDER BY ordinal_position",
                [table_name.into()],
            ))
            .await
            .expect("query schema snapshot");
        rows.into_iter()
            .map(|r| {
                (
                    r.try_get::<String>("", "column_name").unwrap(),
                    r.try_get::<String>("", "data_type").unwrap(),
                    r.try_get::<String>("", "is_nullable").unwrap(),
                )
            })
            .collect()
    }

    #[tokio::test]
    async fn github_sync_outbox_registered_and_upgrades() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_name = "m20261129_000200_github_sync_outbox";
        let target_idx = all
            .iter()
            .position(|m| m.name() == target_name)
            .expect("github_sync_outbox migration must be registered");
        let prior_count = target_idx as u32;
        Migrator::up(&db, Some(prior_count))
            .await
            .expect("apply migrations prior to github_sync_outbox");

        let seeded_id =
            seed_push_queue_row_for_outbox_migration_test(&db, "op-ox67-pre", "/projects/alpha")
                .await;
        let pre_rows = snapshot_push_queue_rows(&db).await;

        apply_migrations(&db, false)
            .await
            .expect("non-destructive upgrade applies github_sync_outbox");

        assert_eq!(
            snapshot_push_queue_rows(&db).await,
            pre_rows,
            "existing push_queue rows must be preserved verbatim"
        );

        let schema = snapshot_table_schema(&db, "github_sync_outbox").await;
        assert!(
            schema.iter().any(|(c, _, _)| c == "row_id")
                && schema.iter().any(|(c, _, _)| c == "queue_id")
                && schema.iter().any(|(c, _, _)| c == "binding_id")
                && schema
                    .iter()
                    .any(|(c, t, _)| c == "payload" && t == "bytea"),
            "unexpected github_sync_outbox schema: {schema:?}"
        );

        // AC-2 + AC-3: opaque binary payload roundtrips byte-for-byte and allocates persistent row_id.
        let payload_bytes: Vec<u8> = vec![0x00, 0x01, 0x7f, 0x80, 0xfe, 0xff, b'a', b'z'];
        let inserted = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_outbox (queue_id, binding_id, payload)
                 VALUES ($1, $2, $3) RETURNING row_id, payload",
                [
                    seeded_id.into(),
                    "bind-alpha".into(),
                    payload_bytes.clone().into(),
                ],
            ))
            .await
            .expect("insert outbox row")
            .expect("returning row");
        let row_id: i64 = inserted.try_get("", "row_id").expect("row_id");
        let roundtrip: Vec<u8> = inserted.try_get("", "payload").expect("payload");
        assert!(row_id >= 1);
        assert_eq!(roundtrip, payload_bytes);

        // AC-1: (queue_id, binding_id) is unique.
        let dup_err = db
            .execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_outbox (queue_id, binding_id, payload)
                 VALUES ($1, $2, $3)",
                [
                    seeded_id.into(),
                    "bind-alpha".into(),
                    b"other".to_vec().into(),
                ],
            ))
            .await;
        assert!(
            dup_err.is_err(),
            "(queue_id, binding_id) unique constraint must reject duplicate key"
        );
    }

    #[tokio::test]
    async fn github_sync_outbox_failure_retry_preserves_rows() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000200_github_sync_outbox")
            .expect("github_sync_outbox registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");

        let _ =
            seed_push_queue_row_for_outbox_migration_test(&db, "op-ox67-retry", "/projects/beta")
                .await;
        let pre_rows = snapshot_push_queue_rows(&db).await;

        // Inject a conflicting pg_type domain so CREATE TABLE IF NOT EXISTS fails cleanly.
        db.execute_unprepared("CREATE DOMAIN github_sync_outbox AS INT")
            .await
            .expect("inject conflicting domain");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "conflicting catalog object must fail migration"
        );
        assert!(
            snapshot_table_schema(&db, "github_sync_outbox")
                .await
                .is_empty(),
            "failed migration must not leave partial github_sync_outbox table"
        );
        assert_eq!(
            snapshot_push_queue_rows(&db).await,
            pre_rows,
            "failed migration must preserve existing push_queue rows"
        );

        // Repair collision and forward-only retry via apply_migrations(&db, false).
        db.execute_unprepared("DROP DOMAIN github_sync_outbox")
            .await
            .expect("drop conflicting domain");
        apply_migrations(&db, false)
            .await
            .expect("forward-only retry must succeed");
        assert!(
            !snapshot_table_schema(&db, "github_sync_outbox")
                .await
                .is_empty(),
            "repaired retry must create github_sync_outbox"
        );
        assert_eq!(
            snapshot_push_queue_rows(&db).await,
            pre_rows,
            "repaired retry must preserve existing push_queue rows"
        );
    }

    #[tokio::test]
    async fn github_sync_outbox_up_replay_preserves_rows() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000200_github_sync_outbox")
            .expect("github_sync_outbox registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");

        let _ =
            seed_push_queue_row_for_outbox_migration_test(&db, "op-ox67-replay", "/projects/gamma")
                .await;
        let pre_rows = snapshot_push_queue_rows(&db).await;

        apply_migrations(&db, false)
            .await
            .expect("first apply_migrations");
        let schema_first = snapshot_table_schema(&db, "github_sync_outbox").await;
        assert_eq!(snapshot_push_queue_rows(&db).await, pre_rows);

        // Repeated runner apply_migrations(&db, false).
        apply_migrations(&db, false)
            .await
            .expect("second apply_migrations");
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_outbox").await,
            schema_first
        );
        assert_eq!(snapshot_push_queue_rows(&db).await, pre_rows);

        // Direct migration up() replay.
        super::m20261129_000200_github_sync_outbox::Migration
            .up(&SchemaManager::new(&db))
            .await
            .expect("direct up replay");
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_outbox").await,
            schema_first
        );
        assert_eq!(snapshot_push_queue_rows(&db).await, pre_rows);
    }

    async fn seed_base_outbox_row(
        db: &sea_orm::DatabaseConnection,
        queue_id: i64,
        binding_id: &str,
        payload: &[u8],
    ) -> i64 {
        let row = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_outbox (queue_id, binding_id, payload)
                 VALUES ($1, $2, $3) RETURNING row_id",
                [queue_id.into(), binding_id.into(), payload.to_vec().into()],
            ))
            .await
            .expect("seed base outbox row")
            .expect("returning row_id");
        row.try_get::<i64>("", "row_id").expect("row_id")
    }

    async fn snapshot_outbox_base_rows(
        db: &sea_orm::DatabaseConnection,
    ) -> Vec<(i64, i64, String, Vec<u8>)> {
        let rows = db
            .query_all_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT row_id, queue_id, binding_id, payload
                 FROM github_sync_outbox
                 ORDER BY row_id",
            ))
            .await
            .expect("query outbox snapshot");
        rows.into_iter()
            .map(|r| {
                (
                    r.try_get::<i64>("", "row_id").unwrap(),
                    r.try_get::<i64>("", "queue_id").unwrap(),
                    r.try_get::<String>("", "binding_id").unwrap(),
                    r.try_get::<Vec<u8>>("", "payload").unwrap(),
                )
            })
            .collect()
    }

    #[tokio::test]
    async fn github_sync_outbox_fifo_lease_upgrades() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_name = "m20261129_000300_github_sync_outbox_fifo_lease";
        let target_idx = all
            .iter()
            .position(|m| m.name() == target_name)
            .expect("fifo_lease migration registered");
        let base_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000200_github_sync_outbox")
            .expect("base outbox migration registered");
        assert!(
            target_idx > base_idx,
            "fifo_lease migration must follow base outbox migration"
        );
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply migrations prior to fifo_lease");

        // Seed two bindings' outbox rows before upgrading.
        let r1 = seed_base_outbox_row(&db, 10, "bind-a", b"payload-a-1").await;
        let r2 = seed_base_outbox_row(&db, 11, "bind-b", b"payload-b-1").await;
        assert!(r2 > r1);
        let pre_rows = snapshot_outbox_base_rows(&db).await;

        apply_migrations(&db, false)
            .await
            .expect("apply fifo_lease migration");

        // Existing rows preserved verbatim with NULL lease_owner / lease_expires_at.
        assert_eq!(snapshot_outbox_base_rows(&db).await, pre_rows);
        let non_null_leases = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT count(*) AS cnt
                 FROM github_sync_outbox
                 WHERE lease_owner IS NOT NULL OR lease_expires_at IS NOT NULL",
            ))
            .await
            .expect("query lease defaults")
            .expect("cnt row")
            .try_get::<i64>("", "cnt")
            .unwrap();
        assert_eq!(non_null_leases, 0);

        // Verify FIFO index on (binding_id, row_id) and nullable columns exist.
        let schema = snapshot_table_schema(&db, "github_sync_outbox").await;
        assert!(
            schema
                .iter()
                .any(|(c, _, n)| c == "lease_owner" && n == "YES")
        );
        assert!(
            schema
                .iter()
                .any(|(c, _, n)| c == "lease_expires_at" && n == "YES")
        );
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (
                    SELECT 1
                    FROM pg_indexes
                    WHERE schemaname = current_schema()
                      AND tablename = 'github_sync_outbox'
                      AND indexname = 'idx_github_sync_outbox_binding_fifo'
                      AND indexdef LIKE '%(binding_id, row_id)%'
                ) AS v"
            )
            .await,
            "FIFO index on (binding_id, row_id) must exist"
        );
    }

    #[tokio::test]
    async fn github_sync_outbox_fifo_lease_failure_retry() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000300_github_sync_outbox_fifo_lease")
            .expect("fifo_lease registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");

        let _ = seed_base_outbox_row(&db, 20, "bind-retry", b"payload-retry").await;
        let pre_rows = snapshot_outbox_base_rows(&db).await;
        let pre_schema = snapshot_table_schema(&db, "github_sync_outbox").await;

        // Inject same-name catalog collision occupying the FIFO index name.
        db.execute_unprepared("CREATE TABLE idx_github_sync_outbox_binding_fifo (id INT)")
            .await
            .expect("inject colliding table");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding catalog object must fail fifo_lease migration"
        );
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_outbox").await,
            pre_schema,
            "failed migration must not leave partial lease columns"
        );
        assert_eq!(
            snapshot_outbox_base_rows(&db).await,
            pre_rows,
            "failed migration must preserve existing outbox rows"
        );

        // Remove collision and retry forward-only upgrade.
        db.execute_unprepared("DROP TABLE idx_github_sync_outbox_binding_fifo")
            .await
            .expect("drop colliding table");
        apply_migrations(&db, false)
            .await
            .expect("retry after clearing collision succeeds");
        assert_eq!(snapshot_outbox_base_rows(&db).await, pre_rows);
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (
                    SELECT 1
                    FROM pg_indexes
                    WHERE schemaname = current_schema()
                      AND tablename = 'github_sync_outbox'
                      AND indexname = 'idx_github_sync_outbox_binding_fifo'
                ) AS v"
            )
            .await
        );
    }

    #[tokio::test]
    async fn github_sync_outbox_fifo_lease_replays() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000300_github_sync_outbox_fifo_lease")
            .expect("fifo_lease registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");

        let _ = seed_base_outbox_row(&db, 30, "bind-replay", b"payload-replay").await;
        let pre_rows = snapshot_outbox_base_rows(&db).await;

        apply_migrations(&db, false)
            .await
            .expect("first apply_migrations");
        let schema_first = snapshot_table_schema(&db, "github_sync_outbox").await;
        assert_eq!(snapshot_outbox_base_rows(&db).await, pre_rows);

        apply_migrations(&db, false)
            .await
            .expect("second apply_migrations");
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_outbox").await,
            schema_first
        );
        assert_eq!(snapshot_outbox_base_rows(&db).await, pre_rows);

        super::m20261129_000300_github_sync_outbox_fifo_lease::Migration
            .up(&SchemaManager::new(&db))
            .await
            .expect("direct up replay");
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_outbox").await,
            schema_first
        );
        assert_eq!(snapshot_outbox_base_rows(&db).await, pre_rows);
    }

    #[tokio::test]
    async fn github_sync_cursor_registered_and_replayable() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_name = "m20261129_000400_github_sync_cursor";
        let target_idx = all
            .iter()
            .position(|m| m.name() == target_name)
            .expect("github_sync_cursor registered");
        let prev_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000300_github_sync_outbox_fifo_lease")
            .expect("fifo_lease registered");
        assert!(
            target_idx > prev_idx,
            "cursor migration must be registered after outbox fifo_lease"
        );

        // Fresh Postgres up succeeds.
        apply_migrations(&db, false)
            .await
            .expect("first apply_migrations");

        // Verify expected columns and primary key on `github_sync_cursor`.
        let schema_first = snapshot_table_schema(&db, "github_sync_cursor").await;
        for (col, nullable) in [
            ("binding_id", "NO"),
            ("path", "NO"),
            ("remote", "NO"),
            ("last_pushed", "YES"),
            ("generation", "NO"),
            ("state", "NO"),
            ("park_reason", "YES"),
        ] {
            assert!(
                schema_first
                    .iter()
                    .any(|(c, _, n)| c == col && n == nullable),
                "missing or mismatched column ({col}, nullable={nullable}) in {schema_first:?}"
            );
        }

        // Insert a row and verify PK uniqueness on `binding_id` and nullable `last_pushed`.
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_cursor (binding_id, path, remote, last_pushed, generation) \
             VALUES ($1, $2, $3, NULL, 7)",
            [
                "bind-cursor-1".into(),
                "/org/app".into(),
                "git@github.com:org/app.git".into(),
            ],
        ))
        .await
        .expect("insert base cursor row");

        // Duplicate binding_id violates primary key.
        assert!(
            db.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "INSERT INTO github_sync_cursor (binding_id, path, remote) VALUES ($1, $2, $3)",
                [
                    "bind-cursor-1".into(),
                    "/org/other".into(),
                    "git@github.com:org/other.git".into(),
                ],
            ))
            .await
            .is_err(),
            "binding_id must be unique primary key"
        );

        // Replay is idempotent and preserves existing cursor row.
        apply_migrations(&db, false)
            .await
            .expect("second apply_migrations");
        super::m20261129_000400_github_sync_cursor::Migration
            .up(&SchemaManager::new(&db))
            .await
            .expect("direct up replay");
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_cursor").await,
            schema_first
        );
        let row = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT binding_id, path, remote, last_pushed, generation \
                 FROM github_sync_cursor WHERE binding_id = 'bind-cursor-1'"
                    .to_owned(),
            ))
            .await
            .unwrap()
            .expect("cursor row preserved");
        assert_eq!(row.try_get::<String>("", "path").unwrap(), "/org/app");
        assert_eq!(
            row.try_get::<String>("", "remote").unwrap(),
            "git@github.com:org/app.git"
        );
        assert_eq!(
            row.try_get::<Option<String>>("", "last_pushed").unwrap(),
            None
        );
        assert_eq!(row.try_get::<i64>("", "generation").unwrap(), 7);
    }

    #[tokio::test]
    async fn github_sync_cursor_failed_up_retry() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000400_github_sync_cursor")
            .expect("github_sync_cursor registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");

        // Inject a colliding view occupying the name `github_sync_cursor` so `up` fails.
        db.execute_unprepared("CREATE VIEW github_sync_cursor AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail cursor migration"
        );

        // Clear collision and retry forward-only upgrade without running down.
        db.execute_unprepared("DROP VIEW github_sync_cursor")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false)
            .await
            .expect("retry apply_migrations succeeds");
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = current_schema()
                      AND table_name = 'github_sync_cursor'
                      AND table_type = 'BASE TABLE'
                ) AS v"
            )
            .await,
            "github_sync_cursor base table must exist after forward-only retry"
        );
    }

    #[tokio::test]
    async fn github_sync_intent_extension_replay_preserves_cursor() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_name = "m20261129_000500_github_sync_intent";
        let target_idx = all
            .iter()
            .position(|m| m.name() == target_name)
            .expect("github_sync_intent registered");
        let prev_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000400_github_sync_cursor")
            .expect("github_sync_cursor registered");
        assert!(
            target_idx > prev_idx,
            "intent migration must follow base cursor migration"
        );

        // Apply migrations up to OX-70 (base cursor table), seed existing cursor row.
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply migrations prior to intent extension");
        let existing_oid = "a".repeat(40);
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_cursor (binding_id, path, remote, last_pushed, generation) \
             VALUES ($1, $2, $3, $4, 42)",
            [
                "bind-preserve".into(),
                "/org/app".into(),
                "git@github.com:org/app.git".into(),
                existing_oid.clone().into(),
            ],
        ))
        .await
        .expect("seed base cursor row");

        // First up adds nullable intent/config_identity columns and `github_sync_intent`.
        apply_migrations(&db, false)
            .await
            .expect("first apply_migrations with intent extension");
        let schema_first = snapshot_table_schema(&db, "github_sync_cursor").await;
        for col in [
            "config_identity",
            "in_flight_new_oid",
            "in_flight_remote_old",
            "in_flight_outbox_row_id",
        ] {
            assert!(
                schema_first
                    .iter()
                    .any(|(c, _, nullable)| c == col && nullable == "YES"),
                "expected nullable column `{col}` in {schema_first:?}"
            );
        }

        // Verify existing last_pushed and generation are untouched and new columns are NULL.
        let check_row = |row: sea_orm::QueryResult| {
            assert_eq!(
                row.try_get::<Option<String>>("", "last_pushed").unwrap(),
                Some(existing_oid.clone())
            );
            assert_eq!(row.try_get::<i64>("", "generation").unwrap(), 42);
            assert_eq!(
                row.try_get::<Option<String>>("", "config_identity")
                    .unwrap(),
                None
            );
            assert_eq!(
                row.try_get::<Option<String>>("", "in_flight_new_oid")
                    .unwrap(),
                None
            );
            assert_eq!(
                row.try_get::<Option<String>>("", "in_flight_remote_old")
                    .unwrap(),
                None
            );
        };

        let row1 = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT last_pushed, generation, config_identity, in_flight_new_oid, in_flight_remote_old \
                 FROM github_sync_cursor WHERE binding_id = 'bind-preserve'"
                    .to_owned(),
            ))
            .await
            .unwrap()
            .expect("preserved cursor row");
        check_row(row1);

        // Replay is idempotent and preserves cursor state.
        apply_migrations(&db, false)
            .await
            .expect("second apply_migrations");
        super::m20261129_000500_github_sync_intent::Migration
            .up(&SchemaManager::new(&db))
            .await
            .expect("direct up replay");
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_cursor").await,
            schema_first
        );
        let row2 = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT last_pushed, generation, config_identity, in_flight_new_oid, in_flight_remote_old \
                 FROM github_sync_cursor WHERE binding_id = 'bind-preserve'"
                    .to_owned(),
            ))
            .await
            .unwrap()
            .expect("preserved cursor row after replay");
        check_row(row2);
    }

    #[tokio::test]
    async fn github_sync_intent_extension_failed_up_retry() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;

        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|m| m.name() == "m20261129_000500_github_sync_intent")
            .expect("github_sync_intent registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply migrations prior to intent extension");

        let existing_oid = "b".repeat(40);
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO github_sync_cursor (binding_id, path, remote, last_pushed, generation) \
             VALUES ($1, $2, $3, $4, 9)",
            [
                "bind-retry-intent".into(),
                "/org/retry".into(),
                "git@github.com:org/retry.git".into(),
                existing_oid.clone().into(),
            ],
        ))
        .await
        .expect("seed cursor row before injected failure");
        let pre_schema = snapshot_table_schema(&db, "github_sync_cursor").await;

        // Inject colliding view occupying `github_sync_intent` so `up` fails cleanly.
        db.execute_unprepared("CREATE VIEW github_sync_intent AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail intent migration"
        );
        assert_eq!(
            snapshot_table_schema(&db, "github_sync_cursor").await,
            pre_schema,
            "failed intent migration must not leave partial columns on cursor table"
        );

        // Existing cursor row preserved after failed up.
        let preserved = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT last_pushed, generation FROM github_sync_cursor \
                 WHERE binding_id = 'bind-retry-intent'"
                    .to_owned(),
            ))
            .await
            .unwrap()
            .expect("cursor row preserved across failed up");
        assert_eq!(
            preserved
                .try_get::<Option<String>>("", "last_pushed")
                .unwrap(),
            Some(existing_oid.clone())
        );
        assert_eq!(preserved.try_get::<i64>("", "generation").unwrap(), 9);

        // Clear collision and retry forward-only upgrade.
        db.execute_unprepared("DROP VIEW github_sync_intent")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false)
            .await
            .expect("forward-only retry succeeds");

        let after = db
            .query_one_raw(Statement::from_string(
                DbBackend::Postgres,
                "SELECT last_pushed, generation, config_identity, in_flight_new_oid, in_flight_remote_old \
                 FROM github_sync_cursor WHERE binding_id = 'bind-retry-intent'"
                    .to_owned(),
            ))
            .await
            .unwrap()
            .expect("cursor row preserved after retry");
        assert_eq!(
            after.try_get::<Option<String>>("", "last_pushed").unwrap(),
            Some(existing_oid)
        );
        assert_eq!(after.try_get::<i64>("", "generation").unwrap(), 9);
        assert_eq!(
            after
                .try_get::<Option<String>>("", "config_identity")
                .unwrap(),
            None
        );
        assert_eq!(
            after
                .try_get::<Option<String>>("", "in_flight_new_oid")
                .unwrap(),
            None
        );
        assert_eq!(
            after
                .try_get::<Option<String>>("", "in_flight_remote_old")
                .unwrap(),
            None
        );
    }

    const TRACE_TYPED_OBJECTS_MIGRATION: &str = "m20261202_000100_trace_typed_objects";

    async fn trace_git_object_is_base_table(db: &sea_orm::DatabaseConnection) -> bool {
        scalar_bool(
            db,
            "SELECT EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_name = 'trace_git_object'
                  AND table_type = 'BASE TABLE'
            ) AS v",
        )
        .await
    }

    #[tokio::test]
    async fn trace_typed_object_schema() {
        use crate::jupiter::storage::trace_typed_storage::{insert_git_object, read_git_object};

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false)
            .await
            .expect("migrations apply");
        assert!(
            trace_git_object_is_base_table(&db).await,
            "trace_git_object must exist"
        );
        assert!(
            scalar_bool(
                &db,
                "SELECT EXISTS (
                    SELECT 1
                    FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    JOIN pg_constraint k ON k.conindid = i.indexrelid
                    WHERE n.nspname = current_schema()
                      AND c.relname = 'trace_git_object'
                      AND i.indisprimary
                      AND k.conname = 'trace_git_object_identity'
                      AND k.contype = 'p'
                ) AS v"
            )
            .await,
            "identity primary key must be (stream_id, hash_kind, oid)"
        );

        let commit_payload = b"tree-body\0tail".to_vec();
        let commit_oid = "a".repeat(64);
        let stored = insert_git_object(
            &db,
            "stream-a",
            "sha256",
            &commit_oid,
            "commit",
            commit_payload.len() as i64,
            Some(commit_payload.clone()),
        )
        .await
        .expect("commit insert");
        assert_eq!(stored.raw_bytes.as_deref(), Some(commit_payload.as_slice()));
        let read = read_git_object(&db, "stream-a", "sha256", &commit_oid)
            .await
            .expect("commit read")
            .expect("commit row");
        assert_eq!(read.raw_bytes.as_deref(), Some(commit_payload.as_slice()));
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT octet_length(raw_bytes)::bigint AS v FROM trace_git_object
                 WHERE stream_id = 'stream-a' AND hash_kind = 'sha256'
                   AND object_type = 'commit'"
            )
            .await,
            commit_payload.len() as i64
        );

        let empty = insert_git_object(
            &db,
            "stream-a",
            "sha1",
            &"b".repeat(40),
            "tree",
            0,
            Some(vec![]),
        )
        .await
        .expect("empty tree");
        assert_eq!(empty.raw_bytes.as_deref(), Some(&[][..]));
        assert_eq!(empty.size_bytes, 0);
        assert_eq!(
            scalar_i64(
                &db,
                "SELECT octet_length(raw_bytes)::bigint AS v FROM trace_git_object
                 WHERE object_type = 'tree'"
            )
            .await,
            0
        );

        let blob = insert_git_object(&db, "stream-a", "blake3", &"c".repeat(64), "blob", 12, None)
            .await
            .expect("blob insert");
        assert!(blob.raw_bytes.is_none());
        assert!(
            scalar_bool(
                &db,
                "SELECT (raw_bytes IS NULL) AS v FROM trace_git_object
                 WHERE object_type = 'blob'"
            )
            .await
        );

        insert_git_object(
            &db,
            "stream-b",
            "sha256",
            &commit_oid,
            "commit",
            commit_payload.len() as i64,
            Some(commit_payload.clone()),
        )
        .await
        .expect("same oid in another stream");
        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "sha256",
                &commit_oid,
                "commit",
                commit_payload.len() as i64,
                Some(commit_payload),
            )
            .await
            .is_err(),
            "primary key (stream_id, hash_kind, oid) must be unique"
        );

        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "sha256",
                &"d".repeat(64),
                "tag",
                1,
                Some(vec![1])
            )
            .await
            .is_err(),
            "object_type tag must be rejected"
        );
        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "sha256",
                &"D".repeat(64),
                "commit",
                1,
                Some(vec![1]),
            )
            .await
            .is_err(),
            "uppercase oid must be rejected"
        );
        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "sha1",
                &"e".repeat(64),
                "commit",
                1,
                Some(vec![1]),
            )
            .await
            .is_err(),
            "sha1 oid length must be 40"
        );
        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "sha256",
                &"e".repeat(40),
                "commit",
                1,
                Some(vec![1]),
            )
            .await
            .is_err(),
            "sha256 oid length must be 64"
        );
        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "md5",
                &"e".repeat(32),
                "commit",
                1,
                Some(vec![1]),
            )
            .await
            .is_err(),
            "hash_kind outside HashKind must be rejected"
        );
        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "sha256",
                &"f".repeat(64),
                "blob",
                4,
                Some(vec![1, 2, 3, 4])
            )
            .await
            .is_err(),
            "blob raw must stay null"
        );
        assert!(
            insert_git_object(
                &db,
                "stream-a",
                "sha256",
                &"1".repeat(64),
                "commit",
                2,
                Some(vec![1])
            )
            .await
            .is_err(),
            "commit octet_length must equal size_bytes"
        );
    }

    #[tokio::test]
    async fn trace_typed_object_schema_failed_up_retry() {
        use crate::jupiter::tests::test_blank_db_connection;

        {
            let temp = tempfile::TempDir::new().expect("temp dir");
            let db = test_blank_db_connection(temp.path()).await;
            apply_migrations(&db, false)
                .await
                .expect("empty database up");
            assert!(
                trace_git_object_is_base_table(&db).await,
                "empty database up must create trace_git_object"
            );
        }

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == TRACE_TYPED_OBJECTS_MIGRATION)
            .expect("typed object migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply migrations that already exist");

        let principal_id = "11111111-1111-4111-8111-111111111111";
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO trace_principal (id) VALUES ($1)",
            [principal_id.into()],
        ))
        .await
        .expect("seed existing principal");
        let before = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT id, created_at::text AS created_at
                 FROM trace_principal WHERE id = $1",
                [principal_id.into()],
            ))
            .await
            .unwrap()
            .expect("seeded principal");
        let before_id: String = before.try_get("", "id").unwrap();
        let before_created: String = before.try_get("", "created_at").unwrap();

        db.execute_unprepared("CREATE VIEW trace_git_object AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail typed object migration"
        );
        let during = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT id, created_at::text AS created_at
                 FROM trace_principal WHERE id = $1",
                [principal_id.into()],
            ))
            .await
            .unwrap()
            .expect("principal after failed up");
        assert_eq!(during.try_get::<String>("", "id").unwrap(), before_id);
        assert_eq!(
            during.try_get::<String>("", "created_at").unwrap(),
            before_created
        );

        db.execute_unprepared("DROP VIEW trace_git_object")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false)
            .await
            .expect("existing database up");
        assert!(
            trace_git_object_is_base_table(&db).await,
            "retry must create the typed object table"
        );
        let after = db
            .query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT id, created_at::text AS created_at
                 FROM trace_principal WHERE id = $1",
                [principal_id.into()],
            ))
            .await
            .unwrap()
            .expect("principal after existing up");
        assert_eq!(after.try_get::<String>("", "id").unwrap(), before_id);
        assert_eq!(
            after.try_get::<String>("", "created_at").unwrap(),
            before_created,
            "existing rows must be unchanged"
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*) AS v FROM trace_principal").await,
            1
        );
    }

    const TRACE_TYPED_IMMUTABLE_MIGRATION: &str = "m20261202_000200_trace_typed_object_immutable";

    async fn assert_typed_object_immutable(db: &sea_orm::DatabaseConnection) {
        use chrono::Utc;
        use sea_orm::{ActiveModelTrait, Set};
        use uuid::Uuid;

        use crate::{
            callisto::{trace_object, trace_principal, trace_stream, trace_target},
            jupiter::storage::trace_typed_storage::{insert_git_object, is_immutable_rejection},
        };

        let defs = catalog_strings(
            db,
            "SELECT pg_get_triggerdef(t.oid) AS v
             FROM pg_trigger t
             JOIN pg_class c ON c.oid = t.tgrelid
             JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = current_schema()
               AND c.relname = 'trace_git_object'
               AND NOT t.tgisinternal
             ORDER BY t.tgname"
                .to_owned(),
        )
        .await;
        assert!(
            defs.iter().any(|def| {
                (def.contains("BEFORE UPDATE OR DELETE") || def.contains("BEFORE DELETE OR UPDATE"))
                    && def.contains("trace_git_object_immutable")
                    && !def.contains(" OF ")
            }),
            "update trigger must cover every column: {defs:?}"
        );
        assert!(
            defs.iter()
                .any(|def| def.contains("BEFORE TRUNCATE") && def.contains("FOR EACH STATEMENT")),
            "truncate trigger missing: {defs:?}"
        );

        let oid = "a".repeat(64);
        let payload = b"commit-bytes".to_vec();
        insert_git_object(
            db,
            "stream-imm",
            "sha256",
            &oid,
            "commit",
            payload.len() as i64,
            Some(payload.clone()),
        )
        .await
        .expect("typed insert");
        let again = insert_git_object(
            db,
            "stream-imm",
            "sha256",
            &oid,
            "commit",
            payload.len() as i64,
            Some(payload),
        )
        .await
        .expect_err("identical insert stays a key conflict");
        assert!(
            !is_immutable_rejection(&again),
            "identical insert must not raise the immutable trigger: {again}"
        );

        for sql in [
            "UPDATE trace_git_object SET size_bytes = 0 WHERE stream_id = 'stream-imm'",
            "UPDATE trace_git_object SET oid = 'b' WHERE stream_id = 'stream-imm'",
            "UPDATE trace_git_object SET object_type = 'tree' WHERE stream_id = 'stream-imm'",
            "DELETE FROM trace_git_object WHERE stream_id = 'stream-imm'",
            "TRUNCATE trace_git_object",
        ] {
            let err = db.execute_unprepared(sql).await.expect_err(sql);
            assert!(is_immutable_rejection(&err), "{sql} -> {err}");
        }

        let principal_id = Uuid::new_v4().to_string();
        let target_id = Uuid::new_v4().to_string();
        let now = Utc::now().fixed_offset();
        trace_principal::ActiveModel {
            id: Set(principal_id.clone()),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("legacy principal");
        trace_target::ActiveModel {
            id: Set(target_id.clone()),
            target_kind: Set("native".to_owned()),
            project_path: Set(format!("/team/{target_id}")),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("legacy target");
        let stream_id = trace_stream::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal_id),
            target_id: Set(target_id),
            source_repo_id: Set("source-opaque".to_owned()),
            epoch_id: Set(Uuid::new_v4().to_string()),
            hash_kind: Set("sha256".to_owned()),
            tip_oid: Set(None),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("legacy stream")
        .id;
        let legacy_oid = "0123456789abcdef0123456789abcdef01234567";
        let legacy = trace_object::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            stream_id: Set(stream_id.clone()),
            hash_kind: Set("sha1".to_owned()),
            oid: Set(legacy_oid.to_owned()),
            visible: Set(false),
            created_at: Set(now),
        }
        .insert(db)
        .await
        .expect("legacy object")
        .id;
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE trace_object SET visible = true WHERE id = $1",
            [legacy.clone().into()],
        ))
        .await
        .expect("legacy update");
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "DELETE FROM trace_object WHERE id = $1",
            [legacy.into()],
        ))
        .await
        .expect("legacy delete");
    }

    #[tokio::test]
    async fn trace_typed_object_immutable_ddl() {
        use crate::jupiter::tests::test_blank_db_connection;

        {
            let temp = tempfile::TempDir::new().expect("temp dir");
            let db = test_blank_db_connection(temp.path()).await;
            apply_migrations(&db, false)
                .await
                .expect("empty database up");
            assert_typed_object_immutable(&db).await;
        }

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == TRACE_TYPED_IMMUTABLE_MIGRATION)
            .expect("immutable migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        db.execute_unprepared("CREATE VIEW trace_git_object_immutable AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail the immutable migration"
        );
        db.execute_unprepared("DROP VIEW trace_git_object_immutable")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false).await.expect("failed-up retry");
        let err = db
            .execute_unprepared(
                "INSERT INTO trace_git_object (stream_id, hash_kind, oid, object_type, size_bytes, raw_bytes)
                 VALUES ('stream-retry', 'sha1', '0123456789abcdef0123456789abcdef01234567', 'tree', 0, '')",
            )
            .await
            .expect("insert after retry");
        let _ = err;
        let deleted = db
            .execute_unprepared("DELETE FROM trace_git_object WHERE stream_id = 'stream-retry'")
            .await
            .expect_err("delete after retry");
        assert!(
            crate::jupiter::storage::trace_typed_storage::is_immutable_rejection(&deleted),
            "{deleted}"
        );
    }

    const TRACE_STORAGE_STATE_MIGRATION: &str = "m20261202_000300_trace_typed_storage_state";

    async fn migrated_db() -> sea_orm::DatabaseConnection {
        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_db_connection(temp.path()).await;
        apply_migrations(&db, false)
            .await
            .expect("migrations apply");
        db
    }

    #[tokio::test]
    async fn trace_typed_storage_state_schema() {
        let db = migrated_db().await;
        assert_eq!(
            scalar_i64(&db, "SELECT count(*) AS v FROM trace_storage_state").await,
            1,
            "storage state is a singleton"
        );
        assert!(
            scalar_bool(
                &db,
                "SELECT (state = 'legacy') AS v FROM trace_storage_state"
            )
            .await,
            "initial state is legacy"
        );
        assert!(
            db.execute_unprepared(
                "INSERT INTO trace_storage_state (singleton, state) VALUES (true, 'legacy')",
            )
            .await
            .is_err(),
            "a second singleton row is rejected"
        );
        assert!(
            db.execute_unprepared("UPDATE trace_storage_state SET state = 'paused'")
                .await
                .is_err(),
            "state outside the four values is rejected"
        );
        for state in ["importing", "ready", "active", "legacy"] {
            db.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "UPDATE trace_storage_state SET state = $1",
                [state.into()],
            ))
            .await
            .unwrap_or_else(|_| panic!("state {state} is one of the four"));
        }
        let digest = "ab".repeat(32);
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "UPDATE trace_storage_state
             SET journal_watermark = decode($1, 'hex'),
                 journal_count = 3,
                 visible_watermark = decode($1, 'hex'),
                 visible_count = 4",
            [digest.clone().into()],
        ))
        .await
        .expect("watermark columns accept ADR-TRB-03 digests and counts");
        assert_eq!(
            scalar_i64(&db, "SELECT journal_count AS v FROM trace_storage_state").await,
            3
        );
        assert_eq!(
            scalar_i64(&db, "SELECT visible_count AS v FROM trace_storage_state").await,
            4
        );
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO trace_typed_recovery (
                maintenance_id, db_backup_digest, object_backup_digest, recovery_result,
                journal_watermark, journal_count, visible_watermark, visible_count
             ) VALUES ($1, decode($2, 'hex'), decode($2, 'hex'), 'success',
                       decode($2, 'hex'), 3, decode($2, 'hex'), 4)",
            ["maint-1".into(), digest.into()],
        ))
        .await
        .expect("recovery record stores maintenance id, backup digests, result, watermark");
        assert!(
            scalar_bool(
                &db,
                "SELECT (recovery_result = 'success' AND journal_count = 3 AND visible_count = 4) AS v
                 FROM trace_typed_recovery WHERE maintenance_id = 'maint-1'"
            )
            .await
        );
    }

    #[tokio::test]
    async fn trace_typed_storage_cursor_schema() {
        let db = migrated_db().await;
        let columns = catalog_strings(
            &db,
            "SELECT a.attname AS v
             FROM pg_index i
             JOIN pg_class c ON c.oid = i.indrelid
             JOIN pg_namespace n ON n.oid = c.relnamespace
             JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true
             JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
             WHERE n.nspname = current_schema()
               AND c.relname = 'trace_typed_import_cursor'
               AND i.indisprimary
             ORDER BY k.ord"
                .to_owned(),
        )
        .await;
        assert_eq!(
            columns,
            vec![
                "stream_id".to_owned(),
                "hash_kind".to_owned(),
                "oid".to_owned()
            ]
        );
        let collations = catalog_strings(
            &db,
            "SELECT col.collname AS v
             FROM pg_attribute a
             JOIN pg_class c ON c.oid = a.attrelid
             JOIN pg_namespace n ON n.oid = c.relnamespace
             JOIN pg_collation col ON col.oid = a.attcollation
             WHERE n.nspname = current_schema()
               AND c.relname = 'trace_typed_import_cursor'
               AND a.attname IN ('stream_id', 'hash_kind', 'oid')
             ORDER BY a.attnum"
                .to_owned(),
        )
        .await;
        assert_eq!(
            collations,
            vec!["C".to_owned(), "C".to_owned(), "C".to_owned()]
        );
    }

    #[tokio::test]
    async fn trace_typed_storage_state_failed_up_retry() {
        use crate::jupiter::tests::test_blank_db_connection;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == TRACE_STORAGE_STATE_MIGRATION)
            .expect("storage state migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        db.execute_unprepared("CREATE VIEW trace_storage_state AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail storage-state migration"
        );
        db.execute_unprepared("DROP VIEW trace_storage_state")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false).await.expect("failed-up retry");
        assert_eq!(
            scalar_i64(&db, "SELECT count(*) AS v FROM trace_storage_state").await,
            1
        );
        assert!(
            scalar_bool(
                &db,
                "SELECT (state = 'legacy') AS v FROM trace_storage_state"
            )
            .await,
            "failed-up retry leaves storage state at legacy"
        );
    }

    const TRACE_ACTIVATION_MIGRATION: &str = "m20261202_000400_trace_typed_activation";

    async fn activation_fence_schema(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let mut schema = catalog_strings(
            db,
            "SELECT pg_get_functiondef(p.oid) AS v
             FROM pg_proc p
             JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = current_schema()
               AND p.proname = 'trace_typed_activation_fence'"
                .to_owned(),
        )
        .await;
        schema.extend(
            catalog_strings(
                db,
                "SELECT c.relname || ' ' || pg_get_triggerdef(t.oid) AS v
                 FROM pg_trigger t
                 JOIN pg_class c ON c.oid = t.tgrelid
                 JOIN pg_namespace n ON n.oid = c.relnamespace
                 JOIN pg_proc p ON p.oid = t.tgfoid
                 WHERE n.nspname = current_schema()
                   AND p.proname = 'trace_typed_activation_fence'
                   AND NOT t.tgisinternal
                 ORDER BY c.relname, t.tgname"
                    .to_owned(),
            )
            .await,
        );
        schema
    }

    #[tokio::test]
    async fn trace_typed_activation_ddl() {
        use crate::jupiter::tests::test_blank_db_connection;

        let clean = tempfile::TempDir::new().expect("temp dir");
        let clean_db = test_blank_db_connection(clean.path()).await;
        apply_migrations(&clean_db, false)
            .await
            .expect("empty database up");
        let clean_schema = normalize_activation_schema(&clean_db).await;
        assert_eq!(
            clean_schema.len(),
            14,
            "function, nine existing statement triggers and four snapshot triggers"
        );
        for table in [
            "trace_snapshot_head",
            "trace_snapshot_session",
            "trace_snapshot",
            "trace_snapshot_part",
        ] {
            let prefix = format!("{table} CREATE TRIGGER trace_typed_activation_fence_{table} ");
            assert!(
                clean_schema.iter().any(|row| row.starts_with(&prefix)),
                "missing activation fence for {table}"
            );
        }

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == TRACE_ACTIVATION_MIGRATION)
            .expect("activation migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        db.execute_unprepared("CREATE VIEW trace_typed_activation_fence AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail activation migration"
        );
        db.execute_unprepared("DROP VIEW trace_typed_activation_fence")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false).await.expect("failed-up retry");
        assert_eq!(
            normalize_activation_schema(&db).await,
            clean_schema,
            "failed-up retry schema equals the first successful up"
        );
    }

    async fn normalize_activation_schema(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let schema_name = scalar_string(db, "SELECT current_schema() AS v").await;
        activation_fence_schema(db)
            .await
            .into_iter()
            .map(|item| item.replace(&schema_name, "schema"))
            .collect()
    }

    async fn scalar_string(db: &sea_orm::DatabaseConnection, sql: &str) -> String {
        db.query_one_raw(Statement::from_string(DbBackend::Postgres, sql))
            .await
            .unwrap()
            .unwrap()
            .try_get("", "v")
            .unwrap()
    }

    const TRACE_FENCE_HARDENING_MIGRATION: &str = "m20261202_000500_trace_typed_fence_hardening";

    async fn hardened_fence_schema(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let mut schema = catalog_strings(
            db,
            "SELECT pg_get_functiondef(p.oid) AS v
             FROM pg_proc p
             JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname = current_schema()
               AND p.proname = 'trace_typed_activation_fence'"
                .to_owned(),
        )
        .await;
        schema.extend(
            catalog_strings(
                db,
                "SELECT coalesce(p.proconfig::text, '') AS v
                 FROM pg_proc p
                 JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = current_schema()
                   AND p.proname = 'trace_typed_activation_fence'"
                    .to_owned(),
            )
            .await,
        );
        let schema_name = scalar_string(db, "SELECT current_schema() AS v").await;
        schema
            .into_iter()
            .map(|item| item.replace(&schema_name, "schema"))
            .collect()
    }

    #[tokio::test]
    async fn trace_typed_fence_hardening() {
        use crate::jupiter::{
            storage::trace_typed_storage::TYPED_ACTIVATION_FENCE_SQLSTATE,
            tests::test_blank_db_connection,
        };

        let clean = tempfile::TempDir::new().expect("temp dir");
        let clean_db = test_blank_db_connection(clean.path()).await;
        apply_migrations(&clean_db, false)
            .await
            .expect("empty database up");
        let clean_schema = hardened_fence_schema(&clean_db).await;
        let joined = clean_schema.join("\n");
        assert!(
            joined.contains("search_path=pg_catalog")
                || joined.contains("search_path TO pg_catalog"),
            "function fixes search_path=pg_catalog: {joined}"
        );
        assert!(
            joined.contains("TG_TABLE_SCHEMA"),
            "function locates state by TG_TABLE_SCHEMA"
        );
        assert!(
            joined.contains(TYPED_ACTIVATION_FENCE_SQLSTATE),
            "DDL defines SQLSTATE {TYPED_ACTIVATION_FENCE_SQLSTATE}"
        );
        assert!(
            !joined.contains("default_transaction_isolation"),
            "migration up does not read default_transaction_isolation"
        );

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == TRACE_FENCE_HARDENING_MIGRATION)
            .expect("fence hardening migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        db.execute_unprepared("CREATE VIEW trace_typed_fence_hardening AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail fence hardening"
        );
        db.execute_unprepared("DROP VIEW trace_typed_fence_hardening")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false).await.expect("failed-up retry");
        assert_eq!(
            hardened_fence_schema(&db).await,
            clean_schema,
            "failed-up retry function definition equals the first successful up"
        );
    }

    fn admission_column_sql(table: &str) -> String {
        format!(
            "SELECT column_name AS v
             FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = '{table}'
             ORDER BY ordinal_position"
        )
    }

    async fn other_relation_snapshot(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let excluded = "'trace_typed_admission', 'trace_typed_reservation', \
                        'mega2_volume_reading', 'mega2_admission_publish', \
                        'seaql_migrations'";
        let mut rows = catalog_strings(
            db,
            format!(
                "SELECT 'column|' || table_name || '|' || column_name || '|' || ordinal_position \
                 || '|' || data_type || '|' || is_nullable || '|' || coalesce(column_default, '') AS v \
                 FROM information_schema.columns \
                 WHERE table_schema = current_schema() \
                   AND table_name NOT IN ({excluded}) \
                 ORDER BY table_name, ordinal_position"
            ),
        )
        .await;
        rows.extend(
            catalog_strings(
                db,
                format!(
                    "SELECT 'index|' || tablename || '|' || indexname || '|' || indexdef AS v \
                     FROM pg_indexes \
                     WHERE schemaname = current_schema() \
                       AND tablename NOT IN ({excluded}) \
                     ORDER BY tablename, indexname"
                ),
            )
            .await,
        );
        rows.extend(
            catalog_strings(
                db,
                format!(
                    "SELECT 'constraint|' || t.relname || '|' || c.conname || '|' \
                     || pg_get_constraintdef(c.oid) AS v \
                     FROM pg_constraint c \
                     JOIN pg_class t ON t.oid = c.conrelid \
                     JOIN pg_namespace n ON n.oid = t.relnamespace \
                     WHERE n.nspname = current_schema() \
                       AND t.relname NOT IN ({excluded}) \
                     ORDER BY t.relname, c.conname"
                ),
            )
            .await,
        );
        rows
    }

    async fn admission_fingerprint(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let schema = catalog_strings(db, "SELECT current_schema() AS v".to_owned())
            .await
            .pop()
            .expect("current schema");
        let mut rows = Vec::new();
        for table in [
            "trace_typed_admission",
            "mega2_volume_reading",
            "mega2_admission_publish",
        ] {
            rows.extend(catalog_strings(db, admission_column_sql(table)).await);
            rows.extend(
                catalog_strings(
                    db,
                    format!(
                        "SELECT 'constraint|' || c.conname || '|' || pg_get_constraintdef(c.oid) AS v \
                         FROM pg_constraint c \
                         JOIN pg_class t ON t.oid = c.conrelid \
                         JOIN pg_namespace n ON n.oid = t.relnamespace \
                         WHERE n.nspname = current_schema() AND t.relname = '{table}' \
                         ORDER BY c.conname"
                    ),
                )
                .await,
            );
        }
        rows.extend(
            catalog_strings(
                db,
                "SELECT pg_get_functiondef(p.oid) AS v
                 FROM pg_proc p
                 JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = current_schema()
                   AND p.proname = 'mega2_volume_sample'"
                    .to_owned(),
            )
            .await,
        );
        rows.extend(
            catalog_strings(
                db,
                "SELECT s AS v
                 FROM pg_proc p
                 JOIN pg_namespace n ON n.oid = p.pronamespace
                 CROSS JOIN LATERAL unnest(coalesce(p.proconfig, ARRAY[]::text[])) AS s
                 WHERE n.nspname = current_schema()
                   AND p.proname = 'mega2_volume_sample'
                 ORDER BY s"
                    .to_owned(),
            )
            .await,
        );
        rows.extend(
            catalog_strings(
                db,
                "SELECT grantee || '|' || privilege_type AS v
                 FROM information_schema.role_table_grants
                 WHERE table_schema = current_schema()
                   AND table_name = 'mega2_volume_reading'
                 ORDER BY grantee, privilege_type"
                    .to_owned(),
            )
            .await,
        );
        rows.extend(
            catalog_strings(
                db,
                "SELECT grantee || '|' || privilege_type AS v
                 FROM information_schema.routine_privileges
                 WHERE routine_schema = current_schema()
                   AND routine_name = 'mega2_volume_sample'
                 ORDER BY grantee, privilege_type"
                    .to_owned(),
            )
            .await,
        );
        rows.into_iter()
            .map(|row| row.replace(&schema, "current_schema"))
            .collect()
    }

    async fn assert_admission_objects(db: &sea_orm::DatabaseConnection) {
        use crate::jupiter::storage::trace_typed_admission_storage::{
            ADMISSION_COLUMNS, ADMISSION_PUBLISH_COLUMNS, ADMISSION_PUBLISH_TABLE, ADMISSION_TABLE,
            PUBLISHER_ROLE, VOLUME_READING_COLUMNS, VOLUME_READING_TABLE, VOLUME_SAMPLE_FUNCTION,
        };

        assert_eq!(
            scalar_i64(
                db,
                &format!(
                    "SELECT count(*)::bigint AS v
                     FROM pg_class c
                     JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname = current_schema()
                       AND c.relkind = 'r'
                       AND c.relname IN ('{ADMISSION_TABLE}', '{VOLUME_READING_TABLE}', '{ADMISSION_PUBLISH_TABLE}')"
                ),
            )
            .await,
            3,
            "admission tables are ordinary tables in current_schema()"
        );
        let admission = catalog_strings(db, admission_column_sql(ADMISSION_TABLE)).await;
        assert_eq!(admission.first().map(String::as_str), Some("singleton"));
        assert_eq!(
            admission
                .iter()
                .skip(1)
                .map(String::as_str)
                .collect::<Vec<_>>(),
            ADMISSION_COLUMNS.to_vec()
        );
        assert!(
            admission.iter().all(|name| !name.contains("window")),
            "admission columns include a WAL window name: {admission:?}"
        );
        assert_eq!(
            scalar_i64(
                db,
                &format!("SELECT count(*)::bigint AS v FROM {ADMISSION_TABLE}"),
            )
            .await,
            0,
            "up does not insert an armed threshold row"
        );
        assert_eq!(
            catalog_strings(db, admission_column_sql(VOLUME_READING_TABLE)).await,
            VOLUME_READING_COLUMNS.map(str::to_owned).to_vec()
        );
        assert_eq!(
            catalog_strings(db, admission_column_sql(ADMISSION_PUBLISH_TABLE)).await,
            ADMISSION_PUBLISH_COLUMNS.map(str::to_owned).to_vec()
        );
        assert_eq!(
            scalar_i64(
                db,
                &format!("SELECT count(*)::bigint AS v FROM {ADMISSION_PUBLISH_TABLE}"),
            )
            .await,
            0,
            "up does not insert a publish row"
        );

        assert_eq!(
            catalog_strings(
                db,
                format!(
                    "SELECT l.lanname AS v
                     FROM pg_proc p
                     JOIN pg_namespace n ON n.oid = p.pronamespace
                     JOIN pg_language l ON l.oid = p.prolang
                     WHERE n.nspname = current_schema()
                       AND p.proname = '{VOLUME_SAMPLE_FUNCTION}'"
                ),
            )
            .await,
            vec!["sql".to_owned()]
        );
        assert!(
            scalar_bool(
                db,
                &format!(
                    "SELECT (NOT p.prosecdef) AS v
                     FROM pg_proc p
                     JOIN pg_namespace n ON n.oid = p.pronamespace
                     WHERE n.nspname = current_schema()
                       AND p.proname = '{VOLUME_SAMPLE_FUNCTION}'"
                ),
            )
            .await,
            "sample function is SECURITY INVOKER"
        );
        let schema = catalog_strings(db, "SELECT current_schema() AS v".to_owned())
            .await
            .pop()
            .expect("schema");
        let search_path = catalog_strings(
            db,
            format!(
                "SELECT replace(s, '\"', '') AS v
                 FROM pg_proc p
                 JOIN pg_namespace n ON n.oid = p.pronamespace
                 CROSS JOIN LATERAL unnest(coalesce(p.proconfig, ARRAY[]::text[])) AS s
                 WHERE n.nspname = current_schema()
                   AND p.proname = '{VOLUME_SAMPLE_FUNCTION}'
                 ORDER BY s"
            ),
        )
        .await;
        assert_eq!(
            search_path,
            vec![format!("search_path={schema}, pg_temp")],
            "search_path is only current_schema() and pg_temp"
        );
        let definition = catalog_strings(
            db,
            format!(
                "SELECT pg_get_functiondef(p.oid) AS v
                 FROM pg_proc p
                 JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = current_schema()
                   AND p.proname = '{VOLUME_SAMPLE_FUNCTION}'"
            ),
        )
        .await
        .pop()
        .expect("function definition");
        let body_at = definition.find("$function$").expect("function body marker");
        let body = &definition[body_at + "$function$".len()..];
        let body = &body[..body.find("$function$").expect("function body end")];
        assert!(
            body.contains("FROM mega2_volume_reading"),
            "function body reads mega2_volume_reading: {body}"
        );
        assert!(
            !body.contains("trace_") && !body.contains("pg_catalog"),
            "function body reads only mega2_volume_reading: {body}"
        );
        let unqualified = body.replace("reading.", "");
        assert!(
            !unqualified.contains('.'),
            "function body is schema-qualified: {body}"
        );

        assert!(
            scalar_bool(
                db,
                &format!(
                    "SELECT has_function_privilege('{PUBLISHER_ROLE}', p.oid, 'EXECUTE') AS v
                     FROM pg_proc p
                     JOIN pg_namespace n ON n.oid = p.pronamespace
                     WHERE n.nspname = current_schema()
                       AND p.proname = '{VOLUME_SAMPLE_FUNCTION}'"
                ),
            )
            .await,
            "publisher role can execute the sample function"
        );
        assert!(
            scalar_bool(
                db,
                &format!(
                    "SELECT has_table_privilege(
                         '{PUBLISHER_ROLE}',
                         format('%I.{VOLUME_READING_TABLE}', current_schema())::regclass,
                         'SELECT'
                     ) AS v"
                ),
            )
            .await,
            "publisher role can select the reading table"
        );
        for privilege in ["INSERT", "UPDATE", "DELETE"] {
            assert!(
                !scalar_bool(
                    db,
                    &format!(
                        "SELECT has_table_privilege(
                             '{PUBLISHER_ROLE}',
                             format('%I.{VOLUME_READING_TABLE}', current_schema())::regclass,
                             '{privilege}'
                         ) AS v"
                    ),
                )
                .await,
                "publisher role must not receive {privilege}"
            );
        }
    }

    #[tokio::test]
    async fn trace_typed_admission_schema() {
        use crate::jupiter::tests::test_blank_db_connection;

        assert!(
            migration_names().contains(&"m20261202_000600_trace_typed_admission".to_owned()),
            "migrations() registers the admission migration"
        );
        let source = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("src/jupiter/migration/m20261202_000600_trace_typed_admission.rs"),
        )
        .expect("admission migration source");
        assert!(
            !source.contains("CREATE SCHEMA"),
            "admission migration must not create a schema"
        );

        let empty = tempfile::TempDir::new().expect("temp dir");
        let empty_db = test_blank_db_connection(empty.path()).await;
        apply_migrations(&empty_db, false)
            .await
            .expect("empty database up");
        assert_admission_objects(&empty_db).await;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == "m20261202_000600_trace_typed_admission")
            .expect("admission migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        let before = other_relation_snapshot(&db).await;
        let principal_id = "11111111-1111-4111-8111-111111111111";
        db.execute_raw(Statement::from_sql_and_values(
            DbBackend::Postgres,
            "INSERT INTO trace_principal (id) VALUES ($1)",
            [principal_id.into()],
        ))
        .await
        .expect("seed existing principal");
        Migrator::up(&db, Some(1))
            .await
            .expect("apply target migration");
        assert_eq!(
            other_relation_snapshot(&db).await,
            before,
            "existing database up does not change other tables"
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_principal").await,
            1
        );
        assert_eq!(
            scalar_i64(&db, "SELECT count(*)::bigint AS v FROM trace_storage_state").await,
            1
        );
        assert_admission_objects(&db).await;
    }

    #[tokio::test]
    async fn trace_typed_admission_schema_failed_up() {
        use crate::jupiter::tests::test_blank_db_connection;

        let clean = tempfile::TempDir::new().expect("temp dir");
        let clean_db = test_blank_db_connection(clean.path()).await;
        apply_migrations(&clean_db, false)
            .await
            .expect("first successful up");
        let clean_schema = admission_fingerprint(&clean_db).await;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == "m20261202_000600_trace_typed_admission")
            .expect("admission migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        db.execute_unprepared("CREATE VIEW trace_typed_admission AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail admission migration"
        );
        db.execute_unprepared("DROP VIEW trace_typed_admission")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false).await.expect("failed-up retry");
        assert_eq!(
            admission_fingerprint(&db).await,
            clean_schema,
            "failed-up retry schema equals the first successful up"
        );
    }

    async fn reservation_primary_key(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        catalog_strings(
            db,
            "SELECT a.attname AS v
             FROM pg_index i
             JOIN pg_class c ON c.oid = i.indrelid
             JOIN pg_namespace n ON n.oid = c.relnamespace
             JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true
             JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
             WHERE n.nspname = current_schema()
               AND c.relname = 'trace_typed_reservation'
               AND i.indisprimary
             ORDER BY k.ord"
                .to_owned(),
        )
        .await
    }

    async fn reservation_fingerprint(db: &sea_orm::DatabaseConnection) -> Vec<String> {
        let schema = catalog_strings(db, "SELECT current_schema() AS v".to_owned())
            .await
            .pop()
            .expect("current schema");
        let mut rows = catalog_strings(
            db,
            "SELECT column_name || '|' || data_type || '|' || is_nullable AS v
             FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'trace_typed_reservation'
             ORDER BY ordinal_position"
                .to_owned(),
        )
        .await;
        rows.extend(
            catalog_strings(
                db,
                "SELECT 'constraint|' || c.conname || '|' || pg_get_constraintdef(c.oid) AS v
                 FROM pg_constraint c
                 JOIN pg_class t ON t.oid = c.conrelid
                 JOIN pg_namespace n ON n.oid = t.relnamespace
                 WHERE n.nspname = current_schema()
                   AND t.relname = 'trace_typed_reservation'
                 ORDER BY c.conname"
                    .to_owned(),
            )
            .await,
        );
        rows.extend(
            catalog_strings(
                db,
                "SELECT 'index|' || indexname || '|' || indexdef AS v
                 FROM pg_indexes
                 WHERE schemaname = current_schema()
                   AND tablename = 'trace_typed_reservation'
                 ORDER BY indexname"
                    .to_owned(),
            )
            .await,
        );
        rows.into_iter()
            .map(|row| row.replace(&schema, "current_schema"))
            .collect()
    }

    async fn assert_reservation_table(db: &sea_orm::DatabaseConnection) {
        use crate::jupiter::storage::trace_typed_reservation_storage::{
            COUNTED_BYTES_COLUMN, EXPIRES_AT_COLUMN, RESERVATION_ID_COLUMN,
            RESERVATION_PRIMARY_KEY, RESERVATION_TABLE,
        };

        assert_eq!(
            scalar_i64(
                db,
                &format!(
                    "SELECT count(*)::bigint AS v
                     FROM pg_class c
                     JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname = current_schema()
                       AND c.relkind = 'r'
                       AND c.relname = '{RESERVATION_TABLE}'"
                ),
            )
            .await,
            1,
            "reservation table is an ordinary table in current_schema()"
        );
        assert_eq!(
            reservation_primary_key(db).await,
            RESERVATION_PRIMARY_KEY.map(str::to_owned).to_vec()
        );
        let columns = catalog_strings(
            db,
            "SELECT column_name AS v
             FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'trace_typed_reservation'
             ORDER BY ordinal_position"
                .to_owned(),
        )
        .await;
        for name in [
            EXPIRES_AT_COLUMN,
            RESERVATION_ID_COLUMN,
            COUNTED_BYTES_COLUMN,
        ] {
            assert!(columns.iter().any(|column| column == name), "{columns:?}");
        }
        for column in [RESERVATION_ID_COLUMN, COUNTED_BYTES_COLUMN] {
            assert_eq!(
                catalog_strings(
                    db,
                    format!(
                        "SELECT is_nullable AS v
                         FROM information_schema.columns
                         WHERE table_schema = current_schema()
                           AND table_name = 'trace_typed_reservation'
                           AND column_name = '{column}'"
                    ),
                )
                .await,
                vec!["NO".to_owned()],
                "{column} is required"
            );
            assert!(
                !reservation_primary_key(db)
                    .await
                    .iter()
                    .any(|key| key == column),
                "{column} is outside the primary key"
            );
        }
        assert_eq!(
            scalar_i64(
                db,
                "SELECT count(*)::bigint AS v
                 FROM pg_constraint c
                 JOIN pg_class src ON src.oid = c.conrelid
                 JOIN pg_namespace n ON n.oid = src.relnamespace
                 WHERE n.nspname = current_schema()
                   AND src.relname = 'trace_typed_reservation'
                   AND c.contype = 'f'",
            )
            .await,
            0,
            "reservation table has no foreign key"
        );
        assert_eq!(
            scalar_i64(
                db,
                "SELECT count(*)::bigint AS v FROM trace_typed_reservation",
            )
            .await,
            0
        );
    }

    #[tokio::test]
    async fn trace_typed_reservation_schema() {
        use crate::jupiter::tests::test_blank_db_connection;

        assert!(
            migration_names().contains(&"m20261202_000700_trace_typed_reservation".to_owned()),
            "migrations() registers the reservation migration"
        );

        let empty = tempfile::TempDir::new().expect("temp dir");
        let empty_db = test_blank_db_connection(empty.path()).await;
        apply_migrations(&empty_db, false)
            .await
            .expect("empty database up");
        assert_reservation_table(&empty_db).await;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == "m20261202_000700_trace_typed_reservation")
            .expect("reservation migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        let before = catalog_strings(
            &db,
            "SELECT 'column|' || table_name || '|' || column_name || '|' || data_type || '|' || is_nullable AS v
             FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name <> 'seaql_migrations'
             ORDER BY table_name, ordinal_position"
                .to_owned(),
        )
        .await;
        Migrator::up(&db, Some(1))
            .await
            .expect("apply target migration");
        let after = catalog_strings(
            &db,
            "SELECT 'column|' || table_name || '|' || column_name || '|' || data_type || '|' || is_nullable AS v
             FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name <> 'seaql_migrations'
               AND table_name <> 'trace_typed_reservation'
             ORDER BY table_name, ordinal_position"
                .to_owned(),
        )
        .await;
        assert_eq!(
            after, before,
            "existing database up does not change other tables"
        );
        assert_reservation_table(&db).await;
    }

    #[tokio::test]
    async fn trace_typed_reservation_schema_failed_up() {
        use crate::jupiter::tests::test_blank_db_connection;

        let clean = tempfile::TempDir::new().expect("temp dir");
        let clean_db = test_blank_db_connection(clean.path()).await;
        apply_migrations(&clean_db, false)
            .await
            .expect("first successful up");
        let clean_schema = reservation_fingerprint(&clean_db).await;

        let temp = tempfile::TempDir::new().expect("temp dir");
        let db = test_blank_db_connection(temp.path()).await;
        let all = Migrator::migrations();
        let target_idx = all
            .iter()
            .position(|migration| migration.name() == "m20261202_000700_trace_typed_reservation")
            .expect("reservation migration registered");
        Migrator::up(&db, Some(target_idx as u32))
            .await
            .expect("apply prior migrations");
        db.execute_unprepared("CREATE VIEW trace_typed_reservation AS SELECT 1 AS dummy")
            .await
            .expect("inject colliding view");
        assert!(
            apply_migrations(&db, false).await.is_err(),
            "colliding view must fail reservation migration"
        );
        db.execute_unprepared("DROP VIEW trace_typed_reservation")
            .await
            .expect("drop colliding view");
        apply_migrations(&db, false).await.expect("failed-up retry");
        assert_eq!(
            reservation_fingerprint(&db).await,
            clean_schema,
            "failed-up retry schema equals the first successful up"
        );
    }
}
