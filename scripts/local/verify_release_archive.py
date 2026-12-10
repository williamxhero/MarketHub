"""Bind a prepared deployment archive to the candidate built from pinned Git inputs."""

import argparse
import ast
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import runpy
import tarfile


ALLOWED_PAX_HEADERS = {"path", "mtime", "atime", "ctime"}
CATALOG_CONTROLLER = "MarketHub/migrations/stock_catalog_recovery_v1_20260910/release_migration.py"


def archive_inventory(path: Path) -> dict[str, tuple[bytes, int, str]]:
    with tarfile.open(path, "r:gz") as archive:
        return inventory_members(archive)


def inventory_members(archive: tarfile.TarFile) -> dict[str, tuple[bytes, int, str]]:
    inventory: dict[str, tuple[bytes, int, str]] = {}
    folded = set()
    for member in archive:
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


def check_stock_backfill_dependencies(archive: tarfile.TarFile) -> None:
    """Check that required stock-backfill definitions are present in an open archive."""
    missing = []
    if not _has_capture_maintenance_lock(archive):
        missing.append("QuoteMux capture maintenance lock")
    if not _has_price_band_handler(archive):
        missing.append("a_stock_data price-band snapshot handler")
    if missing:
        raise ValueError(f"stock backfill dependencies missing: {', '.join(missing)}")


def require_stock_backfill_dependencies(path: Path) -> None:
    with tarfile.open(path, "r:gz") as archive:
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
    except (OSError, EOFError, KeyError, ValueError, SyntaxError, tarfile.TarError) as exc:
        parser.exit(1, f"Prepared release archive rejected: {exc}\n")


if __name__ == "__main__":
    main()
