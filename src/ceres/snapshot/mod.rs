//! MST/2 snapshot domain (spec 02/03): fixed views over pinned Git trees.
//!
//! Native deployments retain their original descriptor identities. Composite
//! views are selected only after explicit publication of a fixed manifest.
pub(crate) mod chunk_map_gate;
pub(crate) mod chunk_map_index;
pub mod chunks;
pub(crate) mod content_budget;
pub mod descriptor;
pub mod error;
pub(crate) mod frame_cache;
pub mod frame_stream;
pub mod git_retention;
pub(crate) mod metadata_install;
pub mod metrics;
pub mod namespace;
pub mod pages;
pub(crate) mod projection_observation;
pub(crate) mod projection_writer;
pub mod publication;
pub mod region_hints;
pub mod resolver;
pub mod retention;
pub mod retention_dag;
pub(crate) mod rooted_metadata_install;
pub(crate) mod rooted_metadata_projection;
pub mod runtime;
pub mod scheduler;
pub mod scope_identity;
pub(crate) mod segment_store;
pub mod view;
