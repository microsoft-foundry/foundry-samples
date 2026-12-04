# Copyright (c) Microsoft. All rights reserved.

"""The README child-process pattern compiles and stops a hung child with terminate, wait, kill."""

import subprocess
from types import SimpleNamespace

from conftest import PROJECT_DIR

README = PROJECT_DIR.parents[1] / "README.md"
MARKER = "<!-- subprocess-snippet -->"


def load_snippet() -> str:
    after_marker = README.read_text(encoding="utf-8").split(MARKER, 1)[1]
    return after_marker.split("```python\n", 1)[1].split("```", 1)[0]


class FakeProcess:
    def __init__(self, command: list[str], cwd: str) -> None:
        self.command, self.cwd = command, cwd
        self.calls: list[str] = []

    def terminate(self) -> None:
        self.calls.append("terminate")

    def wait(self, timeout: float | None = None) -> None:
        self.calls.append("wait")
        if timeout is not None:
            raise subprocess.TimeoutExpired("child", timeout)

    def kill(self) -> None:
        self.calls.append("kill")


def test_readme_subprocess_snippet_stops_and_restarts_a_child():
    namespace: dict = {}
    exec(compile(load_snippet(), str(README), "exec"), namespace)
    namespace["subprocess"] = SimpleNamespace(Popen=FakeProcess, TimeoutExpired=subprocess.TimeoutExpired)

    namespace["start_child"](["worker"])
    child = namespace["child"]
    assert (child.command, child.cwd) == (["worker"], "/")

    namespace["stop_child"]()
    assert child.calls == ["terminate", "wait", "kill", "wait"]
    assert namespace["child"] is None
