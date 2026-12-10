"""Execution evidence remains available for active assessments; terminal evidence expires."""

from datetime import timedelta

from sqlmodel import select

from lantai.core.time import utcnow
from lantai.models.tables import SkillCrystal, SkillShadowReport


def test_report_sweep_keeps_active_evidence_and_expires_only_old_terminal_or_orphan(param_env):
    from lantai.observability.retention import prune_all, retention_stats

    factory, _ = param_env
    now = utcnow()
    with factory() as session:
        session.add(SkillCrystal(id="active", skill_name="active", shadow_state="observing"))
        session.add(SkillCrystal(id="closed", skill_name="closed", shadow_state="rejected"))
        for ident, crystal, days in [
            ("active-old", "active", 181),
            ("closed-old", "closed", 181),
            ("closed-boundary", "closed", 180),
            ("orphan-old", "missing", 181),
        ]:
            session.add(
                SkillShadowReport(
                    id=ident,
                    crystal_id=crystal,
                    evaluator="synthetic",
                    verification_hash="synthetic",
                    decision="shadow_success",
                    created_at=now - timedelta(days=days),
                )
            )
        session.commit()
    first = prune_all(now=now)
    assert first["skillshadowreport"] == 2
    with factory() as session:
        assert {row.id for row in session.exec(select(SkillShadowReport)).all()} == {
            "active-old",
            "closed-boundary",
        }
        assert session.get(SkillCrystal, "active") is not None
    assert prune_all(now=now)["skillshadowreport"] == 0
    assert retention_stats()["skillshadowreport"]["rows"] == 2
