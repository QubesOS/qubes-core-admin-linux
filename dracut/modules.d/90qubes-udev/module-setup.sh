#!/bin/bash --
check () { :; }
install () {
    inst /usr/lib/udev/rules.d/00-qubes-ignore-devices.rules
    inst /usr/lib/udev/rules.d/12-qubes-ignore-lvm-devices.rules
    inst /usr/lib/udev/rules.d/99z-qubes-mark-ready.rules
    # limit LVM in the initramfs to dom0's own PVs
    if [[ $hostonly ]]; then
        inst_multiple -H -o /etc/lvm/devices/system.devices
    else
        inst_hook cmdline 30 "$moddir/qubes-lvm-devices.sh"
    fi
}
