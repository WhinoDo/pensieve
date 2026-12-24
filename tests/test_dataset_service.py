"""approve() 的状态守卫：候选行的真实状态在覆盖前校验。"""
import pytest

from server.dataset_service import (
    APPROVABLE_CANDIDATE_STATUSES,
    CandidateApproveRejection,
    approve,
)


class _NeverTouched:
    """状态守卫应先于任何数据库读取生效。"""

    def __getattr__(self, name):
        raise AssertionError(f"状态守卫未拦住，数据库方法 {name} 被调用")


@pytest.mark.parametrize("status", ["rejected", "revoked", "superseded", "source_stale", "approved"])
def test_approve_rejects_non_approvable_status(status):
    with pytest.raises(CandidateApproveRejection) as exc:
        approve(_NeverTouched(), {"id": "c1", "status": status, "revision_id": "r1"})
    assert exc.value.status_code == 409
    assert exc.value.code == "state_conflict"


def test_approve_status_guard_precedes_db_access():
    with pytest.raises(CandidateApproveRejection) as exc:
        approve(_NeverTouched(), {"id": "c1", "status": "rejected", "revision_id": "r1"})
    assert exc.value.status_code == 409


def test_approvable_statuses_match_call_site_filter():
    """与 review.py 两个调用点的过滤集合保持一致。"""
    assert APPROVABLE_CANDIDATE_STATUSES == {"proposed", "needs_clarification", "ready_for_review"}
