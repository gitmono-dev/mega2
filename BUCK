load("//tools/buck2:mega2.bzl", "mega2_binary", "mega2_smoke", "mega2_test", "mega2_native_test")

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

# Keep the build-action receipt for callers using buck2 build.
mega2_test(
    name = "mega2-test",
    binary = ":mega2",
    verify = "tools/buck2/cli_test.sh",
)

mega2_native_test(
    name = "mega2-native-test",
    binary = ":mega2",
    verify = "tools/buck2/cli_test.sh",
)

# The entire repository (including hidden Cargo configuration, migrations and
# fixtures) is the input. Never enumerate a smaller synthetic set of tests.
mega2_native_test(
    name = "mega2-all-tests",
    verify = "tools/buck2/full_test.sh",
)
