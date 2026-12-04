"""MockWeather: the weather-warning provider of development and tests (package 10).
Returns the warnings a test or a script put there with set_warnings(); none by default."""
from __future__ import annotations

from app.adapters.base import WeatherWarningItem


class MockWeather:
    def __init__(self) -> None:
        self.warnings: list[WeatherWarningItem] = []
        self.fail: bool = False
        self.calls: int = 0

    def set_warnings(self, warnings: list[WeatherWarningItem]) -> None:
        self.warnings = list(warnings)

    def fetch_warnings(self) -> list[WeatherWarningItem]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("mock weather failure (scripted)")
        return list(self.warnings)
