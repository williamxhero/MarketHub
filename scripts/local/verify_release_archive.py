"""Bind a prepared deployment archive to the candidate built from pinned Git inputs."""

import argparse
import ast
from hashlib import sha256
import json
import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath
import runpy
import tarfile
import zlib


ALLOWED_PAX_HEADERS = {"path", "mtime", "atime", "ctime"}
BLOCK = tarfile.BLOCKSIZE
MAX_EXTENSION = 1024 * 1024
CATALOG_CONTROLLER = "MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py"


def archive_inventory(path: Path) -> dict[str, tuple[bytes, int, str]]:
    with tarfile.open(path, "r:gz") as archive:
        return inventory_members(archive)


def _check_extension(archive: tarfile.TarFile, member: tarfile.TarInfo, raw: bytes) -> None:
    # tarfile folds chains of GNU/PAX overrides into one logical member. GNU tar
    # can resolve the same chain differently, so allow exactly one local header.
    header = tarfile.TarInfo.frombuf(raw[:BLOCK], archive.encoding, archive.errors)
    padded = header.size + (-header.size % BLOCK)
    if (header.type not in {tarfile.GNUTYPE_LONGNAME, tarfile.XHDTYPE}
            or not 0 < header.size <= MAX_EXTENSION or len(raw) != BLOCK + padded):
        raise ValueError(f"ambiguous archive extension for {member.name!r}")
    data = raw[BLOCK:]
    if any(data[header.size:]):
        raise ValueError("invalid archive extension padding")
    data = data[:header.size]
    if header.type == tarfile.GNUTYPE_LONGNAME:
        if not data.endswith(b"\0") or b"\0" in data[:-1]:
            raise ValueError("invalid GNU long name")
        return

    # A dict of parsed PAX fields would hide repeated path overrides.
    seen = set()
    pos = 0
    while pos < len(data):
        space = data.find(b" ", pos, pos + 9)
        if space < 0 or not data[pos:space].isdigit():
            raise ValueError("invalid PAX record length")
        end = pos + int(data[pos:space])
        if end <= space + 2 or end > len(data) or data[end - 1] != 10:
            raise ValueError("invalid PAX record")
        key, sep, value = data[space + 1:end - 1].partition(b"=")
        if not sep or key in seen or b"\0" in value or key.decode("ascii") not in ALLOWED_PAX_HEADERS:
            raise ValueError("ambiguous or unsupported PAX field")
        if key == b"path":
            # tarfile strips trailing slashes even from files. GNU tar treats
            # such a path as a directory, changing the member type.
            path = value.decode("utf-8")
            if path != member.name and not (member.isdir() and path == member.name + "/"):
                raise ValueError(f"ambiguous PAX path: {path!r}")
        seen.add(key)
        pos = end


def _gzip_chunks(source):
    # Unlike gzip.GzipFile, zlib's gzip wrapper verifies FHCRC and reserved
    # flags. GNU gzip stops at padding, so only adjacent streams may follow.
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks = iter(lambda: source.read(64 * 1024), b"")
    for chunk in chunks:
        while chunk:
            if decoder is None:
                if chunk.startswith(b"\0"):
                    if chunk.strip(b"\0") or any(rest.strip(b"\0") for rest in chunks):
                        raise ValueError("nonzero data after gzip padding")
                    return
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            yield decoder.decompress(chunk, 1024 * 1024)
            if decoder.eof:
                chunk = decoder.unused_data
                decoder = None
            else:
                chunk = decoder.unconsumed_tail
    if decoder is not None:
        raise ValueError("truncated gzip stream")


def _check_stream(archive: tarfile.TarFile, end: int) -> None:
    # Recheck the same compressed handle in one forward pass, preserving the
    # gzip reader's position for subsequent pinned member and dependency reads.
    source = archive.fileobj.fileobj
    saved = source.tell()
    members = iter(archive.getmembers())
    member = next(members, None)
    pos = 0
    data = bytearray()
    try:
        source.seek(0)
        for chunk in _gzip_chunks(source):
            data.extend(chunk)
            stop = pos + len(data)
            while member is not None and member.offset_data <= stop:
                start = member.offset_data - BLOCK - pos
                if member.offset < pos + start:
                    _check_extension(archive, member, bytes(data[member.offset - pos:start]))
                # GNU and old tar headers do not define a POSIX path prefix.
                if data[start + 257:start + 265] != tarfile.POSIX_MAGIC and any(data[start + 345:start + 500]):
                    raise ValueError(f"ambiguous tar path prefix for {member.name!r}")
                member = next(members, None)
            if stop > end and data[max(0, end - pos):].strip(b"\0"):
                raise ValueError("invalid data after tar end markers")
            # Discard file contents, retaining at most one incomplete header.
            keep_from = min(stop, member.offset) if member is not None else stop
            del data[:keep_from - pos]
            pos = keep_from
        if member is not None or pos % BLOCK or pos < end + 2 * BLOCK:
            raise ValueError("missing or incomplete tar end markers")
    finally:
        source.seek(saved)


def inventory_members(archive: tarfile.TarFile) -> dict[str, tuple[bytes, int, str]]:
    try:
        return _inventory_members(archive)
    except zlib.error as exc:
        raise ValueError("invalid compressed archive stream") from exc


def _inventory_members(archive: tarfile.TarFile) -> dict[str, tuple[bytes, int, str]]:
    inventory: dict[str, tuple[bytes, int, str]] = {}
    folded = set()
    offset = 0
    for member in archive:
        if member.offset != offset or member.size < 0 or (member.isdir() and member.size):
            raise ValueError(f"invalid physical archive member at offset {offset}")
        if not BLOCK <= member.offset_data - offset <= MAX_EXTENSION + 2 * BLOCK:
            raise ValueError(f"invalid archive header span at offset {offset}")
        offset = member.offset_data + member.size + (-member.size % BLOCK)
        name = member.name
        case_key = name.casefold()
        if (
            any(part in {"", ".", ".."} or part.rstrip(" .") != part for part in name.split("/"))
            or "\\" in name or ":" in name
            or case_key in folded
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
        folded.add(case_key)
        inventory[name] = (kind, member.mode, digest)
    _check_stream(archive, offset)
    files = {name.casefold() for name, (kind, _, _) in inventory.items() if kind == tarfile.REGTYPE}
    for name in inventory:
        if any(parent.as_posix().casefold() in files for parent in PurePosixPath(name).parents):
            raise ValueError(f"archive path has a file as an ancestor: {name!r}")
    return inventory


def _archive_file(archive: tarfile.TarFile, name: str) -> bytes:
    member = archive.getmember(name)
    if not member.isfile():
        raise ValueError(f"stock backfill dependency is not a regular file: {name}")
    with archive.extractfile(member) as stream:
        return stream.read()


def _module_body(archive: tarfile.TarFile, name: str) -> list[ast.stmt]:
    source = _archive_file(archive, name)
    compile(source, name, "exec", dont_inherit=True)
    return ast.parse(source, filename=name).body


def _unique_manifest_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate object keys in the a_stock_data package manifest")
    return values


def _has_capture_maintenance_lock(archive: tarfile.TarFile) -> bool:
    name = "QuoteMux/src/quotemux/store/capture.py"
    definitions = {node.name: node for node in _module_body(archive, name)
                   if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    factory = definitions.get("reserve_capture_locks_for_maintenance")
    error = definitions.get("CaptureMaintenanceBusy")
    if not isinstance(factory, ast.FunctionDef) or not isinstance(error, ast.ClassDef):
        return False
    # Inspect archived definitions only. Entering the real context would take live database locks.
    args = factory.args
    return (
        len(args.posonlyargs) + len(args.args) == len(args.defaults)
        and all(default is not None for default in args.kw_defaults)
        and any(isinstance(base, ast.Name) and base.id in {"Exception", "RuntimeError"} for base in error.bases)
    )


def _has_price_band_handler(archive: tarfile.TarFile) -> bool:
    package = "QuoteMux_Packages/packages/a_stock_data"
    manifest_path = f"{package}/quotemux_package.json"
    if manifest_path not in archive.getnames():
        return False
    manifest = json.loads(_archive_file(archive, manifest_path), object_pairs_hook=_unique_manifest_keys)
    if not isinstance(manifest, dict):
        raise ValueError("a_stock_data package manifest must be an object")
    capabilities, handlers = manifest.get("capabilities"), manifest.get("handler_targets")
    if not isinstance(capabilities, list) or not isinstance(handlers, dict):
        raise ValueError("a_stock_data package manifest requires capabilities and handler_targets")
    if any(not isinstance(entry, dict) for entry in capabilities):
        raise ValueError("a_stock_data capability must be an object")
    price_bands = [entry for entry in capabilities if entry.get("capability_id") == "stocks.indicators.price_band_snapshot"]
    if not price_bands:
        return False
    if len(price_bands) != 1:
        raise ValueError("duplicate a_stock_data price-band capability")
    handler = price_bands[0].get("handler_name")
    target = handlers.get(handler) if isinstance(handler, str) else None
    if not isinstance(target, str):
        raise ValueError("invalid a_stock_data price-band handler target")
    module, _, attribute = target.partition(":")
    namespace = module.split(".")
    if namespace[:2] != ["quotemux_packages", "a_stock_data"] or not all(
        part.isidentifier() for part in [*namespace[2:], attribute]
    ):
        raise ValueError("invalid a_stock_data price-band handler target")
    module_path = f"{package}/{'/'.join(namespace[2:])}.py" if namespace[2:] else f"{package}/__init__.py"
    return any(isinstance(node, ast.FunctionDef) and node.name == attribute for node in _module_body(archive, module_path))


def _has_required_stock_backfill_module(
    archive: tarfile.TarFile, module: str, required: set[str],
) -> bool:
    root = "MarketHub/scripts/maintenance"
    controller = f"{root}/run_stock_backfill_pair.py"
    if controller not in archive.getnames():
        return True
    required_by_controller = any(
        isinstance(node, ast.ImportFrom) and node.module == module
        for statement in _module_body(archive, controller)
        for node in ast.walk(statement)
    )
    if not required_by_controller:
        return True
    member = f"{root}/{module}.py"
    if member not in archive.getnames():
        return False
    functions = {node.name for node in _module_body(archive, member) if isinstance(node, ast.FunctionDef)}
    return required <= functions


def _check_bash_syntax(path: str, source: bytes) -> None:
    # Windows' system bash.exe launches WSL. Use the local Git for Windows
    # parser instead, without sourcing startup files or executing the script.
    if os.name == "nt":
        git = shutil.which("git.exe")
        parser = Path(git).resolve().parents[1] / "bin/bash.exe" if git else None
    else:
        parser = shutil.which("bash")
    if not parser or b"\0" in source:
        raise ValueError(f"cannot check Bash syntax: {path}")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    try:
        result = subprocess.run(
            [parser, "--noprofile", "--norc", "-n"], input=source, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot check Bash syntax: {path}") from exc
    if result.returncode:
        raise ValueError(f"invalid Bash syntax: {path}")


def _check_backfill_scripts(archive: tarfile.TarFile) -> None:
    root = "MarketHub/scripts/maintenance"
    installer = "MarketHub/install_markethub.py"
    names = set(archive.getnames())
    scripts = None
    if installer in names:
        # Inspect the static install plan without importing any archived code.
        for node in _module_body(archive, installer):
            if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not any(isinstance(t, ast.Name) and t.id == "BACKFILL_SCRIPTS" for t in targets):
                continue
            if scripts is not None or isinstance(node, ast.AugAssign) or not isinstance(node.value, (ast.Tuple, ast.List)):
                raise ValueError("expected one literal BACKFILL_SCRIPTS declaration")
            scripts = set()
            for item in node.value.elts:
                if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                    raise ValueError("invalid BACKFILL_SCRIPTS entry")
                name = item.value
                if not name or name in scripts or name in {".", ".."} or "/" in name or "\\" in name:
                    raise ValueError(f"invalid backfill script name: {name!r}")
                scripts.add(name)
                path = f"{root}/{name}"
                if path not in names or not (source := _archive_file(archive, path)).strip():
                    raise ValueError(f"missing or empty backfill script: {path}")
                if name.endswith(".py"):
                    compile(source, path, "exec", dont_inherit=True)
                elif name.endswith(".sh"):
                    _check_bash_syntax(path, source)
            if not scripts:
                raise ValueError("empty BACKFILL_SCRIPTS declaration")

    approval = f"{root}/backfill_source_approval.py"
    if approval not in names:
        return
    required = any(
        (isinstance(node, ast.Import) and any(alias.name == "backfill_phields" for alias in node.names))
        or (isinstance(node, ast.ImportFrom) and node.module == "backfill_phields")
        for statement in _module_body(archive, approval)
        for node in ast.walk(statement)
    )
    if required:
        bridge = f"{root}/backfill_phields.py"
        if scripts is None or not {"backfill_source_approval.py", "backfill_phields.py"} <= scripts:
            raise ValueError("BACKFILL_SCRIPTS omits the phields approval dependency")
        if bridge not in names or not any(
            isinstance(node, ast.FunctionDef) and node.name == "replay" for node in _module_body(archive, bridge)
        ):
            raise ValueError("missing backfill_phields.replay")


def check_stock_backfill_dependencies(archive: tarfile.TarFile) -> None:
    """Check that required stock-backfill definitions are present in an open archive."""
    _check_backfill_scripts(archive)
    missing = []
    if not _has_capture_maintenance_lock(archive):
        missing.append("QuoteMux capture maintenance lock")
    if not _has_price_band_handler(archive):
        missing.append("a_stock_data price-band snapshot handler")
    if not _has_required_stock_backfill_module(
        archive, "backfill_source_approval",
        {"includes_approved_day", "review_source_approval", "require_approved_stock_scope"},
    ):
        missing.append("MarketHub dated stock backfill source approval")
    if not _has_required_stock_backfill_module(
        archive, "atomic_stock_finance", {"apply_approved_finance", "read_current_finance_review"},
    ):
        missing.append("MarketHub atomic dated stock finance writer")
    if missing:
        raise ValueError(f"stock backfill dependencies missing: {', '.join(missing)}")


def require_stock_backfill_dependencies(path: Path) -> None:
    with tarfile.open(path, "r:gz") as archive:
        inventory_members(archive)
        check_stock_backfill_dependencies(archive)


def require_catalog_release_inputs(
    archive_path: Path,
    controller_path: Path,
    bundle_path: Path,
    market_hub_commit: str,
    quote_mux_commit: str,
    quote_mux_packages_commit: str,
) -> None:
    controller_bytes = controller_path.read_bytes()
    with tarfile.open(archive_path, "r:gz") as archive:
        inventory_members(archive)
        if _archive_file(archive, CATALOG_CONTROLLER) != controller_bytes:
            raise ValueError("stock catalog controller differs from the pinned Git input")
        check_stock_backfill_dependencies(archive)

    controller = runpy.run_path(str(controller_path))
    try:
        bundle = controller["_load_bundle"](bundle_path)
        captured = bundle.get("release_inputs")
        if not isinstance(captured, dict) or set(captured) != controller["RELEASE_INPUT_KEYS"]:
            raise ValueError("authority bundle release inputs are missing or malformed")
        controller["_validate_release_inputs"](
            argparse.Namespace(
                action="preflight",
                release_inputs=bundle_path.with_name("release-inputs.json"),
                expected_market_hub_commit=market_hub_commit,
                expected_quote_mux_commit=quote_mux_commit,
                expected_quote_mux_packages_commit=quote_mux_packages_commit,
            ),
            expected_release_inputs=captured,
        )
    except controller["NoGo"] as exc:
        raise ValueError(exc.reason) from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("prepared", type=Path, nargs="?")
    parser.add_argument("--check-stock-backfill-dependencies", action="store_true")
    parser.add_argument("--check-stock-catalog-release", nargs=5, metavar=(
        "CONTROLLER", "BUNDLE", "MARKETHUB_COMMIT", "QUOTEMUX_COMMIT", "PACKAGES_COMMIT",
    ))
    args = parser.parse_args()
    if args.check_stock_backfill_dependencies and args.check_stock_catalog_release:
        parser.error("choose one release check")
    single_archive = args.check_stock_backfill_dependencies or args.check_stock_catalog_release
    if single_archive and args.prepared is not None:
        parser.error("supply one archive when checking stock backfill dependencies")
    if not single_archive and args.prepared is None:
        parser.error("supply both the reference and prepared archives")
    try:
        if args.check_stock_catalog_release:
            controller, bundle, *commits = args.check_stock_catalog_release
            require_catalog_release_inputs(args.reference, Path(controller), Path(bundle), *commits)
            return
        if args.check_stock_backfill_dependencies:
            require_stock_backfill_dependencies(args.reference)
            return
        reference = archive_inventory(args.reference)
        prepared = archive_inventory(args.prepared)
        for name in sorted(reference.keys() | prepared.keys()):
            if reference.get(name) != prepared.get(name):
                raise ValueError(f"archive member differs from the three pinned Git inputs: {name!r}")
    except (OSError, EOFError, KeyError, ValueError, SyntaxError, tarfile.TarError, zlib.error) as exc:
        parser.exit(1, f"Prepared release archive rejected: {exc}\n")


if __name__ == "__main__":
    main()
