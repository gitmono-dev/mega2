# These targets run in Orion's prelude-free root cell. Cargo owns the locked
# crate graph. Buck2 declares the complete package inputs and executable edge.
def _binary_impl(ctx: AnalysisContext) -> list[Provider]:
    binary = ctx.actions.declare_output("mega2")
    command = cmd_args("/bin/sh", ctx.attrs.build, binary.as_output())
    if ctx.attrs.compile_scope:
        command.add("--compile-scope", ctx.attrs.compile_cache, ctx.attrs.compile_scope)
    command.add(ctx.attrs.srcs)
    ctx.actions.run(
        command,
        always_print_stderr = bool(ctx.attrs.compile_scope),
        category = "mega2_cargo_build",
        local_only = True,
        allow_cache_upload = False,
    )
    return [DefaultInfo(default_output = binary), RunInfo(args = cmd_args(binary))]

mega2_binary = rule(
    impl = _binary_impl,
    attrs = {
        "build": attrs.source(),
        "compile_cache": attrs.source(),
        "compile_scope": attrs.string(default = ""),
        "srcs": attrs.list(attrs.source()),
    },
)

def _smoke_impl(ctx: AnalysisContext) -> list[Provider]:
    receipt = ctx.actions.declare_output("mega2-smoke.txt")
    ctx.actions.run(
        cmd_args(
            "/bin/sh",
            ctx.attrs.verify,
            ctx.attrs.binary,
            ctx.attrs.manifest,
            ctx.attrs.lock,
            receipt.as_output(),
        ),
        category = "mega2_cli_smoke",
        local_only = True,
        allow_cache_upload = False,
        always_print_stderr = True,
    )
    return [DefaultInfo(default_output = receipt)]

mega2_smoke = rule(
    impl = _smoke_impl,
    attrs = {
        "binary": attrs.source(),
        "manifest": attrs.source(),
        "lock": attrs.source(),
        "verify": attrs.source(),
    },
)
