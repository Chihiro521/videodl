"""Owned workspaces and collision-free publication of finished downloads."""

import errno
import os
import shutil
import tempfile
from pathlib import Path


def temporary_root():
    from .storage import data_dir
    root = data_dir() / "temp"
    root.mkdir(parents=True, exist_ok=True)
    return root


def unique_path(path):
    candidate, number = path, 1
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
        number += 1
    return candidate


def reserve_folder(root, title):
    number = 0
    while True:
        path = root / (title if not number else f"{title} ({number})")
        try:
            path.mkdir()
            return path
        except FileExistsError:
            number += 1


def _publish_on_volume(source, target):
    while True:
        candidate = unique_path(target)
        try:
            if os.name == "nt":
                os.rename(source, candidate)
            else:
                os.link(source, candidate)
                source.unlink()
            return candidate
        except FileExistsError:
            continue


def publish_file(source, target, report=lambda *a, **k: None):
    """Expose a finished file atomically, staging beside the target across volumes."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _publish_on_volume(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise
    with tempfile.TemporaryDirectory(prefix=".videodl-publish-", dir=target.parent) as scratch:
        report("scratch", path=scratch)
        temporary = Path(scratch) / target.name
        shutil.copyfile(source, temporary)
        finished = _publish_on_volume(temporary, target)
    source.unlink()
    return finished
