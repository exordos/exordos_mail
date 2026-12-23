# SPDX-License-Identifier: Apache-2.0
"""Shared preflight for the case-insensitive, colon-delimited SMTP login map."""

import re
from collections.abc import Iterable


def validate_logins(entries: Iterable[tuple[str, str]]) -> None:
    seen = set()
    for username, verifier in entries:
        if not re.fullmatch(r"[!-~]+", username) or any(c in username for c in ":@"):
            raise ValueError(f"Invalid SMTP login {username!r}")
        login = username.lower()
        if login in seen:
            raise ValueError(f"Duplicate SMTP login after normalization: {login}")
        seen.add(login)
        if verifier.startswith("{") and "}" in verifier:
            verifier = verifier.partition("}")[2]
        if not re.fullmatch(r"[^:\s\x00]+", verifier):
            raise ValueError(f"Invalid password verifier for SMTP login {username!r}")
