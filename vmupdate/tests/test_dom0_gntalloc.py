# coding=utf-8
#
# The Qubes OS Project, https://www.qubes-os.org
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
# along with this program; if not, see <https://www.gnu.org/licenses/>.

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[2]
MODPROBE_CONF = ROOT / "system-config" / "00-qubes-xen-gntalloc.conf"
UDEV_RULE = ROOT / "system-config" / "50-qubes-xen-gntalloc.rules"
SPEC_FILE = ROOT / "rpm_spec" / "core-dom0-linux.spec.in"
EXPECTED_LIMIT = 65536
QREXEC_CLIENT_PAGES = 33


def test_modprobe_raises_dom0_gntalloc_limit(tmp_path):
    assert MODPROBE_CONF.is_file(), f"missing {MODPROBE_CONF}"
    text = MODPROBE_CONF.read_text(encoding="utf-8")
    match = re.search(
        r"^\s*options\s+xen[_-]gntalloc\s+limit=(\d+)\s*$",
        text,
        re.MULTILINE,
    )
    assert match is not None, f"invalid modprobe config: {text!r}"
    limit = int(match.group(1))
    assert limit == EXPECTED_LIMIT
    assert limit // QREXEC_CLIENT_PAGES >= 1000

    modprobe = shutil.which("modprobe")
    if modprobe:
        conf_dir = tmp_path / "modprobe.d"
        conf_dir.mkdir()
        shutil.copy2(MODPROBE_CONF, conf_dir / MODPROBE_CONF.name)
        res = subprocess.run(
            [modprobe, "-C", str(conf_dir), "-c"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"options xen_gntalloc limit={EXPECTED_LIMIT}" in res.stdout


def test_modprobe_conf_sorts_before_admin_overrides():
    # kmod concatenates "options" lines from all modprobe.d files in file
    # name order and the kernel keeps the last value, so the shipped file
    # must sort before any administrator file in /etc/modprobe.d.
    for admin_name in ("gntalloc.conf", "local.conf", "xen.conf", "01-x.conf"):
        assert MODPROBE_CONF.name < admin_name


def test_udev_rule_raises_only_default_1024_limit():
    assert UDEV_RULE.is_file(), f"missing {UDEV_RULE}"
    rule_text = UDEV_RULE.read_text(encoding="utf-8")
    assert 'SUBSYSTEM=="module"' in rule_text
    assert 'KERNEL=="xen_gntalloc"' in rule_text
    assert 'ATTR{parameters/limit}=="1024"' in rule_text
    assert f'ATTR{{parameters/limit}}="{EXPECTED_LIMIT}"' in rule_text

    udevadm = shutil.which("udevadm")
    if udevadm:
        verify_help = subprocess.run(
            [udevadm, "verify", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        if verify_help.returncode == 0:
            subprocess.run(
                [udevadm, "verify", str(UDEV_RULE)],
                capture_output=True,
                text=True,
                check=True,
            )


def test_spec_installs_and_applies_gntalloc_limit(tmp_path):
    spec = SPEC_FILE.read_text(encoding="utf-8")
    assert "/usr/lib/modprobe.d/00-qubes-xen-gntalloc.conf" in spec
    assert "50-qubes-xen-gntalloc.rules" in spec

    match = re.search(
        r"(# Raise xen_gntalloc limit.*?fi\n)",
        spec,
        re.DOTALL,
    )
    assert match is not None, "missing xen_gntalloc %post snippet in spec"
    limit_file = tmp_path / "limit"
    caps_file = tmp_path / "capabilities"
    snippet = (
        match.group(1)
        .replace(
            "/sys/module/xen_gntalloc/parameters/limit",
            str(limit_file),
        )
        .replace("/proc/xen/capabilities", str(caps_file))
    )
    script = tmp_path / "post_snippet.sh"
    script.write_text(f"set -eu\n{snippet}", encoding="utf-8")
    subprocess.run(["sh", "-n", str(script)], check=True)

    # Outside dom0 (build host, chroot) the running kernel is left alone
    limit_file.write_text("1024\n", encoding="utf-8")
    subprocess.run(["sh", str(script)], check=True)
    assert limit_file.read_text(encoding="utf-8").strip() == "1024"
    caps_file.write_text("control_d\n", encoding="utf-8")

    # Default 1024 is raised immediately to 65536
    limit_file.write_text("1024\n", encoding="utf-8")
    subprocess.run(["sh", str(script)], check=True)
    assert limit_file.read_text(encoding="utf-8").strip() == str(EXPECTED_LIMIT)

    # Custom administrator override is preserved untouched
    limit_file.write_text("131072\n", encoding="utf-8")
    subprocess.run(["sh", str(script)], check=True)
    assert limit_file.read_text(encoding="utf-8").strip() == "131072"
