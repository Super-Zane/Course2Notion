"""Cooperative pause / cancel control shared by the GUI queue worker and pipelines.

The desktop app processes one queue item at a time.  A ``RunGate`` lets the UI
pause that item (including the FFmpeg child processes) and resume or cancel it
without restarting the whole application.  The CLI leaves the active gate as
``None`` so every helper is a no-op there.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import Optional, Set


class TaskCancelled(RuntimeError):
    """Raised inside a worker when the user deletes the active task."""


class RunGate:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._paused = False
        self._cancelled = False
        self._procs: Set[subprocess.Popen] = set()

    # -- state ---------------------------------------------------------
    @property
    def paused(self) -> bool:
        with self._cond:
            return self._paused

    @property
    def cancelled(self) -> bool:
        with self._cond:
            return self._cancelled

    def pause(self) -> None:
        with self._cond:
            if self._cancelled or self._paused:
                return
            self._paused = True
            procs = list(self._procs)
        for proc in procs:
            self._signal(proc, signal.SIGSTOP)

    def resume(self) -> None:
        with self._cond:
            if not self._paused:
                return
            self._paused = False
            procs = list(self._procs)
            self._cond.notify_all()
        for proc in procs:
            self._signal(proc, signal.SIGCONT)

    def cancel(self) -> None:
        with self._cond:
            self._cancelled = True
            self._paused = False
            procs = list(self._procs)
            self._cond.notify_all()
        for proc in procs:
            # A stopped process cannot handle SIGTERM until it is continued.
            self._signal(proc, signal.SIGCONT)
            self._signal(proc, signal.SIGTERM)

    def wait_if_paused(self) -> None:
        """Block while paused; raise TaskCancelled when the active job is deleted."""
        with self._cond:
            while self._paused and not self._cancelled:
                self._cond.wait(timeout=0.25)
            if self._cancelled:
                raise TaskCancelled("任务已取消")

    def sleep(self, seconds: float) -> None:
        """Sleep in short slices so pause/cancel requests are honoured quickly."""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            self.wait_if_paused()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.2, remaining))

    # -- FFmpeg child process control ---------------------------------
    def register_process(self, proc: subprocess.Popen) -> None:
        with self._cond:
            self._procs.add(proc)
            paused = self._paused
            cancelled = self._cancelled
        if cancelled:
            self._signal(proc, signal.SIGTERM)
            raise TaskCancelled("任务已取消")
        if paused:
            self._signal(proc, signal.SIGSTOP)

    def unregister_process(self, proc: subprocess.Popen) -> None:
        with self._cond:
            self._procs.discard(proc)

    def terminate_process(self, proc: subprocess.Popen) -> None:
        self._signal(proc, signal.SIGCONT)
        self._signal(proc, signal.SIGTERM)

    @staticmethod
    def _signal(proc: subprocess.Popen, sig: int) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except (ProcessLookupError, OSError):
                pass


_ACTIVE_GATE: Optional[RunGate] = None
_GATE_LOCK = threading.Lock()


def get_gate() -> Optional[RunGate]:
    with _GATE_LOCK:
        return _ACTIVE_GATE


def set_gate(gate: Optional[RunGate]) -> None:
    global _ACTIVE_GATE
    with _GATE_LOCK:
        _ACTIVE_GATE = gate


def wait_if_paused() -> None:
    gate = get_gate()
    if gate is not None:
        gate.wait_if_paused()


def interruptible_sleep(seconds: float) -> None:
    gate = get_gate()
    if gate is not None:
        gate.sleep(seconds)
    else:
        time.sleep(seconds)

