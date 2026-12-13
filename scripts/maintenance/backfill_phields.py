"""Recompute the pinned 2026-11-19 SH/SZ comparison. This grants no approval."""

from hashlib import sha256
from io import BufferedReader, BytesIO
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory


REVISION = "8f33c86921cffdff7b83255125709acc99908935"
ALGORITHM = "adjacent-active-order-board-thresholds-v1"
CALCULATION_SHA256 = "fbe5b19faf0ea5de91fb1ea118a36ab4ad1d0b1bfb6c6fa8f5ac835e3c3ae266"
_CALENDAR = "ticker_calendar.parquet"
OBJECTS = {
    "00-0.parquet": "afaa6e559ed7b87752e62e431d47ebead414b07afd59e60ea0d3bda5c001bace",
    "00-1.parquet": "589676b69288ebd376d723fbd5bde01254dab444f1b525bec9894d3817abcc66",
    "30-0.parquet": "4f81932770b07ab941fe489af90442ce3367becf0e699424648ed069a29eb1b4",
    "60-0.parquet": "429259f925f3b242c268bafd62a0f274b9b6d13f5f06047ba550a2ecf189c57c",
    "60-1.parquet": "d67f6f91ea5d7f54e5fd44717c0b958485e37519496c32e783bcb6968cebfa60",
    "68-0.parquet": "d567d26d396607b9a3fab65797273d3f40296616ed44561c482429c7aad47687",
    "ticker_calendar.parquet": "270b937a0071db50295b2ef0d644b232005d66a9e3996c30744d579890d78a4f"
}
SIZES = {
    OBJECTS["00-0.parquet"]: 266625606,
    OBJECTS["00-1.parquet"]: 40075046,
    OBJECTS["30-0.parquet"]: 223480688,
    OBJECTS["60-0.parquet"]: 269953569,
    OBJECTS["60-1.parquet"]: 60760704,
    OBJECTS["68-0.parquet"]: 94718601,
    OBJECTS[_CALENDAR]: 2782585,
}


class _Delivery:
    def __init__(self, data: bytes):
        self._data = data

    def open(self, mode: str) -> BufferedReader:
        if mode != "rb":
            raise ValueError("delivery is read-only")
        return BufferedReader(BytesIO(self._data))


def _stage(directory_fd: int, destination: Path, pin: str) -> None:
    remaining = SIZES[pin]
    digest = sha256()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(pin + ".raw", flags, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != remaining:
            raise ValueError("invalid Phields archive object")
        with destination.open("xb") as out:
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("truncated Phields archive object")
                digest.update(chunk)
                out.write(chunk)
                remaining -= len(chunk)
        if source.read(1) or digest.hexdigest() != pin:
            raise ValueError("Phields archive digest mismatch")


def _exact(actual, expected) -> bool:
    # In Python, False and 0.0 compare equal to the integer 0.
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _exact(actual[key], value) for key, value in expected.items()
        )
    return actual == expected


def replay(directory_fd: int, approved_objects: dict[str, int], delivery: bytes) -> None:
    """Require an exact fresh comparison of the approved archive and in-memory CSV."""
    if type(delivery) is not bytes or not delivery or not _exact(approved_objects, SIZES):
        raise ValueError("invalid Phields delivery or object manifest")
    try:
        from quotemux_packages.phields_l2_archive import review
    except ImportError as exc:
        raise ValueError("Phields archive provider unavailable") from exc

    with TemporaryDirectory(prefix="phields-") as tmp:
        directory = Path(tmp)
        for name, pin in OBJECTS.items():
            _stage(directory_fd, directory / name, pin)
        receipt = review(directory, directory / _CALENDAR, delivery=_Delivery(delivery))

    expected = {
        "format": "phields-l2-offline-comparison-v1",
        "source": "phields/a-share-l2-trades",
        "revision": REVISION,
        "algorithm": ALGORITHM,
        "calculation_sha256": CALCULATION_SHA256,
        "trade_date": "2026-11-19",
        "market_counts": {"SHSE": 2313, "SZSE": 2903},
        "stock_universe_sha256": "f46a35f56e840f2855a544fe9bd02db28215c5d7de6f4d190dbacf351f865cf3",
        "trades": 118340644,
        "runs": 66041834,
        "files_sha256": {k: v for k, v in OBJECTS.items() if k != _CALENDAR},
        "calendar_sha256": OBJECTS[_CALENDAR],
        "delivery_sha256": sha256(delivery).hexdigest(),
        "mismatches": {"main_inflow": 0, "main_outflow": 0, "net_inflow": 0, "active_buy_amount": 0},
        "production_admission": False,
        "source_approval": False,
    }
    if not _exact(receipt, expected):
        raise ValueError("Phields comparison failed")
