"""A GUI-built parent does not prevent Windows from giving its child a new console."""
import ast
from pathlib import Path

import pytest


@pytest.mark.parametrize("module", ["app/runtime", "daemon/main", "daemon/mg_monitor",
                                    "daemon/virtual_camera_detector", "daemon/face_engine", "daemon/mg_status"])
def test_background_process_launches_explicitly_suppress_console(module):
    source = Path(__file__).resolve().parents[2] / (module + ".py")
    calls = [n for n in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"
             and n.func.attr in {"run", "Popen", "check_output", "call"}]
    assert calls
    for call in calls:
        flags = next((kw.value for kw in call.keywords if kw.arg == "creationflags"), None)
        assert flags and "CREATE_NO_WINDOW" in ast.unparse(flags), f"{module}:{call.lineno}"
