"""Publish user-visible execution stages for a conversation turn."""

from collections.abc import Callable, Mapping


ProgressReporter = Callable[[str], None]


def report_progress(state: Mapping[str, object], message: str):
    reporter = state.get("progress")
    if callable(reporter):
        reporter(message)
