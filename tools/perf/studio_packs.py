#!/usr/bin/env python3
"""Run scripts/build-web-bundle.py, skipping zip directory entries.

Roblox content zips store directories with backslash separators
(e.g. "\\abilities\\"). ZipInfo.is_dir() only checks for "/", so the upstream
script wrote those entries as empty files and then failed with FileExistsError
when extracting the files inside that directory. This wrapper skips
directory-only entries (name ending in "\\" or "/") and calls the upstream
main() unchanged.
"""
from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build-web-bundle.py"

spec = importlib.util.spec_from_file_location("build_web_bundle", SCRIPT)
bwb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bwb)

_orig_safe_extract = bwb._safe_extract_file


def _safe_extract(root, rel_name, data):
    if rel_name.endswith(("\\", "/")):
        return
    _orig_safe_extract(root, rel_name, data)


bwb._safe_extract_file = _safe_extract

if __name__ == "__main__":
    bwb.main()
