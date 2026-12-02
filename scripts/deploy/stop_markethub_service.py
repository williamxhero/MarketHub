"""Stop a systemd service without signalling its workers or forcing a kill."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory


STOP_SETTINGS = {
    "KillMode": "mixed",
    "KillSignal": "15",
    "SendSIGHUP": "no",
    "SendSIGKILL": "no",
    "TimeoutStopFailureMode": "terminate",
}
STOP_DROPIN = """[Service]
KillMode=mixed
KillSignal=SIGTERM
SendSIGHUP=no
SendSIGKILL=no
TimeoutStopFailureMode=terminate
"""
PROPERTIES = (
    "LoadState", "ActiveState", "SubState", "Result", "MainPID", "ControlPID",
    "ControlGroup", "Job", "InvocationID", "ExecStop", "ExecStopPost", *STOP_SETTINGS,
)


class StopRefused(RuntimeError):
    pass


def run_command(*args: str) -> str:
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()


def require_empty_cgroup(group: str) -> None:
    if not group:
        return
    root = Path("/sys/fs/cgroup")
    path = PurePosixPath(group)
    if not root.joinpath("cgroup.controllers").is_file() or path.root != "/":
        raise StopRefused("systemd cgroup v2 path could not be verified")
    if str(path) != group or len(path.parts) < 2 or ".." in path.parts:
        raise StopRefused("invalid systemd cgroup path")
    directory = root.joinpath(*path.parts[1:])
    try:
        events = (directory / "cgroup.events").read_text(encoding="ascii")
    except FileNotFoundError:
        try:
            directory.stat()
        except FileNotFoundError:
            return  # systemd removed the empty cgroup
        raise StopRefused("systemd cgroup exists but cannot be inspected") from None
    populated = [line.split() for line in events.splitlines() if line.startswith("populated ")]
    if populated != [["populated", "0"]]:
        raise StopRefused("service cgroup is still populated or its state is unknown")


class ServiceStop:
    def __init__(
        self,
        unit: str,
        *,
        manager: tuple[str, ...] = ("sudo", "-n", "systemctl"),
        filesystem: tuple[str, ...] = ("sudo", "-n"),
        runtime_units: Path = Path("/run/systemd/system"),
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*\.service", unit):
            raise StopRefused("invalid systemd service unit")
        self.unit = unit
        self.manager = manager
        self.filesystem = filesystem
        self.dropin = runtime_units / f"{unit}.d" / "99-markethub-deploy-graceful-stop.conf"

    def _state(self) -> dict[str, str]:
        args = tuple(f"--property={name}" for name in PROPERTIES)
        output = run_command(*self.manager, "show", "--all", *args, "--", self.unit)
        lines = output.splitlines()
        state = dict(line.split("=", 1) for line in lines)
        required = set(PROPERTIES) - {"ExecStop", "ExecStopPost"}
        if len(state) != len(lines) or not required.issubset(state) or state["LoadState"] != "loaded":
            raise StopRefused("missing systemd service state")
        if state["Job"] not in ("", "0 /") or state["ControlPID"] != "0":
            raise StopRefused("service already has a pending systemd job or control process")
        return state

    @staticmethod
    def _require_stopped(state: dict[str, str], group: str, *, after_stop: bool) -> None:
        if state["MainPID"] != "0":
            raise StopRefused("systemd still reports a service main process")
        terminal = state["ActiveState"], state["SubState"]
        if terminal != ("inactive", "dead"):
            if after_stop or terminal != ("failed", "failed") or state["Result"] != "exit-code":
                raise StopRefused(f"service did not stop cleanly: {terminal[0]}/{terminal[1]}, result={state['Result']}")
        if state["Result"] == "timeout" or (after_stop and state["Result"] != "success"):
            raise StopRefused(f"service stop result is {state['Result']}")
        if group and state["ControlGroup"] not in ("", group):
            raise StopRefused("service cgroup changed while stopping")
        require_empty_cgroup(state["ControlGroup"] or group)

    def _publish_dropin(self, payload: Path) -> tuple[int, int]:
        run_command(*self.filesystem, "mkdir", "-p", "--", str(self.dropin.parent))
        temporary = run_command(*self.filesystem, "mktemp", str(self.dropin.parent / ".graceful-stop.XXXXXX"))
        try:
            run_command(*self.filesystem, "install", "-m", "0644", "--", str(payload), temporary)
            stat = Path(temporary).lstat()
            # Publish without replacing a previous deployment's or operator's override.
            run_command(*self.filesystem, "ln", "-T", "--", temporary, str(self.dropin))
            return stat.st_dev, stat.st_ino
        finally:
            run_command(*self.filesystem, "rm", "-f", "--", temporary)

    def _remove_dropin(self, identity: tuple[int, int]) -> None:
        stat = self.dropin.lstat()
        if (stat.st_dev, stat.st_ino) != identity:
            raise StopRefused("temporary stop override changed ownership")
        run_command(*self.filesystem, "rm", "--", str(self.dropin))
        run_command(*self.manager, "daemon-reload")

    def stop(self) -> None:
        original = self._state()
        if original["ActiveState"] in ("inactive", "failed"):
            self._require_stopped(original, "", after_stop=False)
            return
        if (
            original["ActiveState"] != "active" or original["SubState"] != "running"
            or not re.fullmatch(r"[1-9][0-9]*", original["MainPID"])
            or not re.fullmatch(r"[0-9a-f]{32}", original["InvocationID"])
            or original["InvocationID"] == "0" * 32 or not original["ControlGroup"]
        ):
            raise StopRefused("service is not in a stable running state")

        dropin = None
        stop_requested = False
        stopped = False
        try:
            if any(original[name] != value for name, value in STOP_SETTINGS.items()):
                with TemporaryDirectory(prefix="markethub-graceful-stop.") as directory:
                    payload = Path(directory) / "override.conf"
                    payload.write_text(STOP_DROPIN, encoding="ascii")
                    dropin = self._publish_dropin(payload)
                run_command(*self.manager, "daemon-reload")
            ready = self._state()
            keys = ("ActiveState", "SubState", "MainPID", "InvocationID", "ControlGroup")
            if any(ready[name] != original[name] for name in keys):
                raise StopRefused("service identity changed before stop")
            if any(ready[name] != value for name, value in STOP_SETTINGS.items()):
                raise StopRefused("effective systemd settings do not guarantee an unforced stop")
            if ready.get("ExecStop") or ready.get("ExecStopPost"):
                raise StopRefused("custom systemd stop commands prevent verification of graceful shutdown")

            stop_requested = True
            run_command(*self.manager, "stop", "--", self.unit)
            self._require_stopped(self._state(), original["ControlGroup"], after_stop=True)
            stopped = True
        finally:
            if dropin is not None and (stopped or not stop_requested):
                self._remove_dropin(dropin)
            elif dropin is not None:
                print(f"retaining protective runtime stop override: {self.dropin}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit")
    args = parser.parse_args()
    try:
        ServiceStop(args.unit).stop()
    except (OSError, ValueError, StopRefused, subprocess.CalledProcessError) as error:
        print(f"MarketHub graceful stop refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
