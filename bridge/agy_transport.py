"""Bounded ACP pipes and ownership of one POSIX subprocess group."""

import asyncio
import os
import select
import signal
import subprocess
import sys
from contextlib import suppress

from .domain import Fault

CHUNK_BYTES = 64 * 1024
EXIT_POLL = 0.2
TERM_GRACE = 0.25
REAP_TIMEOUT = 1.0


class FrameError(ValueError):
    pass


class CleanupError(Fault):
    def __init__(self, error):
        self.transport_error = type(error).__name__
        self.rpc_method = "session/close"
        super().__init__("agy_cleanup", "核对本机 ACP 进程组已停止后再释放写入占用")


async def ready(fd, *, writing=False):
    loop = asyncio.get_running_loop()
    add, remove = (
        (loop.add_writer, loop.remove_writer)
        if writing
        else (loop.add_reader, loop.remove_reader)
    )
    waiter = loop.create_future()

    def wake():
        if not waiter.done():
            waiter.set_result(None)

    add(fd, wake)
    try:
        await waiter
    finally:
        remove(fd)


class AcpTransport:
    def __init__(self, command, cwd):
        # Popen does not install an asyncio child watcher. Keep the leader PID
        # reserved until the last group signal, even if the leader exits first.
        self.child = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            bufsize=0,
        )
        self.exit_events = None
        self.exited = False
        self.stdout_eof = False

    def setup(self):
        os.set_blocking(self.child.stdin.fileno(), False)
        os.set_blocking(self.child.stdout.fileno(), False)
        if not hasattr(os, "waitid") and hasattr(select, "kqueue"):
            watch = select.kqueue()
            try:
                event = select.kevent(
                    self.child.pid,
                    filter=select.KQ_FILTER_PROC,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                    fflags=select.KQ_NOTE_EXIT,
                )
                watch.control([event], 0, 0)
            except OSError:
                watch.close()
            else:
                self.exit_events = watch

    def leader_exited(self):
        if not self.exited:
            try:
                if self.exit_events is not None:
                    self.exited = bool(self.exit_events.control([], 1, 0))
                    if not self.exited:
                        os.getpgid(self.child.pid)
                elif hasattr(os, "waitid"):
                    self.exited = (
                        os.waitid(
                            os.P_PID,
                            self.child.pid,
                            os.WEXITED | os.WNOHANG | os.WNOWAIT,
                        )
                        is not None
                    )
                else:
                    os.getpgid(self.child.pid)
            except (ChildProcessError, ProcessLookupError):
                self.exited = True
        return self.exited

    async def read_chunk(self, *, watch_exit=True):
        fd = self.child.stdout.fileno()
        while not self.stdout_eof:
            try:
                chunk = os.read(fd, CHUNK_BYTES)
            except BlockingIOError:
                if watch_exit:
                    try:
                        await asyncio.wait_for(ready(fd), EXIT_POLL)
                    except TimeoutError:
                        if self.leader_exited():
                            return b""
                else:
                    await ready(fd)
            else:
                self.stdout_eof = not chunk
                return chunk
        return b""

    async def frames(self, limit):
        frame = bytearray()
        while chunk := await self.read_chunk():
            start = 0
            while start < len(chunk):
                end = chunk.find(b"\n", start)
                stop = len(chunk) if end < 0 else end
                if len(frame) + stop - start > limit:
                    raise FrameError("frame_too_large")
                frame.extend(chunk[start:stop])
                if end < 0:
                    break
                yield frame
                frame = bytearray()
                start = end + 1
            await asyncio.sleep(0)
        if frame:
            raise FrameError("truncated_frame")

    async def write(self, packet):
        fd = self.child.stdin.fileno()
        remaining = memoryview(packet)
        while remaining:
            try:
                written = os.write(fd, remaining)
            except BlockingIOError:
                await ready(fd, writing=True)
            else:
                remaining = remaining[written:]

    def drain_available(self):
        # Used on Darwin when a sandbox reports EPERM for an already-empty
        # group. Confirmation still needs both a dead leader and actual EOF.
        fd = self.child.stdout.fileno()
        for _ in range(16):
            if self.stdout_eof:
                break
            try:
                self.stdout_eof = not os.read(fd, CHUNK_BYTES)
            except BlockingIOError:
                break
        return self.stdout_eof

    def signal_group(self, sig):
        if self.child.returncode is not None:
            return False
        try:
            os.killpg(self.child.pid, sig)
        except ProcessLookupError:
            return False
        except PermissionError:
            if (
                sys.platform == "darwin"
                and self.leader_exited()
                and self.drain_available()
            ):
                return False
            raise
        return True

    async def close(self):
        if self.child.stdout.closed:
            return
        try:
            self.child.stdin.close()
            if self.signal_group(signal.SIGTERM):
                await asyncio.sleep(TERM_GRACE)
                self.signal_group(signal.SIGKILL)
            async with asyncio.timeout(REAP_TIMEOUT):
                while await self.read_chunk(watch_exit=False):
                    await asyncio.sleep(0)
            await asyncio.to_thread(self.child.wait, timeout=REAP_TIMEOUT)
        except (OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
            # Try to reap the direct child even if group teardown could not be
            # verified. The caller will keep the write slot for inspection.
            with suppress(OSError, subprocess.TimeoutExpired):
                if self.child.returncode is None:
                    self.child.kill()
                await asyncio.to_thread(self.child.wait, timeout=REAP_TIMEOUT)
            raise CleanupError(exc) from None
        finally:
            self.child.stdout.close()
            if self.exit_events is not None:
                self.exit_events.close()
