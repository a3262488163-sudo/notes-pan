"""Hybrid Logical Clock (HLC).

Format: "<wall_ms>:<counter>:<device_id>"
Ordering key: (wall_ms, counter, device_id, seq)
"""
import threading
import time


def parse_hlc(hlc: str):
    wall_s, counter_s, dev = hlc.split(":", 2)
    return int(wall_s), int(counter_s), dev


def hlc_key(hlc: str):
    wall, counter, _ = parse_hlc(hlc)
    return wall, counter


class HLC:
    def __init__(self, dev: str, wall: int = 0, counter: int = 0):
        self.dev = dev
        self.wall = wall
        self.counter = counter
        self._lock = threading.Lock()

    def now(self) -> str:
        with self._lock:
            t = int(time.time() * 1000)
            if t > self.wall:
                self.wall, self.counter = t, 0
            else:
                self.counter += 1
            return f"{self.wall}:{self.counter}:{self.dev}"

    def observe(self, hlc_str: str) -> None:
        wall, counter, _ = parse_hlc(hlc_str)
        with self._lock:
            if wall > self.wall:
                self.wall, self.counter = wall, counter
            elif wall == self.wall and counter > self.counter:
                self.counter = counter
