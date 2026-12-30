"""Isolated child process that performs one model resource download.

The Gateway starts this worker for every resource download so that a user
cancellation can terminate the whole download process tree immediately
(``taskkill /T /F`` on Windows), even while ``huggingface_hub`` or ``urllib``
is blocked reading from a socket.  Progress is streamed back to the parent as
JSON lines over stdout; diagnostics go to stderr.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import traceback


def _emit(message: dict, lock: threading.Lock) -> None:
    line = json.dumps(message, ensure_ascii=False)
    with lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read())
    except Exception:  # noqa: BLE001 - malformed request must fail with code 2
        traceback.print_exc()
        return 2

    gateway_root = Path(__file__).resolve().parents[2]
    if str(gateway_root) not in sys.path:
        sys.path.insert(0, str(gateway_root))

    from app.services.model_installer import (  # noqa: PLC0415 - worker bootstrap
        InstallProgress,
        ModelInstaller,
        ModelInstallError,
        ModelSourceConfig,
    )

    emit_lock = threading.Lock()
    installer = ModelInstaller(Path(payload["repo_root"]))
    source_config = payload.get("source_config")
    if isinstance(source_config, dict):
        installer._source_config = ModelSourceConfig.from_mapping(source_config)
    installer._hf_token = payload.get("hf_token")

    def emit_progress(event: InstallProgress) -> None:
        _emit(
            {
                "type": "progress",
                "event": {
                    "step": event.step,
                    "message": event.message,
                    "fraction": event.fraction,
                    "transferred_bytes": event.transferred_bytes,
                    "total_bytes": event.total_bytes,
                    "bytes_per_second": event.bytes_per_second,
                    "eta_seconds": event.eta_seconds,
                },
            },
            emit_lock,
        )

    try:
        installer._download_resource(payload["resource"], emit_progress)
    except ModelInstallError as exc:
        traceback.print_exc(file=sys.stderr)
        _emit({"type": "error", "message": str(exc) or type(exc).__name__}, emit_lock)
        return 1
    except BaseException as exc:  # noqa: BLE001 - report any failure to the parent
        traceback.print_exc(file=sys.stderr)
        _emit({"type": "error", "message": str(exc) or type(exc).__name__}, emit_lock)
        return 1
    _emit({"type": "done"}, emit_lock)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
