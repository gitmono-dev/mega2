// Shared black-box test config generation (integration.md Phase 0).
//
// These helpers only emit TOML / copy the repo review sample config; they do NOT
// import the `mega2-core` crate, so black-box tests that drive the real
// CLI binary via `CARGO_BIN_EXE_mega2` stay decoupled from the library.
//
// Git-cli runner/credential helpers live in `common/git_cli.rs` and are
// included (via `#[path]`) only by the git-facing targets `integration_git_cli`,
// `integration_git_lfs`, and `integration_git_ssh`, so `integration_vault`
// does not compile unused git symbols into its target.

use std::{fs, path::Path};

#[allow(
    dead_code,
    reason = "RustFS endpoint is used by S3 integration targets only"
)]
pub fn rustfs_endpoint() -> String {
    std::env::var("MEGA2_IT_RUSTFS_URL")
        .unwrap_or_else(|_| "http://127.0.0.1:19000".to_string())
        .trim_end_matches('/')
        .to_string()
}

#[allow(
    dead_code,
    reason = "RustFS probe is used by S3 integration targets only"
)]
pub fn rustfs_available(endpoint: &str) -> bool {
    let url = url::Url::parse(endpoint).expect("valid RustFS test endpoint");
    std::net::TcpStream::connect((
        url.host_str().expect("RustFS test host"),
        url.port_or_known_default().expect("RustFS test port"),
    ))
    .is_ok()
}

pub fn write_full_config(path: &Path) {
    // Product sample defaults to `admin = ["mega2"]` (local convenience), but
    // the git/SSH/LFS IT harness and seeded cedar fixtures still use the
    // stable `benjamin_747` principal. Keep IT configs aligned with those
    // fixtures without rewriting every case.
    let text = include_str!("../../config/config-review.toml").replacen(
        r#"admin = ["mega2"]"#,
        r#"admin = ["benjamin_747"]"#,
        1,
    );
    assert!(
        text.contains(r#"admin = ["benjamin_747"]"#),
        "IT config rewrite expected admin = [\"mega2\"] in config/config-review.toml"
    );
    fs::write(path, text).expect("write full config");
}

/// Write the repo review sample config into `case_dir/config.toml` (ADR-GM-05 layout).
#[allow(
    dead_code,
    reason = "SSH case layout helper; unused by vault/HTTP targets that share common/mod.rs"
)]
pub fn write_case_config(case_dir: &Path) -> std::path::PathBuf {
    fs::create_dir_all(case_dir).expect("create case dir for config");
    let path = case_dir.join("config.toml");
    write_full_config_with_append(&path, "");
    path
}

/// Write the repo review sample `config/config-review.toml`, then append extra TOML.
///
/// Used by GM-03 to inject a per-case `[git] anonymous_access = false` block
/// without modifying the checked-in sample config (which has no `[git]`).
#[allow(
    dead_code,
    reason = "HTTP anonymous-access helper; unused by vault target that shares common/mod.rs"
)]
pub fn write_full_config_with_append(path: &Path, append: &str) {
    if append.is_empty() {
        write_full_config(path);
        return;
    }
    // Keep the IT admin rewrite in sync with `write_full_config`.
    let mut body = include_str!("../../config/config-review.toml").replacen(
        r#"admin = ["mega2"]"#,
        r#"admin = ["benjamin_747"]"#,
        1,
    );
    assert!(
        body.contains(r#"admin = ["benjamin_747"]"#),
        "IT config rewrite expected admin = [\"mega2\"] in config/config-review.toml"
    );
    if !body.ends_with('\n') {
        body.push('\n');
    }
    body.push_str(append);
    if !append.ends_with('\n') {
        body.push('\n');
    }
    fs::write(path, body).expect("write full config");
}

#[allow(
    dead_code,
    reason = "Only S3 integration tests require isolated credentials"
)]
pub fn rustfs_access_key() -> String {
    std::env::var("MEGA2_IT_RUSTFS_ACCESS_KEY").unwrap_or_else(|_| "rustfs".into())
}

#[allow(
    dead_code,
    reason = "Only S3 integration tests require isolated credentials"
)]
pub fn rustfs_secret_key() -> String {
    std::env::var("MEGA2_IT_RUSTFS_SECRET_KEY").unwrap_or_else(|_| "rustfs_secret".into())
}
