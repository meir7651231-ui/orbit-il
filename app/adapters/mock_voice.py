"""MockVoice: returns call results from a script table.

Script: {phone: [ {"answered": bool, "digits": str|None}, ... ]}. Each call to a
number consumes the next entry; the last entry repeats. Numbers that are not in the
script answer and press 1. Scripts can be set in code (set_script) or loaded from
var/mock_voice_script.json. Every call is recorded in .calls and var/voice_calls.jsonl.
"""
from __future__ import annotations

from app.adapters import _state
from app.adapters.base import CallResult
from app.core.timeutil import utcnow

SCRIPT_FILE = "mock_voice_script.json"
CALLS_FILE = "voice_calls.jsonl"


class MockVoice:
    def __init__(self) -> None:
        self.script: dict[str, list[dict]] = {}
        self.default = {"answered": True, "digits": "1"}
        self.calls: list[dict] = []
        self._position: dict[str, int] = {}
        file_script = _state.load(SCRIPT_FILE, None)
        if isinstance(file_script, dict):
            self.set_script(file_script)

    def set_script(self, script: dict[str, list[dict] | dict], default: dict | None = None) -> None:
        self.script = {phone: (steps if isinstance(steps, list) else [steps]) for phone, steps in script.items()}
        self._position = {}
        if default is not None:
            self.default = default

    def call_and_collect(self, to: str, audio_key: str, timeout_sec: int) -> CallResult:
        steps = self.script.get(to)
        if steps:
            index = min(self._position.get(to, 0), len(steps) - 1)
            self._position[to] = self._position.get(to, 0) + 1
            step = steps[index]
        else:
            step = self.default
        answered = bool(step.get("answered", False))
        result = CallResult(answered=answered, digits=step.get("digits") if answered else None)
        record = {"to": to, "audio_key": audio_key, "timeout_sec": timeout_sec, "at": utcnow().isoformat(),
                  "answered": result.answered, "digits": result.digits}
        self.calls.append(record)
        _state.append_jsonl(CALLS_FILE, record)
        return result
