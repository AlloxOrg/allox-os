import pytest

from allox.runtime.sandboxing import build_bwrap_argv
from allox.workspace.daemon import WorkspaceService
from allox.workspace.store import WorkspaceError
from allox_session_services.runtime import validate_spec


def test_service_requires_isolated_network_and_recovery_checks(tmp_path):
    with pytest.raises(WorkspaceError, match="requires isolated Session networking"):
        WorkspaceService(None, service_recovery_root=tmp_path)


def test_read_only_service_uses_private_tmp_without_writeback():
    argv = build_bwrap_argv("/current", "/shared", "agent", "session",
                           ("/usr/bin/true",), read_only_service=True)
    assert argv[argv.index("/current") - 1:argv.index("/current") + 2] == [
        "--ro-bind", "/current", "/workspace",
    ]
    assert argv[argv.index("/shared") - 1] == "--ro-bind"
    assert argv[argv.index("/tmp") - 1] == "--tmpfs"
    assert not any(".allox-tmp" in arg for arg in argv)


@pytest.mark.parametrize("override", [
    {"argv": ["relative"]}, {"argv": ["/bin/sh\0"]}, {"port": True}, {"port": 80},
    {"path": "/health\nheader"}, {"timeout": 60}, {"body": ""}, {"environment": {}},
])
def test_invalid_service_definition_is_rejected(override):
    value = {"argv": ["/usr/bin/true"], "port": 8080, "body": "ready", **override}
    with pytest.raises(WorkspaceError):
        validate_spec(value)
