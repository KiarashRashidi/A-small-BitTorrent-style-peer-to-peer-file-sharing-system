"""Simple file logger with the header/body format requested by the project."""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path


class EventLogger:
    def __init__(self, path: str | Path, component: str):
        self.path = Path(path)
        self.component = component
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if not self.path.exists() or self.path.stat().st_size == 0:
            created = datetime.now().astimezone().isoformat(timespec="seconds")
            self.path.write_text(
                f"Component: {component}\n"
                f"File name: {self.path.name}\n"
                f"Creation Date/Time: {created}\n"
                f"Last Modified Date/Time: {created}\n"
                f"{'=' * 78}\n"
                f"Event Type | Date/Time | Description\n"
                f"{'-' * 78}\n",
                encoding="utf-8",
            )

    def event(self, event_type: str, description: str) -> None:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        line = f"{event_type} | {now} | {description}\n"
        with self._lock:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(line)
            try:
                raw = self.path.read_text(encoding="utf-8")
                marker = "Last Modified Date/Time:"
                start = raw.find(marker)
                end = raw.find("\n", start)
                if start >= 0 and end >= 0:
                    raw = raw[:start] + f"{marker} {now}" + raw[end:]
                    self.path.write_text(raw, encoding="utf-8")
            except OSError:
                pass

