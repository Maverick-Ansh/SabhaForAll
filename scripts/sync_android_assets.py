#!/usr/bin/env python3
"""Sync shared Sabha frontend modules into the Sabha Pocket Android APK assets folder."""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
OUT = ROOT / "android" / "app" / "src" / "main" / "assets" / "www" / "shared"

FILES = [
    ("js/dom.js", "dom.js"),
    ("js/md.js", "md.js"),
    ("js/format.js", "format.js"),
    ("js/constellation.js", "constellation.js"),
    ("css/tokens.css", "tokens.css"),
]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for src_rel, dst_name in FILES:
        src = WEB / src_rel
        dst = OUT / dst_name
        if not src.is_file():
            raise FileNotFoundError(f"Missing source asset: {src}")
        shutil.copy2(src, dst)
        print(f"synced {src_rel} -> {dst.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
