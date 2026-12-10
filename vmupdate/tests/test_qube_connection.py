# coding=utf-8
#
# The Qubes OS Project, https://www.qubes-os.org
#
# Copyright (C) 2025  Jayant Saxena <jayantmcom@gmail.com>
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301,
# USA.
import io
from unittest.mock import Mock, patch

import pytest

from vmupdate.agent.source.status import FormatedLine, StatusInfo
from vmupdate.qube_connection import QubeConnection


@patch("vmupdate.qube_connection.shutdown_domains")
def test_wait_for_shutdown_when_vm_started_by_update(shutdown_domains):
    vm = Mock()
    vm.name = "hvm1"
    vm.is_running.side_effect = [False, True]
    vm.devices = {"pci": Mock()}
    vm.devices["pci"].get_assigned_devices.return_value = ["00_1f.2"]
    status_notifier = Mock()
    logger = Mock()

    with QubeConnection(
        vm,
        "/tmp/qubes-update",
        cleanup=False,
        logger=logger,
        show_progress=False,
        status_notifier=status_notifier,
    ):
        pass

    shutdown_domains.assert_called_once_with([vm], logger)
    vm.shutdown.assert_not_called()


@patch("vmupdate.qube_connection.shutdown_domains")
def test_do_not_wait_for_shutdown_without_assigned_pci(shutdown_domains):
    vm = Mock()
    vm.name = "hvm2"
    vm.is_running.side_effect = [False, True]
    vm.devices = {"pci": Mock()}
    vm.devices["pci"].get_assigned_devices.return_value = []
    status_notifier = Mock()
    logger = Mock()

    with QubeConnection(
        vm,
        "/tmp/qubes-update",
        cleanup=False,
        logger=logger,
        show_progress=False,
        status_notifier=status_notifier,
    ):
        pass

    vm.shutdown.assert_called_once_with()
    shutdown_domains.assert_not_called()


@patch("vmupdate.qube_connection.shutdown_domains")
def test_do_not_shutdown_if_vm_was_already_running(shutdown_domains):
    vm = Mock()
    vm.name = "hvm3"
    vm.is_running.return_value = True
    vm.devices = {"pci": Mock()}
    vm.devices["pci"].get_assigned_devices.return_value = ["00_1f.2"]
    status_notifier = Mock()
    logger = Mock()

    with QubeConnection(
        vm,
        "/tmp/qubes-update",
        cleanup=False,
        logger=logger,
        show_progress=False,
        status_notifier=status_notifier,
    ):
        pass

    vm.shutdown.assert_not_called()
    shutdown_domains.assert_not_called()


@patch.object(QubeConnection, "MAX_LINE_BYTES", 4)
@patch.object(QubeConnection, "MAX_OUTPUT_LINES", 3)
@patch.object(QubeConnection, "MAX_OUTPUT_BYTES", 100)
def test_limited_lines_cuts_long_lines_and_line_count():
    stream = io.BytesIO(b"a\nbcdefgh\ni\nj\nk\n")
    lines = list(QubeConnection._limited_lines(stream))
    assert lines == [b"a\n", b"bcde", b"i\n", QubeConnection.TRUNCATED_LINE]
    assert stream.read() == b""


@patch.object(QubeConnection, "MAX_OUTPUT_BYTES", 5)
def test_limited_lines_byte_count():
    lines = list(QubeConnection._limited_lines(io.BytesIO(b"abc\ndef\ng\n")))
    assert lines == [b"abc\n", QubeConnection.TRUNCATED_LINE]


def test_limited_lines_last_line_without_newline():
    lines = list(QubeConnection._limited_lines(io.BytesIO(b"a\nb")))
    assert lines == [b"a\n", b"b"]


@pytest.mark.parametrize(
    "stderr, progress, text",
    [
        (
            b"0\n10.5\nnan\ninf\n-Infinity\n1e999\n-3\n250\n42\n100\n7\n",
            [0.0, 10.5, 42.0, 100.0],
            ["nan", "inf", "-Infinity", "1e999", "-3", "250", "7"],
        ),
        (
            b"dom0 updating 0.0\ngarbage\n   \n12 monkeys\n1.2.3\n0x10\n\x1b[31m5\n50\n",
            [0.0, 50.0],
            ["garbage", "   ", "12 monkeys", "1.2.3", "0x10", "[31m5"],
        ),
    ],
    ids=["numbers", "text"],
)
def test_only_numbers_from_0_to_100_are_progress(stderr, progress, text):
    qube = Mock()
    qube.name = "untrusted"
    qube.klass = "TemplateVM"
    proc = Mock(stdout=io.BytesIO(b""), stderr=io.BytesIO(stderr))
    proc.wait.return_value = 0
    qube.run_service.return_value = proc
    status_notifier = Mock()
    qconn = QubeConnection(
        qube,
        "/run/qubes-update/",
        cleanup=False,
        logger=Mock(),
        show_progress=True,
        status_notifier=status_notifier,
    )
    qconn.run_entrypoint(["entrypoint"], agent_args=None)
    msgs = [call.args[0] for call in status_notifier.put.call_args_list]
    assert [m.info for m in msgs if isinstance(m, StatusInfo)] == progress
    assert [m.message for m in msgs if isinstance(m, FormatedLine)] == text


@patch.object(QubeConnection, "MAX_OUTPUT_BYTES", 4)
def test_read_limited():
    assert QubeConnection._read_limited(io.BytesIO(b"abcd")) == b"abcd"
    stream = io.BytesIO(b"abcdefgh")
    assert (
        QubeConnection._read_limited(stream)
        == b"abcd\n" + QubeConnection.TRUNCATED_LINE
    )
    assert stream.read() == b""
