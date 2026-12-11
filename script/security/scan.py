"""Scan git-tracked files for accidentally committed secrets."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from loguru import logger

_PEM_PRIVATE_KEY: Final[re.Pattern[bytes]] = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----"
)
"""PEM private-key header, including RSA, EC, OPENSSH and encrypted variants."""

_PASSWORD_LINE: Final[re.Pattern[bytes]] = re.compile(rb"(?im)^[ \t]*pw[ \t]*:")
"""A ``pw:`` credential line at the start of a line."""

_HEX_PRIVATE_KEY: Final[re.Pattern[bytes]] = re.compile(
    rb"(?im)^[^\r\n]*\b(?:private[ _-]?key|secret[ _-]?key|signing[ _-]?key|dosai_pk|pk)\b"
    rb"[^\r\n]*?(?:0x)?[0-9a-f]{64}\b"
)
"""A 64-hex value on a line that names a private key, secret, or ``PK``."""

_RULES: Final[tuple[tuple[str, re.Pattern[bytes]], ...]] = (
    ("pem-private-key", _PEM_PRIVATE_KEY),
    ("password-line", _PASSWORD_LINE),
    ("hex-private-key", _HEX_PRIVATE_KEY),
)
"""Rule names paired with the byte patterns they detect."""


def _tracked_files(root: Path) -> list[Path]:
    """Return every file tracked by git under ``root``."""
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return [
        root / name.decode("utf-8", "surrogateescape")
        for name in result.stdout.split(b"\0")
        if name
    ]


def _scan_file(path: Path) -> list[str]:
    """Return the rule names that match ``path`` without retaining matches."""
    try:
        content = path.read_bytes()
    except OSError as exc:
        logger.warning("cannot read {}: {}", path, exc)
        return []
    return [name for name, pattern in _RULES if pattern.search(content) is not None]


def _scan(root: Path) -> list[tuple[Path, list[str]]]:
    """Scan every tracked file under ``root``."""
    findings: list[tuple[Path, list[str]]] = []
    for path in _tracked_files(root):
        rules = _scan_file(path)
        if rules:
            findings.append((path.relative_to(root), rules))
    return findings


def main(argv: Sequence[str]) -> None:
    """Scan tracked files and exit non-zero when a possible secret is found."""
    parser = argparse.ArgumentParser(
        prog="script.security.scan",
        description="Scan git-tracked files for committed secrets.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="repository root to scan (default: current directory)",
    )
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()
    try:
        findings = _scan(root)
    except subprocess.CalledProcessError as exc:
        logger.error("git ls-files failed in {} with exit status {}", root, exc.returncode)
        raise SystemExit(2) from None
    if not findings:
        logger.info("no secrets found in tracked files")
        return
    for path, rules in findings:
        logger.error("{}: {}", path, ", ".join(rules))
    logger.error("{} tracked file(s) contain possible secrets", len(findings))
    raise SystemExit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
