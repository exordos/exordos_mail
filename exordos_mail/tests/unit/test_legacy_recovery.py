# SPDX-License-Identifier: Apache-2.0
"""Exercise the actual shell state transitions with an isolated fake root."""

import subprocess
from pathlib import Path

import pytest

from exordos_mail import dataplane


@pytest.mark.parametrize("running", [False, True])
def test_cancel_upgrade(tmp_path: Path, running: bool) -> None:
    script = Path(dataplane.__file__).with_name("legacy_keys.sh").read_text()
    for prefix in ("/usr/", "/etc/", "/run/", "/persist"):
        script = script.replace(prefix, str(tmp_path) + prefix)
    script = script.replace("install -d -o root -g root", "install -d")
    harness = """
mountpoint() { return 0; }
mv() { test ! -f fail-move || return 1; command mv "$@"; }
systemctl() {
    case "$1" in
        is-active) test ! -f unavailable || return 1; test -f "$3" || return 3 ;;
        stop)
            touch stopped
            if test -x usr/sbin/exim4; then touch submission-open; fi
            rm -f -- "$2"
            if test -f late; then echo 1 >count; fi ;;
        start|restart|enable) touch unexpected-start; exit 99 ;;
        daemon-reload) return 0 ;;
        *) exit 99 ;;
    esac
}
"""
    for directory in ("run/lock", "usr/sbin", "persist"):
        (tmp_path / directory).mkdir(parents=True)
    binary = tmp_path / "usr/sbin/exim4"
    binary.write_text('#!/bin/sh\nif [ "$1" = -bpc ]; then cat count; fi\n')
    binary.chmod(0o755)
    service = tmp_path / "exim4.service"
    if running:
        service.touch()

    def run(*args: str, ok: bool = True) -> None:
        result = subprocess.run(
            ["bash", "-c", harness + script, "legacy-keys", *args],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert (result.returncode == 0) == ok, result.stderr

    count = tmp_path / "count"
    count.write_text("1")
    run("prepare-root", ok=False)
    assert binary.exists() and service.exists() == running
    count.write_text("0")
    holding = binary.parent / ".exordos-mail-upgrade"
    holding.touch()  # A non-directory forces install -d to fail.
    run("prepare-root", ok=False)
    assert binary.exists() and service.exists() == running
    assert not (tmp_path / "stopped").exists()
    assert not list(tmp_path.rglob("90-exordos-postfix-upgrade.conf"))
    holding.unlink()

    # Even if the rename fails, never stop with local submission available.
    fail_move = tmp_path / "fail-move"
    fail_move.touch()
    run("prepare-root", ok=False)
    assert binary.exists() and service.exists() == running
    assert not (tmp_path / "stopped").exists()
    fail_move.unlink()

    late = tmp_path / "late"
    late.touch()
    run("prepare-root", ok=False)
    assert not binary.exists() and not service.exists()
    assert not (tmp_path / "unexpected-start").exists()
    assert not (tmp_path / "submission-open").exists()
    late.unlink()
    run("prepare-root", ok=False)  # queue still not empty
    count.write_text("0")
    run("prepare-root")
    run("prepare-root")
    assert not binary.exists() and not service.exists()
    restore = ("unblock-root", "--replacement-cancelled")
    run("unblock-root", ok=False)
    for conflict in (
        "run/exordos-mail-upgrade-check",
        "postfix.service",
        "unavailable",
        "persist/mail/tx/postfix",
    ):
        path = tmp_path / conflict
        path.touch()
        run(*restore, ok=False)
        assert not binary.exists() and not service.exists()
        path.unlink()
    run(*restore)
    assert binary.exists() and not service.exists()
    assert not (tmp_path / "unexpected-start").exists()
    assert not list((tmp_path / "etc/systemd/system/exim4.service.d").iterdir())

    # Clean preparation after an explicit cancellation must work as well.
    service.touch()
    run("prepare-root")
    assert (
        not service.exists() and not binary.exists() and (holding / "exim4").is_file()
    )
    assert not (tmp_path / "submission-open").exists()
    assert not (tmp_path / "unexpected-start").exists()
