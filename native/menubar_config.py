"""Read only the local settings needed by the native menu bar."""

import json
import sys
import tomllib
from pathlib import Path


def load(path):
    with Path(path).expanduser().open("rb") as file:
        config = tomllib.load(file)
    state = config["state"]
    drive = config.get("drive_mirror_dir")
    port = int(config.get("port", 8376))
    if not isinstance(state, str) or not state or not 0 <= port <= 65535:
        raise ValueError("Invalid menu bar database path or port")
    if drive is not None and (not isinstance(drive, str) or not drive):
        raise ValueError("Invalid drive_mirror_dir")
    return {
        "database": str(Path(state).expanduser().absolute() / "state.sqlite"),
        "drive": str(Path(drive).expanduser().absolute()) if drive else None,
        "port": port,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(load(sys.argv[1])))
    except (OSError, KeyError, ValueError, TypeError, OverflowError) as exc:
        raise SystemExit(
            f"Menu bar config could not be read ({type(exc).__name__})"
        ) from exc
