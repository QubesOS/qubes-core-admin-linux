# coding=utf-8
#
# The Qubes OS Project, https://www.qubes-os.org
#
# Copyright (C) 2026  Janik Besendorf <janik@besendorf.org>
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
import logging
import os
import sys

import pytest

# the agent imports its modules as "source.*", like when run in a qube
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))

# pylint: disable=wrong-import-position,import-error
from source.common.package_manager import AgentType  # noqa: E402
from source.common.process_result import ProcessResult  # noqa: E402
from source.pacman.pacman_cli import PACMANCLI  # noqa: E402

PRIVATE_KEYS_DIR = "/etc/pacman.d/gnupg/private-keys-v1.d"


def colons(*fingerprints):
    """gpg --with-colons output with one primary key (and subkey) each"""
    lines = []
    for fpr in fingerprints:
        lines += [
            "pub:-:255:22:0000000000000000:1600000000:::-:::scESC::::::23::0:",
            f"fpr:::::::::{fpr}:",
            "uid:-::::1600000000::0000::Someone <someone@example.org>::::::::",
            "sub:-:255:18:1111111111111111:1600000000::::::e::::::23:",
            "fpr:::::::::SUBKEY" + fpr[6:] + ":",
        ]
    return "\n".join(lines) + "\n"


class FakePacman(PACMANCLI):
    """PACMANCLI with run_cmd answered from a table instead of running"""

    def __init__(self, tmp_path, responses):
        super().__init__(logging.NullHandler(), logging.DEBUG, AgentType.VM)
        self.KEYRINGS_DIR = str(tmp_path / "keyrings")
        os.makedirs(self.KEYRINGS_DIR)
        self.MOUNTS_FILE = str(tmp_path / "mounts")
        self.responses = responses
        self.calls = []

    def add_keyring(self, name):
        path = os.path.join(self.KEYRINGS_DIR, name)
        with open(path, "w", encoding="utf-8"):
            pass
        return path

    def set_mount(self, fstype):
        with open(self.MOUNTS_FILE, "w", encoding="utf-8") as mounts:
            mounts.write("/dev/mapper/dmroot / ext4 rw,relatime 0 0\n")
            if fstype:
                mounts.write(f"tmpfs {PRIVATE_KEYS_DIR} {fstype} rw 0 0\n")

    def run_cmd(self, command, realtime=True):
        self.calls.append(command)
        for key, response in self.responses.items():
            if tuple(command[: len(key)]) == key:
                if callable(response):
                    response = response(self)
                code, out = response
                return ProcessResult(code, out)
        if command[0] == "gpg":
            target = command[-1]
            if command[-2] == "--show-keys":
                key = ("show-keys", os.path.basename(target))
            else:
                key = ("list-keys",)
            response = self.responses.get(key, (0, ""))
            if callable(response):
                response = response(self)
            code, out = response
            return ProcessResult(code, out)
        return ProcessResult(0, "")

    def commands(self):
        """calls other than read-only queries"""
        return [
            " ".join(c)
            for c in self.calls
            if c[0] != "gpg"
            and c[:2] not in (["pacman", "-Qqo"], ["pacman", "-Qqu"])
        ]


@pytest.fixture(name="pacman")
def fixture_pacman(tmp_path):
    def make(responses, mount="ramfs", keyrings=("archlinux.gpg",)):
        pkg = FakePacman(tmp_path, responses)
        pkg.set_mount(mount)
        for keyring in keyrings:
            pkg.add_keyring(keyring)
        return pkg

    return make


def key_b_after(*commands):
    """gpg lists key A, and also key B once any of commands ran"""

    def response(pkg):
        ran = any(" ".join(c).startswith(commands) for c in pkg.calls)
        return (0, colons("AAAA00", "BBBB00") if ran else colons("AAAA00"))

    return response


QQO = ("pacman", "-Qqo")
QQU = ("pacman", "-Qqu")
SHOW = ("show-keys", "archlinux.gpg")
LIST = ("list-keys",)


def test_nothing_to_do(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (0, "firefox\n"),
            SHOW: (0, colons("AAAA00")),
            LIST: (0, colons("AAAA00", "CCCC00")),
        }
    )
    pkg.prepare_keyring()
    assert pkg.commands() == ["pacman -Sy"]


def test_keyring_upgrade_first(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\nqubes-vm-keyring\n"),
            QQU: (0, "firefox\narchlinux-keyring\n"),
            SHOW: (0, colons("AAAA00")),
            LIST: (0, colons("AAAA00")),
        }
    )
    pkg.prepare_keyring()
    assert pkg.commands() == [
        "pacman -Sy",
        "pacman-key --init",
        "pacman --noconfirm -S archlinux-keyring",
    ]


def test_populate_if_keyring_scriptlet_failed(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (0, "archlinux-keyring\n"),
            # the upgraded keyring package ships key B
            SHOW: key_b_after("pacman --noconfirm -S "),
            LIST: key_b_after("pacman-key --populate"),
        }
    )
    pkg.prepare_keyring()
    assert pkg.commands() == [
        "pacman -Sy",
        "pacman-key --init",
        "pacman --noconfirm -S archlinux-keyring",
        "pacman-key --populate",
    ]


def test_populate_missing_keys_before_keyring_upgrade(pacman):
    # the new keyring package may be signed by a key that is missing
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (0, "archlinux-keyring\n"),
            SHOW: (0, colons("AAAA00", "BBBB00")),
            LIST: key_b_after("pacman-key --populate"),
        }
    )
    pkg.prepare_keyring()
    assert pkg.commands() == [
        "pacman -Sy",
        "pacman-key --init",
        "pacman-key --populate",
        "pacman --noconfirm -S archlinux-keyring",
    ]


def test_populate_failure_skips_keyring_upgrade(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (0, "archlinux-keyring\n"),
            SHOW: (0, colons("AAAA00", "BBBB00")),
            LIST: (0, colons("AAAA00")),
            ("pacman-key", "--populate"): (1, ""),
        }
    )
    result = pkg.upgrade_internal(remove_obsolete=False)
    assert result.code == 0
    assert pkg.commands() == [
        "pacman -Sy",
        "pacman-key --init",
        "pacman-key --populate",
        "pacman --noconfirm -Syu",
    ]


def test_repair_missing_keys_without_keyring_upgrade(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (1, ""),
            SHOW: (0, colons("AAAA00", "BBBB00")),
            LIST: (0, colons("AAAA00")),
        }
    )
    pkg.prepare_keyring()
    assert pkg.commands() == [
        "pacman -Sy",
        "pacman-key --init",
        "pacman-key --populate",
    ]


def test_upgrade_runs_after_keyring(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (0, "archlinux-keyring\n"),
            SHOW: (0, colons("AAAA00")),
            LIST: (0, colons("AAAA00")),
        }
    )
    result = pkg.upgrade_internal(remove_obsolete=False)
    assert result.code == 0
    assert pkg.commands()[-1] == "pacman --noconfirm -Syu"
    assert pkg.commands().index("pacman --noconfirm -S archlinux-keyring") < (
        pkg.commands().index("pacman --noconfirm -Syu")
    )


@pytest.mark.parametrize("mount", [None, "ext4", "tmpfs"])
def test_no_key_generated_outside_ramfs(pacman, mount):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (0, "archlinux-keyring\n"),
        },
        mount=mount,
    )
    pkg.upgrade_internal(remove_obsolete=False)
    assert pkg.commands() == ["pacman -Sy", "pacman --noconfirm -Syu"]


def test_init_failure_falls_back_to_plain_upgrade(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            QQU: (0, "archlinux-keyring\n"),
            ("pacman-key", "--init"): (1, ""),
        }
    )
    result = pkg.upgrade_internal(remove_obsolete=False)
    assert result.code == 0
    assert pkg.commands() == [
        "pacman -Sy",
        "pacman-key --init",
        "pacman --noconfirm -Syu",
    ]


def test_sync_failure_skips_keyring_check(pacman):
    pkg = pacman(
        {
            QQO: (0, "archlinux-keyring\n"),
            ("pacman", "-Sy"): (1, ""),
        }
    )
    pkg.upgrade_internal(remove_obsolete=False)
    assert pkg.commands() == ["pacman -Sy", "pacman --noconfirm -Syu"]


def test_no_keyrings_installed(pacman):
    pkg = pacman({}, keyrings=())
    pkg.upgrade_internal(remove_obsolete=False)
    assert pkg.commands() == ["pacman --noconfirm -Syu"]


def test_primary_fingerprints_ignore_subkeys():
    out = colons("AAAA00", "bbbb00")
    # pylint: disable=protected-access
    assert PACMANCLI._primary_fingerprints(out) == {"AAAA00", "BBBB00"}
