import pytest
import mobile.contactimport as mod

CASES = [
    ("cid_number_normalize", (1,)),
    ("cid_paged_read", (1,)),
    ("cid_resume_dedupe", (1,)),
    ("cid_permission_range", (1,)),
    ("cid_merge_similar", (1,)),
    ("cid_rollback", (1,)),
    ("load_contactimport", (1,)),
    ("build_contactimport", (1,)),
    ("render_contactimport", (1,)),
    ("validate_contactimport", (1,)),
    ("metrics_contactimport", (1,)),
    ("audit_contactimport", (1,)),
    ("fallback_contactimport", (1,)),
    ("determinism_contactimport", (1,)),
    ("replay_contactimport", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
