"""Connect real Darwin filesystem checks to an isolated Linux-safe fixture."""
from functools import partial
from unittest import mock


def use_fixture_darwin_etc(test, migrator, directory):
    """Keep the real fstab and disk-probe logic, with a directory that the test owns."""
    directory.mkdir(exist_ok=True)
    check = migrator.darwin_fstab_precheck
    patcher = mock.patch.object(
        migrator, "darwin_fstab_precheck", partial(check, etc_path=str(directory)),
    )
    patcher.start()
    test.addCleanup(patcher.stop)
