"""Test SELinux mode changes across the vmupdate agent lifecycle."""

import importlib
import subprocess
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from vmupdate.agent.source.common.exit_codes import EXIT
from vmupdate.agent.source.common.process_result import ProcessResult


@pytest.fixture
def fedora_agent(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "agent"))
    agent = importlib.import_module("entrypoint")
    plugin = importlib.import_module("source.plugins.fix_meminfo_writer_label")
    monkeypatch.setattr(
        agent.plugins, "entrypoints", [plugin.fix_meminfo_writer_label]
    )
    logs = Mock(return_value=(Mock(), None, 20, None, None))
    monkeypatch.setattr(agent, "init_logs", logs)
    data = {"id": "fedora", "os_family": "RedHat", "release": "43"}
    monkeypatch.setattr(agent, "get_os_data", Mock(return_value=data))
    monkeypatch.setattr(agent, "os", Mock())
    monkeypatch.setattr(plugin, "os", Mock())
    commands = Mock()
    commands.call.return_value = 0
    commands.check_output.side_effect = [
        "qubes_meminfo_writer_exec_t",
        "Enforcing\n",
    ]
    monkeypatch.setattr(plugin, "subprocess", commands)
    commands.CalledProcessError = subprocess.CalledProcessError
    manager = Mock()
    monkeypatch.setattr(
        agent, "import_rhel_package_manager", Mock(return_value=manager)
    )

    def post_update(*args, **kwargs):
        commands.check_call.assert_called_with(["setenforce", "1"])
        return ProcessResult()

    monkeypatch.setattr(agent, "run_post_update_hook", post_update)
    return agent, manager, commands


@pytest.mark.parametrize("result", [EXIT.OK, EXIT.ERR_VM_UPDATE])
def test_restore_after_upgrade(fedora_agent, result):
    agent, manager, commands = fedora_agent

    def upgrade(**kwargs):
        commands.check_call.assert_called_once_with(["setenforce", "0"])
        return result

    manager.return_value.upgrade.side_effect = upgrade
    assert agent.main(["--no-cleanup"]) == result
    assert commands.check_call.call_args_list == [
        call(["setenforce", "0"]),
        call(["setenforce", "1"]),
    ]


def test_restore_on_setup_exception(fedora_agent):
    agent, manager, commands = fedora_agent
    manager.side_effect = RuntimeError("setup failed")
    with pytest.raises(RuntimeError, match="setup failed"):
        agent.main([])
    commands.check_call.assert_called_with(["setenforce", "1"])


def test_leave_permissive_unchanged(fedora_agent):
    agent, manager, commands = fedora_agent
    commands.check_output.side_effect = [
        "qubes_meminfo_writer_exec_t",
        "Permissive\n",
    ]
    manager.return_value.upgrade.return_value = EXIT.ERR_VM_UPDATE
    agent.main(["--no-cleanup"])
    commands.check_call.assert_not_called()


def test_restore_failure_is_reported(fedora_agent):
    agent, manager, commands = fedora_agent
    manager.return_value.upgrade.return_value = EXIT.OK
    commands.check_call.side_effect = [
        0,
        subprocess.CalledProcessError(1, "setenforce"),
    ]
    with pytest.raises(RuntimeError, match="Failed to restore SELinux"):
        agent.main([])


def test_disabled_selinux(fedora_agent):
    agent, manager, commands = fedora_agent
    commands.call.return_value = 1
    manager.return_value.upgrade.return_value = EXIT.ERR_VM_UPDATE
    agent.main(["--no-cleanup"])
    commands.check_output.assert_not_called()
    commands.check_call.assert_not_called()


def test_failed_switch_does_not_schedule_restore(fedora_agent):
    agent, manager, commands = fedora_agent
    commands.check_call.side_effect = subprocess.CalledProcessError(
        1, "setenforce"
    )
    manager.return_value.upgrade.return_value = EXIT.ERR_VM_UPDATE
    agent.main(["--no-cleanup"])
    commands.check_call.assert_called_once_with(["setenforce", "0"])
