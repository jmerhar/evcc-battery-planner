"""The container's health probe: ``python -m evcc_battery_planner.healthcheck``.

Healthy while the planner has written its status file within the last three planning intervals:
after every plan, and after every failed attempt, so a planner that keeps failing stays healthy
but reports the failure (the heartbeat is what alerts on it). The probe reads only the file, so a
slow evcc never makes the probe itself hang.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta

from evcc_battery_planner.controller import PLAN_SECONDS, STATUS_FILE
from evcc_battery_planner.settings import Settings


def main() -> int:
    """Exit 0 when the status file is recent enough, 1 otherwise."""
    settings = Settings()
    try:
        status = json.loads((settings.data_dir / STATUS_FILE).read_text(encoding="utf-8"))
        at = datetime.fromisoformat(status["at"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"unhealthy: no usable status file ({error})", file=sys.stderr)
        return 1
    age = datetime.now(UTC) - at
    if age > timedelta(seconds=3 * PLAN_SECONDS):
        print(f"unhealthy: last status {age} ago", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
