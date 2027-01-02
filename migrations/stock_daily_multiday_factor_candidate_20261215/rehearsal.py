"""Rehearse isolated factor snapshots without opening any configured database."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile

if __package__:
    from . import candidate
else:
    import candidate


@dataclass(frozen=True)
class Snapshot:
    pin: str
    basis: str
    target: str
    rows: tuple[tuple[str, str, str, str, str], ...]


def digest(rows):
    h = sha256()
    for row in rows:
        h.update(("|".join(row) + "\n").encode("ascii"))
    return h.hexdigest()


def prepare(path: Path, expected_pin: str) -> Snapshot:
    """Accept only a fully screened, explicitly selected local candidate."""
    if sha256(path.read_bytes()).hexdigest() != expected_pin:
        raise ValueError("unexpected manifest hash")
    report = candidate.evaluate(path)
    if report["manifest_sha256"] != expected_pin:
        raise ValueError("manifest changed during validation")
    if report["validator_sha256"] != report["executed_validator_sha256"]:
        raise ValueError("validator differs from the manifest")
    if report["edge_screen_result"] != "all_observed_edges_compatible":
        raise ValueError(report["edge_screen_result"])
    manifest, _ = candidate._read_pinned(path.parent, path.name, expected_pin)
    rows = []
    for index, member in enumerate(manifest["edges"]):
        edge, _ = candidate._read_pinned(path.parent, member["file"], member["sha256"])
        for row in edge["rows"]:
            if row["status"] == "not_listed":
                continue
            key = row["market"], row["code"]
            # Store edge context only. A reference edge is not a status for either date.
            if index == 0 and row["status"] != "listing_anchor":
                rows.append((edge["from"], *key, str(Fraction(row["previous_factor"])), "opening"))
            rows.append((edge["to"], *key, str(Fraction(row["current_factor"])), row["status"]))
    expected = (len(manifest["sessions"]) * report["security_count"]
                - report["not_listed_security_edges"] - report["listing_anchor_edges"])
    if len(rows) != expected:
        raise ValueError("incomplete listed window")
    return Snapshot(expected_pin, manifest["basis_id"], manifest["target_date"], tuple(sorted(rows)))


@contextmanager
def private_database():
    """Fresh PostgreSQL cluster, private Unix socket, no TCP or user DSN."""
    import psycopg

    pg = Path("/usr/lib/postgresql/18/bin")
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}
    if any(name.startswith("PG") for name in os.environ):
        raise RuntimeError("run with a clean PostgreSQL environment")
    with tempfile.TemporaryDirectory(prefix="mh41-", dir="/tmp") as root:
        data = Path(root) / "data"
        subprocess.run([pg / "initdb", "-D", data, "-U", "rehearsal", "--auth-local=trust",
                        "--auth-host=reject", "--no-locale", "-E", "UTF8"], env=env,
                       stdout=subprocess.DEVNULL, check=True)
        ctl = [pg / "pg_ctl", "-D", data, "-w"]
        subprocess.run([*ctl, "-l", Path(root) / "log", "-o", f"-h '' -k {root} -p 57421", "start"],
                       env=env, stdout=subprocess.DEVNULL, check=True)
        try:
            with psycopg.connect(host=root, port=57421, dbname="postgres", user="rehearsal",
                                 autocommit=True) as db:
                if db.execute("SHOW listen_addresses").fetchone() != ("",) or (
                        db.execute("SHOW data_directory").fetchone() != (str(data),)):
                    raise RuntimeError("unexpected rehearsal cluster")
                db.execute("""
                    CREATE TEMP TABLE versions (
                        pin text PRIMARY KEY, basis text NOT NULL, target text NOT NULL,
                        row_count integer NOT NULL, content_digest text NOT NULL
                    );
                    CREATE TEMP TABLE factors (
                        pin text REFERENCES pg_temp.versions, day text, market text CHECK (market IN ('SHSE','SZSE')),
                        code text, factor text NOT NULL, incoming text NOT NULL,
                        PRIMARY KEY (pin, day, market, code)
                    )
                """)
                yield db
        finally:
            subprocess.run([*ctl, "-m", "fast", "stop"], env=env, stdout=subprocess.DEVNULL, check=True)


def read_version(db, version):
    metadata = db.execute("SELECT basis,target,row_count,content_digest FROM pg_temp.versions WHERE pin=%s",
                          (version.pin,)).fetchone()
    if metadata != (version.basis, version.target, len(version.rows), digest(version.rows)):
        raise ValueError("missing or inconsistent version metadata")
    rows = db.execute("""
        SELECT day,market,code,factor,incoming FROM pg_temp.factors
        WHERE pin=%s ORDER BY day,market,code
    """, (version.pin,)).fetchall()
    if tuple(rows) != version.rows:
        raise ValueError("version readback differs from its pinned inputs")
    return metadata[-1]


def stage(db, version):
    with db.transaction():
        inserted = db.execute("""
            INSERT INTO pg_temp.versions VALUES (%s,%s,%s,%s,%s)
            ON CONFLICT (pin) DO NOTHING RETURNING pin
        """, (version.pin, version.basis, version.target, len(version.rows), digest(version.rows))).fetchone()
        if inserted:
            with db.cursor().copy("COPY pg_temp.factors (pin,day,market,code,factor,incoming) FROM STDIN") as copy:
                for row in version.rows:
                    copy.write_row((version.pin, *row))
        read_version(db, version)
        return len(version.rows) if inserted else 0


def rehearse(versions):
    if len(versions) < 2 or len({v.pin for v in versions}) != len(versions):
        raise ValueError("at least two distinct pinned versions are required")
    results = []
    with private_database() as db:
        for version in versions:
            written = stage(db, version)
            if written != len(version.rows) or stage(db, version) != 0:
                raise ValueError("non-idempotent import")
        for version in reversed(versions):
            results.append({"manifest_sha256": version.pin, "basis": version.basis,
                            "rows": len(version.rows), "sha256": read_version(db, version)})
        pg_version = db.execute("SHOW server_version_num").fetchone()[0]
    return {"versions": results, "postgres": pg_version, "source_admission": False,
            "production_write": False, "publication": False, "temporary_cluster": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", nargs=2, action="append", required=True, metavar=("MANIFEST", "SHA256"))
    args = parser.parse_args()
    print(json.dumps(rehearse([prepare(Path(path), pin) for path, pin in args.version]), indent=2))
