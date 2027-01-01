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
import os
import shutil
import subprocess
from pathlib import Path

import pytest

# pylint: disable=redefined-outer-name

SCRIPT = Path(__file__).parents[2] / "dom0-updates" / "qubes-export-repo-keys"

# Shaped like qubes-release's qubes-dom0.repo, plus a repository whose keys
# can't be used
REPOS = """\
[qubes-dom0-current]
name = current
baseurl = https://yum.qubes-os.org/r$releasever/current/host/fc41
enabled = 1
gpgkey = file://{keys}/RPM-GPG-KEY-qubes-$releasever-primary

[qubes-dom0-unstable]
name = unstable
baseurl = https://yum.qubes-os.org/r$releasever/unstable/host/fc41
enabled = 0
gpgkey = file://{keys}/RPM-GPG-KEY-qubes-$releasever-unstable

[remote-key]
name = remote key
baseurl = https://example.org/repo
enabled = 0
gpgkey = https://example.org/key.asc, file://{keys}/RPM-GPG-KEY-missing
"""

pytestmark = pytest.mark.skipif(
    shutil.which("dnf5") is None, reason="needs dnf5, as in dom0"
)


@pytest.fixture
def export_keys(tmp_path):
    """
    Run the script with the given options and a `dnf` that runs dnf5 on the
    repositories above, with release 4.3 as dom0 of R4.3 has it.

    Return its exit code, the names of the keys it wrote (None if it wrote no
    keyring), its stderr and the keyring's mode.
    """
    keys = tmp_path / "keys"
    keys.mkdir()
    for name in ("4.3-primary", "4.3-unstable", "4.4-primary"):
        (keys / f"RPM-GPG-KEY-qubes-{name}").write_text(f"{name}\n")
    repos = tmp_path / "repos"
    repos.mkdir()
    (repos / "qubes-dom0.repo").write_text(REPOS.format(keys=keys))
    dnf_vars = tmp_path / "vars"
    dnf_vars.mkdir()
    (dnf_vars / "releasever").write_text("4.3\n")
    dnf = tmp_path / "bin" / "dnf"
    dnf.parent.mkdir()
    dnf.write_text(
        f'#!/bin/sh\nexec dnf5 "$@" --setopt=reposdir={repos}'
        f" --setopt=varsdir={dnf_vars}\n"
    )
    dnf.chmod(0o755)
    env = dict(os.environ, PATH=f"{dnf.parent}:{os.environ['PATH']}")
    keyring = tmp_path / "keyring.asc"

    def run(*options, umask=0o022):
        result = subprocess.run(
            ["bash", str(SCRIPT), str(keyring), *options],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            umask=umask,
        )
        if not keyring.exists():
            return result.returncode, None, result.stderr, None
        return (
            result.returncode,
            keyring.read_text().split(),
            result.stderr,
            keyring.stat().st_mode & 0o777,
        )

    return run


@pytest.mark.parametrize(
    "options, expected",
    [
        # what qubes-dom0-update sends to the UpdateVM for a plain update
        ("--exclude=qubes-template-* -y", "4.3-primary"),
        # qubes-dist-upgrade, STAGE 2: qubes-dom0-update --clean --best
        # --allowerasing -y --action=update --releasever=4.4 qubes-release
        (
            "--exclude=qubes-template-* --clean --best --allowerasing -y "
            "--action=update --releasever=4.4 qubes-release",
            "4.4-primary",
        ),
        ("--setvar=releasever=4.4", "4.4-primary"),
        ("--enablerepo=qubes-dom0-unstable", "4.3-primary 4.3-unstable"),
        ("--setopt=qubes-dom0-unstable.enabled=1", "4.3-primary 4.3-unstable"),
        ("--repo=qubes-dom0-unstable", "4.3-unstable"),
        ("--repoid=qubes-dom0-unstable", "4.3-unstable"),
        (
            "--disablerepo=qubes-dom0-current --enablerepo=qubes-dom0-unstable",
            "4.3-unstable",
        ),
        (
            "--disable-repo=qubes-dom0-current --enable-repo=qubes-dom0-unstable",
            "4.3-unstable",
        ),
        # the later option wins, as in the UpdateVM's dnf
        (
            "--enablerepo=qubes-dom0-unstable "
            "--setopt=qubes-dom0-unstable.enabled=0",
            "4.3-primary",
        ),
    ],
)
def test_keys_of_enabled_repos(export_keys, options, expected):
    returncode, keys, stderr, mode = export_keys(*options.split())
    assert (returncode, stderr) == (0, "")
    assert keys == expected.split()
    assert mode == 0o644


def test_unusable_keys(export_keys, tmp_path):
    returncode, keys, stderr, _ = export_keys("--enablerepo=remote-key")
    assert returncode == 0
    assert keys == ["4.3-primary"]
    assert stderr.splitlines() == [
        f"WARNING: cannot use signing key file://{tmp_path}"
        "/keys/RPM-GPG-KEY-missing",
        "WARNING: cannot use signing key https://example.org/key.asc",
    ]


def test_no_keys(export_keys):
    returncode, keys, stderr, _ = export_keys("--disablerepo=*")
    assert returncode == 1
    assert keys is None
    assert stderr == (
        "ERROR: cannot find signing keys of the enabled repositories\n"
    )


def test_dnf_error(export_keys):
    returncode, keys, stderr, _ = export_keys("--enablerepo=no-such-repo")
    assert returncode != 0
    assert keys is None
    assert "cannot find signing keys" not in stderr


def test_keyring_replaced_not_rewritten(export_keys, tmp_path):
    """A transfer that has the old keyring open must read all of it"""
    keyring = tmp_path / "keyring.asc"
    keyring.write_text("old keys\n")
    with keyring.open() as opened:
        returncode, keys, _, _ = export_keys()
        assert opened.read() == "old keys\n"
    assert returncode == 0
    assert keys == ["4.3-primary"]
    assert not list(tmp_path.glob("keyring.asc.*"))


def test_keyring_readable_with_strict_umask(export_keys):
    returncode, keys, _, mode = export_keys(umask=0o077)
    assert returncode == 0
    assert keys == ["4.3-primary"]
    assert mode == 0o644
