# coding=utf-8
#
# The Qubes OS Project, http://www.qubes-os.org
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
import importlib.machinery
import importlib.util
import multiprocessing
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SCRIPT = Path(__file__).parents[2] / "dom0-updates" / "qubes-receive-updates"
UNPACKER = "/usr/libexec/qubes/qfile-dom0-unpacker"
FORK = multiprocessing.get_context("fork")


class Transfer:
    """A qubes-receive-updates run in a process of its own"""

    def __init__(self, process, release):
        self.process = process
        self.release = release

    def finish(self):
        """Let the transfer end and return its exit code"""
        self.release.set()
        self.process.join(10)
        return self.process.exitcode


@pytest.fixture(name="receive")
def fixture_receive(tmp_path, monkeypatch):
    """
    Return the function that starts qubes-receive-updates on a scratch
    /var/lib/qubes/updates, with a transfer that sends no packages.

    It runs in a forked process, as it takes a lock and changes the umask
    until it exits. `pause` keeps the transfer running until `finish()`;
    `before_import` is called just before rpmkeys reads the keyring.
    `start.imported` has the keys that rpmkeys read.
    """
    loader = importlib.machinery.SourceFileLoader(
        "qubes_receive_updates", str(SCRIPT)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)

    updates = tmp_path / "updates"
    updates.mkdir()
    monkeypatch.setattr(module, "updates_dir", str(updates))
    monkeypatch.setattr(module, "updates_rpm_dir", str(updates / "rpm"))
    monkeypatch.setattr(
        module, "updates_repodata_dir", str(updates / "repodata")
    )
    monkeypatch.setattr(module, "updates_error_file", str(updates / "errors"))
    monkeypatch.setattr(module, "updates_keyring", str(updates / "keyring.asc"))
    monkeypatch.setattr(
        module, "grp", Mock(getgrnam=lambda _: Mock(gr_gid=os.getgid()))
    )
    monkeypatch.setenv("QREXEC_REMOTE_DOMAIN", "sys-net")
    updatevm = SimpleNamespace(name="sys-net")
    imported = tmp_path / "imported"
    transfers = []

    def start(pause=False, before_import=None):
        started = FORK.Event()
        release = FORK.Event()

        def check_call(argv, stdin=None):
            if argv[0] == "rpmkeys":
                if before_import:
                    before_import()
                keyring = f"/proc/self/fd/{stdin}" if stdin else argv[-1]
                keys = Path(keyring).read_text()
                with imported.open("a") as imported_file:
                    imported_file.write(keys)
            elif argv[0] == UNPACKER:
                started.set()
                if pause and not release.wait(10):
                    raise TimeoutError("transfer was not finished")
            elif argv[0] == "/usr/bin/createrepo_c":
                (Path(argv[-1]) / "repodata").mkdir(exist_ok=True)

        def run():
            module.subprocess.check_call = check_call
            module.handle_dom0updates(updatevm)

        process = FORK.Process(target=run)
        process.start()
        transfers.append(Transfer(process, release))
        if pause:
            assert started.wait(10)
        return transfers[-1]

    start.updates = updates
    start.imported = imported.read_text
    yield start
    for transfer in transfers:
        transfer.finish()


def write_keyring(updates, content):
    """Publish a keyring like qubes-export-repo-keys does"""
    new = updates / "keyring.new"
    new.write_text(content)
    new.rename(updates / "keyring.asc")


def test_no_parallel_transfer_after_keyring_replaced(receive, capfd):
    """
    The keyring of a finished or interrupted update is replaced by the one
    of the next update while the first transfer still runs.
    """
    write_keyring(receive.updates, "keys\n")
    first = receive(pause=True)
    write_keyring(receive.updates, "other keys\n")
    assert receive().finish() == 1
    assert "Another update transfer is in progress\n" in capfd.readouterr().err
    assert first.finish() == 0
    assert receive.imported() == "keys\n"


def test_keys_from_opened_keyring(receive):
    """rpmkeys must import the keys that were found when the file was opened"""
    write_keyring(receive.updates, "keys\n")
    transfer = receive(
        before_import=lambda: write_keyring(receive.updates, "other keys\n")
    )
    assert transfer.finish() == 0
    assert receive.imported() == "keys\n"
