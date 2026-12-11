"""Foreground process group for one private backend, worker, and optional HTTP transport."""

import asyncio
import signal
import sys

from .auth import http_options


async def serve(config_path, settings, *, http=False):
    if http and settings.oauth:
        http_options(settings)
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    children = {}
    monitors = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, done.set)
    try:
        for name in ["backend", "worker", "http"] if http else ["backend", "worker"]:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "bridge.cli",
                "--config",
                str(config_path),
                name,
                stdin=asyncio.subprocess.DEVNULL,
            )
            children[name] = proc
            monitors.append(asyncio.create_task(proc.wait()))
        stop = asyncio.create_task(done.wait())
        monitors.append(stop)
        completed, _ = await asyncio.wait(monitors, return_when=asyncio.FIRST_COMPLETED)
        if stop not in completed:
            raise SystemExit(
                "A bridge component exited. See the component output above."
            )
    finally:
        for child in reversed(children.values()):
            if child.returncode is None:
                try:
                    child.terminate()
                except ProcessLookupError:
                    pass
        for name, child in children.items():
            try:
                # The ACP worker can have both a pending SQLite operation and
                # a bounded process-group teardown on SIGTERM.
                grace = 12 if name == "worker" and settings.agy else 5
                await asyncio.wait_for(child.wait(), grace)
            except TimeoutError:
                child.kill()
                await child.wait()
        for monitor in monitors:
            monitor.cancel()
        await asyncio.gather(*monitors, return_exceptions=True)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
