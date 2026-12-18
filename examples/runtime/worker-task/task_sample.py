"""Replay a fixed synthetic stream for bridge checks. No model or tool execution."""

import json
from pathlib import Path

from dios_sdk import WorkloadError, emit, work_input

ROOT = Path(__file__).resolve().parent


def main():
    try:
        payload = work_input()
    except WorkloadError:
        payload = None
    if payload != json.loads((ROOT / "task.json").read_bytes()):
        emit({"type": "error", "code": "RESULT_FORMAT_INVALID"})
        return 1
    for line in (ROOT / "task.jsonl").read_bytes().splitlines():
        emit(json.loads(line))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
