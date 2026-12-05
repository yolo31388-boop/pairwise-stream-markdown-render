import pytest
import ai.streammd as mod

CASES = [
    ("smd_table_parse", (1,)),
    ("smd_code_tolerant", (1,)),
    ("smd_formula_fragment", (1,)),
    ("smd_scroll_lock", (1,)),
    ("smd_closing_marker", (1,)),
    ("smd_min_repaint", (1,)),
    ("load_streammd", (1,)),
    ("build_streammd", (1,)),
    ("render_streammd", (1,)),
    ("validate_streammd", (1,)),
    ("metrics_streammd", (1,)),
    ("audit_streammd", (1,)),
    ("fallback_streammd", (1,)),
    ("determinism_streammd", (1,)),
    ("replay_streammd", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
