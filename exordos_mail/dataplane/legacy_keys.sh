#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

copy_missing() {
    local source=$1 destination=$2 staged
    if [[ -e "$destination" ]]; then return; fi
    staged=$(mktemp "${destination}.XXXXXX")
    if ! install -m 0600 -- "$source" "$staged" || ! mv -T -- "$staged" "$destination"; then
        unlink "$staged"
        return 1
    fi
}

import_keys() {
    local source=$1 state=$2
    local key="$state/tls/tx.key" cert="$state/tls/tx.crt"
    local legacy_key="$source/exim.key" legacy_cert="$source/exim.crt"
    install -d -m 0755 "$state" "$state/tls"
    if [[ ! -e "$state/tx" ]]; then install -d -m 0751 "$state/tx"; fi
    (
        flock 9
        if [[ -s "$source/dkim/platform.private" && ! -e "$state/tx/platform.private" ]]; then
            openssl pkey -in "$source/dkim/platform.private" -passin pass: -noout
            copy_missing "$source/dkim/platform.private" "$state/tx/platform.private"
        fi
        if [[ -e "$key" && -e "$cert" ]]; then exit 0; fi
        if [[ ! -e "$legacy_key" && ! -e "$legacy_cert" ]]; then exit 0; fi
        local key_input="$legacy_key" cert_input="$legacy_cert" key_pub cert_pub
        if [[ -e "$key" ]]; then key_input="$key"; fi
        if [[ -e "$cert" ]]; then cert_input="$cert"; fi
        key_pub=$(openssl pkey -in "$key_input" -passin pass: -pubout)
        cert_pub=$(openssl x509 -in "$cert_input" -pubkey -noout)
        if [[ "$key_pub" != "$cert_pub" ]]; then
            printf 'Legacy TLS certificate does not match its private key\n' >&2
            return 1
        fi
        copy_missing "$key_input" "$key"
        copy_missing "$cert_input" "$cert"
    ) 9>"$state/.legacy-keys.lock"
}

no_active_exim() {
    local binary=$1 process
    for process in /proc/[0-9]*/exe; do
        if [[ "$process" -ef "$binary" ]]; then return 1; fi
    done
}

# Only an operator can confirm that Core withdrew the replacement and
# fenced any other root. This operation never starts a service.
unblock_root() {
    local service
    if [[ "${1:-}" != --replacement-cancelled ]] ||
        compgen -G '/run/exordos-mail-upgrade-*' >/dev/null ||
        [[ -e /persist/mail/tx/postfix ]]; then
        echo 'Withdraw the Core check and fence the replacement first' >&2
        return 1
    fi
    for service in "$unit" postfix.service exordos-mail-rx.service exordos-mail-tx.service; do
        if systemctl is-active --quiet "$service"; then
            echo "Refusing to unblock while $service is running" >&2
            return 1
        else
            case "$?" in
                3|4) ;;  # inactive or absent
                *) echo "Cannot confirm state of $service" >&2; return 1 ;;
            esac
        fi
    done
    # Only remove the exact guard written by prepare-root.
    [[ -f "$guard" ]] && cmp -s "$guard" <(printf '[Unit]\nConditionPathExists=!%s\n' "$guard") || return 1
    if [[ -e "$held_binary" ]]; then
        [[ ! -e "$binary" ]] || return 1
        mv -T -- "$held_binary" "$binary"
    fi
    [[ -x "$binary" ]] || return 1
    unlink "$guard"
    systemctl daemon-reload
}

manage_root() {
    local unit count guard binary held_binary
    local -a exim
    mountpoint -q /persist
    if [[ -f /usr/local/share/exordos-mail/postfix-tx.cf ]]; then
        [[ "$1" == prepare-root ]] || return 1
        return 0
    fi
    exec 8>/run/lock/exordos-mail-legacy-upgrade.lock
    flock 8
    if [[ -x /usr/sbin/exim4 || -x /usr/sbin/.exordos-mail-upgrade/exim4 ]]; then
        binary=/usr/sbin/exim4
        exim=("$binary")
        unit=exim4.service
    elif [[ -x /usr/local/lib/exordos-mail/exim4 || -x /usr/local/lib/exordos-mail/.exordos-mail-upgrade/exim4 ]]; then
        binary=/usr/local/lib/exordos-mail/exim4
        exim=("$binary" -C /etc/exordos-mail/exim.conf)
        unit=exordos-mail-tx.service
    else
        printf 'Cannot locate the old SMTP engine to verify its queue\n' >&2
        return 1
    fi

    held_binary="${binary%/*}/.exordos-mail-upgrade/exim4"
    guard="/etc/systemd/system/$unit.d/90-exordos-postfix-upgrade.conf"
    if [[ "$1" == unblock-root ]]; then
        unblock_root "${2:-}"
        return
    fi
    if [[ ! -e "$binary" ]]; then exim[0]=$held_binary; fi
    import_keys /etc/exim4 /persist/mail
    count=$("${exim[@]}" -bpc)
    if [[ "$count" != 0 ]]; then
        "${exim[@]}" -q
        printf 'Root replacement waits for %s messages in the Exim queue\n' "$count" >&2
        return 1
    fi
    # The hypervisor can restart the VM as soon as the agent reports readiness.
    sync -f /persist/mail
    # Prepare the private directory before changing the service or its guard.
    install -d -o root -g root -m 0700 "${held_binary%/*}"
    if [[ ! -e "$guard" ]]; then
        install -d -m 0755 "${guard%/*}"
        printf '[Unit]\nConditionPathExists=!%s\n' "$guard" >"$guard"
    fi
    systemctl daemon-reload
    # Block local sendmail before stopping the daemon, including on retries.
    if [[ "${exim[0]}" != "$held_binary" ]]; then
        [[ ! -e "$held_binary" ]] || return 1
        mv -T -- "$binary" "$held_binary"
        exim[0]=$held_binary
    fi
    if systemctl stop "$unit" && no_active_exim "$held_binary" &&
        count=$("${exim[@]}" -bpc) && [[ "$count" == 0 ]]; then
        return 0
    fi
    # Leave submission blocked even if the last queue check failed.
    # A platform retry can drain the queue with the held executable.
    echo 'Exim preparation failed after installing the upgrade guard' >&2
    return 1
}

case "${1:-}" in
    import) import_keys "$2" "$3" ;;
    prepare-root|unblock-root) manage_root "$@" ;;
    *) printf 'Usage: %s import SOURCE STATE | prepare-root | unblock-root --replacement-cancelled\n' "$0" >&2; exit 2 ;;
esac
