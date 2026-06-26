"""Deterministic scoring + tier classification.

`score_call(facts)` is a pure function: same `CallFacts` → same `ScoreResult`.
Score starts at 100, deductions are subtracted, floored at 0. Bump
RUBRIC_VERSION on any weight/logic change — it is stored on every score row
for auditability.

Tiers:
  HOT  — pickup failed, restaurant abandoned the call, or score ≤ 40.
  WARM — score 41-70. Some friction; worth an SDR call.
  COLD — score ≥ 71. Phone experience adequate; lower priority.

The rubric rationale (severity bands, why each weight, design principles) is
documented as a block above `score_call` so it sits next to the logic it
explains.
"""

from __future__ import annotations

from dialiq.llm.schemas import CallFacts, Deduction, ScoreResult, TierLiteral

# v2: unknown rings and "no upsell" no longer penalize — absent evidence and a
#     pure-upside signal are not bad experiences. See principles 1 & 4 below.
RUBRIC_VERSION = "v2"

HOT_MAX = 40
COLD_MIN = 71


def classify_tier(
    *,
    pickup: bool,
    call_abandoned_by_restaurant: bool,
    numeric_score: int,
) -> TierLiteral:
    """Return the HOT/WARM/COLD tier for a scored call.

    Categorical overrides (pickup failure, abandonment) always resolve to HOT
    regardless of the numeric score.
    """
    if not pickup or call_abandoned_by_restaurant:
        return "HOT"
    if numeric_score <= HOT_MAX:
        return "HOT"
    if numeric_score >= COLD_MIN:
        return "COLD"
    return "WARM"


# ── RUBRIC v2 ───────────────────────────────────────────────────────────────
#   start at 100, subtract, floor at 0.
#
#   signal             condition           pts    why
#   ------             ---------           ---    ---
#   pickup=False       —                  → HOT   never reached = the headline
#   abandoned          —              -30 → HOT   they hung up on a customer
#   transfers          1 / 2 / 3+      -12/-20/-30  each one risks the order
#   hold (base)        put on hold        -5     any hold is friction
#   hold duration      31-60/61-120/120+s -5/-12/-20  longer = drop-off risk
#   repeats            1 / 2 / 3+      -10/-18/-25  broken process
#   interruptions      1-2 / 3-4 / 5+   -8/-15/-20  rushed, talked over
#   effort (CES)       3 / 4 / 5         -8/-15/-22  felt difficulty (holistic)
#   slow answer        3-4 / 5+ rings    -5/-10     pickup latency
#   unknown rings      —                   0      absent evidence ≠ bad
#   no upsell          —                   0      normal call, not a failure
#
#   tiers:  HOT ≤40  ·  WARM 41-70  ·  COLD ≥71
#
#   v2 vs v1: unknown-rings -3→0, no-upsell -5→0 (stopped penalizing non-faults).
#   CES is additive on purpose — it captures felt effort (dead air, confusion)
#   the discrete counts miss; a call bad on both axes should bottom out.
# ────────────────────────────────────────────────────────────────────────────


def score_call(facts: CallFacts) -> ScoreResult:
    """Score a single call. Returns a fully-populated `ScoreResult`."""
    if not facts.pickup:
        return ScoreResult(
            pickup=False,
            numeric_score=0,
            tier="HOT",
            deductions=(Deduction(reason="Call not picked up", points=100),),
            rubric_version=RUBRIC_VERSION,
        )

    deductions: list[Deduction] = []

    # ── rings to answer ──────────────────────────────────────────────────────
    # rings is None → unknown, not bad: no penalty (principle 1).
    rings = facts.rings_to_answer
    if rings is None:
        pass
    elif rings >= 5:
        deductions.append(Deduction(reason=f"Very slow to answer ({rings} rings)", points=10))
    elif rings >= 3:
        deductions.append(Deduction(reason=f"Slow to answer ({rings} rings)", points=5))

    # ── hold ─────────────────────────────────────────────────────────────────
    if facts.put_on_hold:
        deductions.append(Deduction(reason="Put on hold", points=5))
        hold = facts.hold_time_seconds
        if hold is not None:
            if hold > 120:
                deductions.append(Deduction(reason=f"Extended hold ({hold}s)", points=20))
            elif hold > 60:
                deductions.append(Deduction(reason=f"Long hold ({hold}s)", points=12))
            elif hold > 30:
                deductions.append(Deduction(reason=f"Moderate hold ({hold}s)", points=5))

    # ── transfers ────────────────────────────────────────────────────────────
    transfers = facts.transfer_count
    if transfers == 1:
        deductions.append(Deduction(reason="1 transfer", points=12))
    elif transfers == 2:
        deductions.append(Deduction(reason="2 transfers", points=20))
    elif transfers >= 3:
        deductions.append(Deduction(reason=f"{transfers} transfers", points=30))

    # ── restaurant abandoned the call ────────────────────────────────────────
    if facts.call_abandoned_by_restaurant:
        deductions.append(Deduction(reason="Restaurant abandoned the call", points=30))

    # ── interruptions ────────────────────────────────────────────────────────
    interruptions = facts.interruption_count
    if interruptions >= 5:
        deductions.append(Deduction(reason=f"Frequent interruptions ({interruptions}x)", points=20))
    elif interruptions >= 3:
        deductions.append(Deduction(reason=f"Multiple interruptions ({interruptions}x)", points=15))
    elif interruptions >= 1:
        deductions.append(Deduction(reason=f"Interrupted {interruptions}x", points=8))

    # ── had to repeat information ────────────────────────────────────────────
    repeats = facts.repeated_information_count
    if repeats >= 3:
        deductions.append(Deduction(reason=f"Had to repeat information {repeats}x", points=25))
    elif repeats == 2:
        deductions.append(Deduction(reason="Had to repeat information twice", points=18))
    elif repeats == 1:
        deductions.append(Deduction(reason="Had to repeat information once", points=10))

    # ── upsell ───────────────────────────────────────────────────────────────
    # Pure-upside signal (principle 4): absence is normal, never a penalty.
    # Intentionally a no-op — kept as a labelled section so the rubric reads
    # completely and the decision is explicit, not an omission.

    # ── customer effort score (1=effortless … 5=very high effort) ────────────
    ces = facts.customer_effort_score
    if ces == 5:
        deductions.append(Deduction(reason="Very high caller effort (5/5)", points=22))
    elif ces == 4:
        deductions.append(Deduction(reason="High caller effort (4/5)", points=15))
    elif ces == 3:
        deductions.append(Deduction(reason="Moderate caller effort (3/5)", points=8))
    # 1-2: no deduction

    total_deducted = sum(d.points for d in deductions)
    numeric_score = max(0, 100 - total_deducted)
    tier = classify_tier(
        pickup=True,
        call_abandoned_by_restaurant=facts.call_abandoned_by_restaurant,
        numeric_score=numeric_score,
    )

    return ScoreResult(
        pickup=True,
        numeric_score=numeric_score,
        tier=tier,
        deductions=tuple(deductions),
        rubric_version=RUBRIC_VERSION,
    )
