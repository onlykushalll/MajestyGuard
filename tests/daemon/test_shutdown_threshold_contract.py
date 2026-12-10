"""Pin defaults and minimum clamps without importing camera or model code."""
import ast
from pathlib import Path


DAEMON = Path(__file__).resolve().parents[2] / "daemon"


def _assignments(filename):
    source = ast.parse((DAEMON / filename).read_text(encoding="utf-8"))
    return {node.targets[0].id: node.value for node in source.body
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}


def test_shutdown_work_does_not_change_identity_or_liveness_thresholds():
    values = _assignments("main.py")
    for key, contract in {
        "RECOGNITION_THRESHOLD": (0.78, 0.70, 1.0),
        "ACTIVE_RECOGNITION_THRESHOLD": (0.65, 0.55, 1.0),
        "LIVENESS_THRESHOLD": (0.70, 0.55, 1.0),
        "BURST_FAST_LIVENESS_THRESHOLD": (0.82, 0.70, 0.99),
    }.items():
        call = values[key]
        assert isinstance(call, ast.Call) and call.func.id == "_env_float"
        assert tuple(ast.literal_eval(arg) for arg in call.args) == ("MG_" + key, *contract)
    for filename, expected in [
        ("adaptive_templates.py", {"MATCH_MIN": 0.80, "MAX_BOOST": 0.08}),
        ("enrollment_gate.py", {"PER_TEMPLATE_MIN": 0.35, "FRACTION_MIN": 0.70}),
    ]:
        actual = _assignments(filename)
        assert {key: ast.literal_eval(actual[key]) for key in expected} == expected
