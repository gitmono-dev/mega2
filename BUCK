load("//tools/buck2:mega2.bzl", "mega2_binary", "mega2_smoke")

# Keep the source closure explicit, including migrations and other include_str! data.
mega2_binary(
    name = "mega2",
    build = "tools/buck2/build.sh",
    compile_cache = "tools/buck2/compile_cache.py",
    compile_scope = read_root_config("orion", "compile_scope") or "",
    srcs = [
        "Cargo.toml",
        "Cargo.lock",
        "config/config.toml",
        "docker/Dockerfile.buck2-mega2",
    ] + glob(["src/**"]),
)

mega2_smoke(
    name = "mega2-smoke",
    binary = ":mega2",
    manifest = "Cargo.toml",
    lock = "Cargo.lock",
    verify = "tools/buck2/smoke.sh",
)
