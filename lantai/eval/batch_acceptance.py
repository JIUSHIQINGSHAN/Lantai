"""Paired repeat acceptance with query-level regressions and baseline noise."""


def paired_acceptance(before: list[dict], after: list[dict]) -> dict:
    """Require complete aligned repeated boolean observations before acceptance."""
    if len(before) < 2 or len(before) != len(after):
        return {"accepted": False, "reason": "insufficient_repeats"}
    keys = set(before[0])
    if not keys or any(set(run) != keys for run in [*before, *after]):
        return {"accepted": False, "reason": "unaligned_queries"}
    if any(type(value) is not bool for run in [*before, *after] for value in run.values()):
        return {"accepted": False, "reason": "invalid_observations"}
    # Count each question once; stable repair/regression needs agreement in every run.
    repairs = [
        q
        for q in sorted(keys)
        if all(not run[q] for run in before) and all(run[q] for run in after)
    ]
    regressions = [
        q
        for q in sorted(keys)
        if all(run[q] for run in before) and all(not run[q] for run in after)
    ]
    flips = [
        q
        for q in sorted(keys)
        if len({run[q] for run in before}) > 1 or len({run[q] for run in after}) > 1
    ]
    unchanged = all(before[i] == after[i] for i in range(len(before)))
    accepted = unchanged or (len(repairs) - len(regressions) > len(flips) and not regressions)
    return {
        "accepted": accepted,
        "reason": "unchanged"
        if unchanged
        else "gain_above_noise"
        if accepted
        else "regression_or_noise",
        "repairs": len(repairs),
        "regressions": len(regressions),
        "flips": len(flips),
        "repair_ids": repairs,
        "regression_ids": regressions,
        "flip_ids": flips,
    }
