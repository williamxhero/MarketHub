"""Switch the Linux API interpreter under the installer's cutover locks.

The venv itself never moves. Its generated console scripts use absolute paths.
An exchange saves the old directory or symlink without a gap at .venv. The
saved identities also let EXIT recover after interruption on either side of
the syscall, without guessing which release owns the live entry.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import tempfile


def identity(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino]


def prepare(runtime: Path) -> Path:
    live = runtime / ".venv"
    old = identity(live)
    if old is not None and not live.is_dir():
        raise RuntimeError(f"invalid API environment: {live}")
    stage = Path(tempfile.mkdtemp(prefix=".api-venv.", dir=runtime))
    candidate = stage / "candidate"
    candidate.mkdir()
    saved = stage / "previous"
    saved.symlink_to(candidate)
    with (stage / "state.json").open("x", encoding="utf-8") as handle:
        json.dump({"old": old, "link": identity(saved), "candidate": identity(candidate)}, handle)
    # The service and the migration user need traversal, never write access
    # to the switch journal. Only the candidate can change ownership.
    stage.chmod(0o711)
    candidate.chmod(0o755)
    return candidate


def rename(source: Path, target: Path, *, exchange: bool) -> None:
    # Linux renameat2. Fail closed on a filesystem without atomic exchange.
    libc = ctypes.CDLL(None, use_errno=True)
    at_fdcwd, noreplace, swap = -100, 1, 2
    if libc.renameat2(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target),
                      swap if exchange else noreplace) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(target))


def switch(action: str, runtime: Path, candidate: Path) -> None:
    live = runtime / ".venv"
    stage = candidate.parent
    if (candidate.name != "candidate" or stage.parent != runtime
            or not stage.name.startswith(".api-venv.") or candidate.resolve(strict=True) != candidate):
        raise RuntimeError("unexpected API candidate path")
    saved = stage / "previous"
    state = json.loads((stage / "state.json").read_text(encoding="utf-8"))
    if identity(candidate) != state["candidate"]:
        raise RuntimeError("API candidate directory changed")
    before = (state["old"], state["link"])
    after = (state["link"], state["old"])

    def active() -> bool:
        pair = identity(live), identity(saved)
        if pair not in (before, after):
            raise RuntimeError("API environment changed outside this deployment")
        link = live if pair == after else saved
        if not link.is_symlink() or os.readlink(link) != str(candidate):
            raise RuntimeError("API environment link changed")
        return pair == after

    if action == "activate":
        if not (candidate / "bin/python").is_file() or not os.access(candidate / "bin/python", os.X_OK):
            raise RuntimeError("missing API interpreter")
        if not active():
            rename(saved, live, exchange=state["old"] is not None)
    elif action == "restore" and active():
        rename(live, saved, exchange=state["old"] is not None)
    if active() != (action != "restore"):
        raise RuntimeError(f"API environment {action} verification failed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "activate", "verify", "restore"))
    parser.add_argument("runtime", type=Path)
    parser.add_argument("candidate", nargs="?", type=Path)
    args = parser.parse_args()
    runtime = args.runtime.resolve(strict=True)
    if args.action == "prepare":
        print(prepare(runtime))
    elif args.candidate is None:
        parser.error("candidate path is required")
    else:
        switch(args.action, runtime, args.candidate)


if __name__ == "__main__":
    main()
