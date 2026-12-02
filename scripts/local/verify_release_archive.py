"""Bind a prepared deployment archive to the candidate built from pinned Git inputs."""

import argparse
from hashlib import sha256
from pathlib import Path
import tarfile


ALLOWED_PAX_HEADERS = {"path", "mtime", "atime", "ctime"}


def archive_inventory(path: Path) -> dict[str, tuple[bytes, int, str]]:
    inventory: dict[str, tuple[bytes, int, str]] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            name = member.name
            if (
                any(part in {"", ".", ".."} for part in name.split("/"))
                or "\\" in name
                or name in inventory
            ):
                raise ValueError(f"invalid or duplicate archive path: {name!r}")
            if member.pax_headers.keys() - ALLOWED_PAX_HEADERS:
                raise ValueError(f"unsupported metadata for archive member: {name!r}")
            if member.type == tarfile.DIRTYPE:
                kind, digest = tarfile.DIRTYPE, ""
            elif member.type in {tarfile.REGTYPE, tarfile.AREGTYPE} and not member.issparse():
                kind = tarfile.REGTYPE
                content_hash = sha256()
                stream = archive.extractfile(member)
                assert stream is not None
                with stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        content_hash.update(chunk)
                digest = content_hash.hexdigest()
            else:
                raise ValueError(f"unsupported archive member: {name!r}")
            inventory[name] = (kind, member.mode, digest)
    return inventory


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("prepared", type=Path)
    args = parser.parse_args()
    try:
        reference = archive_inventory(args.reference)
        prepared = archive_inventory(args.prepared)
        for name in sorted(reference.keys() | prepared.keys()):
            if reference.get(name) != prepared.get(name):
                raise ValueError(f"archive member differs from the three pinned Git inputs: {name!r}")
    except (OSError, EOFError, ValueError, tarfile.TarError) as exc:
        parser.exit(1, f"Prepared release archive rejected: {exc}\n")


if __name__ == "__main__":
    main()
