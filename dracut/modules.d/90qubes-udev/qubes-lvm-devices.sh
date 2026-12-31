#!/bin/bash --

# A no-hostonly initramfs has no copy of dom0's LVM devices file, so LVM
# would activate a volume group from any disk. Let it use only the LUKS
# devices that the kernel command line names.

type getargs >/dev/null 2>&1 || . /lib/dracut-lib.sh

luks_devices=$(getargs rd.luks.name luks.name)
for luks_uuid in $(getargs rd.luks.uuid luks.uuid); do
    luks_uuid=${luks_uuid#luks-}
    luks_devices+=" $luks_uuid=luks-$luks_uuid"
done

if [ -n "$luks_devices" ]; then
    info "Limiting LVM to the LUKS devices named on the kernel command line."
    mkdir -p /etc/lvm/devices
    for luks_device in $luks_devices; do
        # <UUID>=<name>: once opened, the device has the device-mapper UUID
        # CRYPT-LUKS1-<UUID without dashes>-<name>, or CRYPT-LUKS2-...
        luks_uuid=${luks_device%%=*}
        luks_name=${luks_device#*=}
        echo "IDTYPE=crypt_uuid IDNAME=CRYPT-LUKS1-${luks_uuid//-/}-$luks_name"
        echo "IDTYPE=crypt_uuid IDNAME=CRYPT-LUKS2-${luks_uuid//-/}-$luks_name"
    done > /etc/lvm/devices/system.devices
fi
