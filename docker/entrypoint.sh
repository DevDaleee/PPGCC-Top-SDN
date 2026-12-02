#!/bin/bash
# Sobe o Open vSwitch (ovsdb-server + ovs-vswitchd) antes de qualquer comando.
#
# No Docker Desktop (kernel LinuxKit) o datapath do OVS é *embutido* no kernel
# (CONFIG_OPENVSWITCH=y), então o `ovs-ctl start` padrão falha ao tentar
# `modprobe openvswitch`. Por isso o ovsdb-server é iniciado pelo ovs-ctl e o
# ovs-vswitchd é iniciado manualmente.
set -e

if ! pgrep -x ovs-vswitchd >/dev/null; then
    /usr/share/openvswitch/scripts/ovs-ctl --no-ovs-vswitchd --system-id=random start >/dev/null 2>&1
    ovs-vswitchd unix:/var/run/openvswitch/db.sock \
        --pidfile --detach --log-file=/var/log/openvswitch/ovs-vswitchd.log -vconsole:off
fi

# Limpa restos de execuções anteriores do Mininet
mn -c >/dev/null 2>&1 || true
exec "$@"
