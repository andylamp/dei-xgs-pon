#!/bin/sh
# Run on the UniFi gateway. The ONT management network uses the physical SFP+ port.
set -eu

interface=eth9
address=192.168.11.2/24
destination=192.168.11.0/24

# A missing interface fails this pass. The timer will try again.
addresses=$(ip -o -4 addr show dev "${interface}")
present=$(printf '%s\n' "${addresses}" | awk -v wanted="${address}" '
    $3 == "inet" && $4 == wanted { print "yes"; exit }')
if [ "${present}" != yes ]; then
    ip addr add dev "${interface}" local "${address}"
    printf 'Added %s to %s\n' "${address}" "${interface}"
fi

# Keep the rule specification identical for the existence check and append.
set -- POSTROUTING -o "${interface}" -d "${destination}" -j SNAT --to-source "${address%/*}"
if check_message=$(iptables -w 5 -t nat -C "$@" 2>&1); then
    exit 0
else
    status=$?
fi
# A missing rule commonly returns 1 with a misleading diagnostic. An append
# failure below still reports the actual error and leaves the service failed.
if [ "${status}" -ne 1 ]; then
    printf 'SNAT check failed (exit %s): %s\n' "${status}" "${check_message}" >&2
    exit "${status}"
fi
iptables -w 5 -t nat -A "$@"
printf 'Added ONT management SNAT on %s for %s\n' "${interface}" "${destination}"
