# coding=utf-8
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2022  Piotr Bartman <prbartman@invisiblethingslab.com>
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

import glob
import os
from typing import List, Dict, Set
from logging import Handler

from source.common.package_manager import PackageManager, AgentType
from source.common.process_result import ProcessResult
from source.common.exit_codes import EXIT


class PACMANCLI(PackageManager):
    PROGRESS_REPORTING = False
    KEYRINGS_DIR = "/usr/share/pacman/keyrings"
    GNUPG_HOME = "/etc/pacman.d/gnupg"
    PRIVATE_KEYS_DIR = "/etc/pacman.d/gnupg/private-keys-v1.d"
    MOUNTS_FILE = "/proc/self/mounts"

    def __init__(
        self, log_handler: Handler, log_level: int, agent_type: AgentType
    ) -> None:
        super().__init__(log_handler, log_level, agent_type)
        if self.type is AgentType.UPDATE_VM:
            raise NotImplementedError("Pacman do not support update proxy VM.")
        self.package_manager = "pacman"

    # pylint: disable=unused-argument
    def refresh(self, hard_fail: bool) -> ProcessResult:
        """
        Use package manager to refresh available packages.

        Note: Is a no-op in ArchLinux because upgrade takes care of it, and
        having just sync could cause problems.
        See: https://github.com/QubesOS/qubes-core-admin-linux/pull/139#pullrequestreview-1845574713

        :return: (exit_code, stdout, stderr)
        """
        cmd = ["true"]
        return self.run_cmd(cmd)

    def get_packages(self) -> Dict[str, List[str]]:
        """
        Use pacman to return the installed packages and their versions.
        """

        cmd = [self.package_manager, "-Q"]
        # EXAMPLE OUTPUT:
        # qubes-vm-core 4.2.25-1
        result = self.run_cmd(cmd, realtime=False)

        packages: Dict[str, List[str]] = {}
        for line in result.out.splitlines():
            package, version = line.split()
            packages.setdefault(package, []).append(version)

        return packages

    # pylint: disable=unused-argument
    def get_action(self, remove_obsolete: bool) -> List[str]:
        """
        Pacman will handle obsoletions itself
        """
        return ["--noconfirm", "-Syu"]

    def upgrade_internal(self, remove_obsolete: bool) -> ProcessResult:
        """
        Prepare the pacman keyring if needed, then run upgrade via CLI.
        """
        self.prepare_keyring()
        return super().upgrade_internal(remove_obsolete)

    def prepare_keyring(self) -> None:
        """
        Make sure pacman can populate its keyring during the upgrade.

        The pacman master key is kept in a ramfs (see /etc/fstab), so that
        qubes based on a template cannot craft packages the template would
        accept as correctly signed. As a consequence, the key is gone after
        every restart, and `pacman-key --populate`, which keyring packages
        (archlinux-keyring, qubes-vm-keyring) run on upgrade, fails without
        it. New packager keys then never get imported and trusted, and later
        upgrades fail with "required key missing from keyring".

        Generate a new, volatile master key only when the keyring actually
        needs to be populated: a keyring package is about to be upgraded,
        or keys of an installed keyring are missing (an earlier populate
        failed). Missing keys are populated before upgrading the keyring
        packages, because the new keyring package itself may be signed by
        one of them. The keyring packages are upgraded before everything
        else (as recommended by Arch Linux), so packages signed by new
        packager keys can be verified in the main upgrade.

        This is best effort: if anything goes wrong, the regular upgrade runs
        as it would without this step.
        """
        assert isinstance(self.package_manager, str)
        keyring_pkgs = self._keyring_packages()
        if not keyring_pkgs:
            return

        sync = self.run_cmd([self.package_manager, "-Sy"], realtime=False)
        if sync.code != 0:
            self.log.warning(
                "Syncing package databases failed with code %d, skipping "
                "keyring check: %s",
                sync.code,
                sync.err.strip(),
            )
            return

        to_upgrade = sorted(keyring_pkgs & self._upgradable_packages())
        needs_populate = self._keyring_needs_populate()
        if not to_upgrade and not needs_populate:
            return

        if not self._init_master_key():
            return

        if needs_populate and not self._populate_keyring():
            return

        if to_upgrade:
            print(
                "Upgrading pacman keyring first: " + ", ".join(to_upgrade),
                flush=True,
            )
            result = self.run_cmd(
                [self.package_manager, "--noconfirm", "-S", *to_upgrade]
            )
            if result.code != 0:
                self.log.warning(
                    "Upgrading keyring packages failed with code: %d",
                    result.code,
                )
                return

            # keyring packages populate the keyring on upgrade themselves,
            # but scriptlet failures do not fail the transaction
            if self._keyring_needs_populate():
                self._populate_keyring()

    def _populate_keyring(self) -> bool:
        """
        Import and trust keys from all installed keyrings.
        """
        print("Populating pacman keyring", flush=True)
        result = self.run_cmd(["pacman-key", "--populate"])
        if result.code != 0:
            self.log.warning(
                "Populating pacman keyring failed with code: %d", result.code
            )
            return False
        return True

    def _keyring_packages(self) -> Set[str]:
        """
        Return names of installed packages shipping a pacman keyring.
        """
        assert isinstance(self.package_manager, str)
        keyrings = sorted(glob.glob(os.path.join(self.KEYRINGS_DIR, "*.gpg")))
        if not keyrings:
            return set()
        result = self.run_cmd(
            [self.package_manager, "-Qqo", *keyrings], realtime=False
        )
        return set(result.out.split())

    def _upgradable_packages(self) -> Set[str]:
        """
        Return names of installed packages with a newer version available
        in the (already synced) package databases.
        """
        assert isinstance(self.package_manager, str)
        # exit code is 1 when there is nothing to upgrade
        result = self.run_cmd([self.package_manager, "-Qqu"], realtime=False)
        return {line.split()[0] for line in result.out.splitlines() if line}

    def _gpg(self, *args: str) -> ProcessResult:
        return self.run_cmd(
            [
                "gpg",
                "--homedir",
                self.GNUPG_HOME,
                "--batch",
                "--no-permission-warning",
                "--no-auto-check-trustdb",
                "--with-colons",
                *args,
            ],
            realtime=False,
        )

    @staticmethod
    def _primary_fingerprints(colons: str) -> Set[str]:
        """
        Extract primary key fingerprints from gpg --with-colons output.
        """
        fingerprints = set()
        after_pub = False
        for line in colons.splitlines():
            fields = line.split(":")
            if fields[0] == "pub":
                after_pub = True
            elif fields[0] == "fpr" and after_pub:
                if len(fields) > 9 and fields[9]:
                    fingerprints.add(fields[9].upper())
                after_pub = False
        return fingerprints

    def _keyring_needs_populate(self) -> bool:
        """
        Check if some key from installed keyrings is missing from the
        pacman keyring, which means the last populate did not succeed.
        """
        keyrings = sorted(glob.glob(os.path.join(self.KEYRINGS_DIR, "*.gpg")))
        if not keyrings:
            return False
        wanted: Set[str] = set()
        for keyring in keyrings:
            result = self._gpg("--show-keys", keyring)
            if result.code != 0:
                self.log.warning("Cannot read keys from %s", keyring)
                return False
            wanted |= self._primary_fingerprints(result.out)
        result = self._gpg("--list-keys")
        if result.code != 0:
            # no usable keyring at all, populate will not help without init
            self.log.warning("Cannot list keys in the pacman keyring")
            return False
        missing = wanted - self._primary_fingerprints(result.out)
        if missing:
            self.log.info(
                "%d keys from installed keyrings are missing in the pacman "
                "keyring",
                len(missing),
            )
        return bool(missing)

    def _private_keys_dir_is_ramfs(self) -> bool:
        """
        Check that the pacman secret keys directory is a ramfs mount.

        Not tmpfs: its content can be swapped out, see /etc/fstab.
        """
        fstype = None
        try:
            with open(self.MOUNTS_FILE, encoding="utf-8") as mounts:
                for line in mounts:
                    fields = line.split()
                    if len(fields) >= 3 and fields[1] == self.PRIVATE_KEYS_DIR:
                        # the last mount on a path is the visible one
                        fstype = fields[2]
        except OSError:
            return False
        return fstype == "ramfs"

    def _init_master_key(self) -> bool:
        """
        Make sure a pacman master key exists, without persisting it.
        """
        if not self._private_keys_dir_is_ramfs():
            self.log.warning(
                "%s is not a ramfs mount, not generating pacman master key",
                self.PRIVATE_KEYS_DIR,
            )
            return False
        print("Initializing volatile pacman master key", flush=True)
        # does nothing if a secret key is already available
        result = self.run_cmd(["pacman-key", "--init"])
        if result.code != 0:
            self.log.warning(
                "Initializing pacman keyring failed with code: %d", result.code
            )
            return False
        return True

    def clean(self) -> int:
        """
        Clean cache files of package manager.
        Should return 0 on success or EXIT.ERR_VM_CLEANUP otherwise.
        """
        cmd = [self.package_manager, "--noconfirm", "-Sc"]
        result = self.run_cmd(cmd, realtime=False)
        return_code = EXIT.ERR_VM_CLEANUP if result.code != 0 else 0
        return return_code
