#!/usr/bin/env python3
from __future__ import annotations

import os
import time
import socket
import subprocess
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "10"))
FAILOVER_AFTER = int(os.getenv("FAILOVER_AFTER", "60"))
FAILBACK_AFTER = int(os.getenv("FAILBACK_AFTER", "600"))

ROLE = os.getenv("ROLE", "").strip().lower()
PRIMARY_HOST = os.getenv("PRIMARY_HOST", "").strip()
HEALTH_PORT = int(os.getenv("HEALTH_PORT", "49317"))

ACTIVE_FILE = "/tmp/presence_active"
MAPPING_TIME_ZONE = ZoneInfo("Europe/Berlin")
MAPPING_COMMAND = ["python", "presence_sync.py"]


def log(msg: str) -> None:
    print(f"[watcher] {msg}", flush=True)


def tcp_check(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def is_active() -> bool:
    return os.path.exists(ACTIVE_FILE)


def mark_active(active: bool) -> None:
    if active:
        with open(ACTIVE_FILE, "w") as f:
            f.write("active\n")
    else:
        try:
            os.remove(ACTIVE_FILE)
        except FileNotFoundError:
            pass


def next_mapping_refresh(now: float) -> float:
    local_now = datetime.fromtimestamp(now, MAPPING_TIME_ZONE)
    midnight_slot = local_now.replace(hour=0, minute=45, second=0, microsecond=0)
    noon_slot = midnight_slot.replace(hour=12)
    if local_now < midnight_slot:
        return midnight_slot.timestamp()
    if local_now < noon_slot:
        return noon_slot.timestamp()
    return (midnight_slot + timedelta(days=1)).timestamp()


class ManagedProcs:
    def __init__(self) -> None:
        self.health: Optional[subprocess.Popen] = None
        self.presence: Optional[subprocess.Popen] = None
        self.mapping: Optional[subprocess.Popen] = None
        self.next_mapping_at: Optional[float] = None

    def start_health(self, env: dict) -> None:
        if self.health and self.health.poll() is None:
            return
        log("starting health.py")
        self.health = subprocess.Popen(["python", "health.py"], env=env)

    def start_presence(self, env: dict) -> None:
        # refresh mappings once before starting the sync loop
        log("running presence_sync.py")
        subprocess.run(MAPPING_COMMAND, check=False, env=env)
        self.next_mapping_at = next_mapping_refresh(time.time())

        if self.presence and self.presence.poll() is None:
            return
        log("starting presence.py")
        self.presence = subprocess.Popen(["python", "presence.py"], env=env)

    def refresh_mapping_if_due(self, env: dict) -> None:
        if self.mapping is not None:
            exit_code = self.mapping.poll()
            if exit_code is not None:
                log(f"scheduled presence_sync.py finished with exit code {exit_code}")
                self.mapping = None

        now = time.time()
        if self.mapping is not None or self.next_mapping_at is None or now < self.next_mapping_at:
            return

        self.next_mapping_at = next_mapping_refresh(now)
        log("running scheduled presence_sync.py")
        try:
            self.mapping = subprocess.Popen(MAPPING_COMMAND, env=env)
        except OSError as error:
            log(f"failed to start scheduled presence_sync.py: {error}")

    def stop_all(self) -> None:
        for name, p in [
            ("presence_sync.py", self.mapping),
            ("presence.py", self.presence),
            ("health.py", self.health),
        ]:
            if not p or p.poll() is not None:
                continue
            log(f"stopping {name}")
            try:
                p.terminate()
                p.wait(timeout=10)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        self.presence = None
        self.health = None
        self.mapping = None
        self.next_mapping_at = None


def active_env() -> dict:
    # When a backup takes over, child processes must behave like primary.
    env = os.environ.copy()
    env["ROLE"] = "primary"
    return env


def main() -> None:
    log(f"ROLE={ROLE}")

    procs = ManagedProcs()

    # Primary: always active
    if ROLE == "primary":
        env = active_env()
        procs.start_health(env)
        procs.start_presence(env)
        while True:
            procs.refresh_mapping_if_due(env)
            time.sleep(CHECK_INTERVAL)

    # Backup: needs a primary to check
    if not PRIMARY_HOST:
        log("ERROR: PRIMARY_HOST not set (backup mode)")
        while True:
            time.sleep(60)

    down_since: Optional[float] = None
    up_since: Optional[float] = None
    env = active_env()

    while True:
        alive = tcp_check(PRIMARY_HOST, HEALTH_PORT)
        now = time.time()

        if alive:
            down_since = None
            up_since = up_since or now

            if is_active() and (now - up_since) >= FAILBACK_AFTER:
                log("primary stable again → failback to standby")
                procs.stop_all()
                mark_active(False)

        else:
            up_since = None
            down_since = down_since or now

            if (not is_active()) and (now - down_since) >= FAILOVER_AFTER:
                log("primary down → taking over")
                procs.start_health(env)
                procs.start_presence(env)
                mark_active(True)

        if is_active():
            procs.refresh_mapping_if_due(env)

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
