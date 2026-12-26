"""Event study, methodology v1 (PLAN §14 Makro-Radar): pure math, so every rule is pinned by a test —
above all the ones that keep Ace honest (no look-ahead, no direction words without validation)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from ace_core.event_study import (
    CROWDED,
    MISSING_FIGURES,
    NO_PRICE,
    NO_Z,
    Case,
    Figure,
    bucket_of,
    crowded,
    load_methodology,
    parse_figure,
    reaction,
    run_study,
    surprise,
    surprise_scale,
)

M = load_methodology("v1")
T0 = datetime(2025, 1, 15, 13, 30, tzinfo=UTC)


def monthly(i: int) -> datetime:
    return T0 + timedelta(days=30 * i)


def test_methodology_v1_is_what_the_plan_says() -> None:
    assert M.version == "v1"
    assert M.bucket_z == 0.5
    assert M.horizons == (5, 30, 60)
    assert M.exclude_window == timedelta(minutes=30)
    assert (M.train_share, M.min_n, M.min_test_n, M.min_test_hit_rate) == (0.7, 12, 5, 0.6)


@pytest.mark.parametrize("version", ["v9", "../macro", "v1.yaml", ""])
def test_unknown_or_hostile_methodology_names_raise(version: str) -> None:
    with pytest.raises((ValueError, OSError)):
        load_methodology(version)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.3%", Figure(0.3, "%")),
        ("-0.2%", Figure(-0.2, "%")),
        ("215K", Figure(215, "K")),
        ("4.50%", Figure(4.5, "%")),
        ("1.2M", Figure(1.2, "M")),
        ("52.1", Figure(52.1, "")),
        (" 0.1% ", Figure(0.1, "%")),
    ],
)
def test_figures_are_read(text: str, expected: Figure) -> None:
    assert parse_figure(text) == expected


@pytest.mark.parametrize("text", ["", "<0.1%", "n/a", "1,234K", "0.3%%", "nan", "inf", None, "3 %x"])
def test_guessable_figures_are_none(text: str | None) -> None:
    assert parse_figure(text) is None


def test_surprise_needs_the_same_unit() -> None:
    assert surprise("0.3%", Figure(0.5, "%")) == pytest.approx(0.2)
    assert surprise("98K", Figure(0.5, "%")) is None
    assert surprise("", Figure(0.5, "%")) is None
    assert surprise("0.3%", None) is None


def test_scale_needs_enough_different_prior_surprises() -> None:
    assert surprise_scale([0.1, -0.1], M) is None  # fewer than 3
    assert surprise_scale([0.0, 0.0, 0.0, 0.0], M) is None  # no spread: z would divide by zero
    assert surprise_scale([0.1, -0.1, 0.0], M) == pytest.approx(0.1)


def test_bucket_edges_are_inline() -> None:
    assert bucket_of(-0.5, M) == "inline"
    assert bucket_of(0.5, M) == "inline"
    assert bucket_of(-0.51, M) == "below"
    assert bucket_of(0.51, M) == "above"


def _closes(start: datetime, prices: list[float]) -> dict[datetime, float]:
    return {start + timedelta(minutes=i): p for i, p in enumerate(prices)}


def test_reaction_uses_the_candle_before_the_release_and_the_one_ending_at_the_horizon() -> None:
    # candles open 13:29 (closes just before 13:30) … 13:34 (closes 13:35)
    closes = _closes(T0 - timedelta(minutes=1), [100, 101, 102, 103, 104, 99])
    ref, later, ret = reaction(closes, T0, 5)  # type: ignore[misc]
    assert (ref, later) == (100, 99)
    assert ret == pytest.approx(-0.01)
    # a release a few seconds after the minute still takes the 13:29 candle as reference
    assert reaction(closes, T0 + timedelta(seconds=20), 5) == (ref, later, ret)


def test_reaction_never_fills_a_gap() -> None:
    closes = _closes(T0 - timedelta(minutes=1), [100, 101, 102])
    assert reaction(closes, T0, 5) is None  # the +5 candle is missing
    del closes[T0 - timedelta(minutes=1)]
    closes[T0 + timedelta(minutes=4)] = 99
    assert reaction(closes, T0, 5) is None  # the reference is missing
    assert reaction({T0 - timedelta(minutes=1): 0.0, T0 + timedelta(minutes=4): 1.0}, T0, 5) is None


def test_parts_of_the_same_release_do_not_crowd_each_other() -> None:
    window = timedelta(minutes=30)
    assert not crowded(T0, "bls_cpi", [(T0, "bls_cpi")], window)
    assert crowded(T0, "bls_cpi", [(T0, "retail_sales")], window)
    assert crowded(T0, "bls_cpi", [(T0 + timedelta(minutes=30), "fomc")], window)
    assert not crowded(T0, "bls_cpi", [(T0 + timedelta(minutes=31), "fomc")], window)


# --- the study -------------------------------------------------------------------------------------

# Surprises alternate around zero so every case after the first three has a measurable spread; the
# pattern "above → price falls, below → price rises" is then easy to recognise.
SURPRISES = [0.1, -0.1, 0.0]


def pattern(n: int, *, flip_after: int | None = None) -> list[Case]:
    cases = [Case(f"s{i}", monthly(i), s, 0.001) for i, s in enumerate(SURPRISES)]  # warm-up (no z yet)
    for i in range(n):
        up = i % 2 == 0
        ret = -0.004 if up else 0.004
        if flip_after is not None and i >= flip_after:
            ret = -ret
        cases.append(Case(f"e{i}", monthly(i + 3), 0.3 if up else -0.3, ret))
    return cases


def test_a_clear_pattern_with_enough_cases_passes_and_gives_direction() -> None:
    study = run_study(pattern(20), M)
    assert study.n == 20
    assert study.excluded == {NO_Z: 3}  # the warm-up cases, counted and shown
    assert (study.n_train, study.n_test, study.test_hits) == (14, 6, 6)
    assert study.validated
    assert study.direction("above", M) == "down"
    assert study.direction("below", M) == "up"
    assert study.direction("inline", M) is None  # never seen: no words


def test_twelve_cases_are_not_enough_to_test() -> None:
    study = run_study(pattern(12), M)
    assert study.n == 12
    assert study.n_test < M.min_test_n
    assert not study.validated
    assert study.direction("above", M) is None


def test_a_pattern_that_broke_recently_fails_the_test_part() -> None:
    study = run_study(pattern(20, flip_after=14), M)  # learned "above → down", the newest 30 % went up
    assert study.test_hit_rate == 0
    assert not study.validated
    assert study.direction("above", M) is None
    # the in-sample display still shows the (now mixed) history honestly
    assert study.buckets["above"].n == 10


def test_no_look_ahead_a_later_outlier_does_not_move_earlier_buckets() -> None:
    base = pattern(20)
    with_outlier = [*base, Case("late", monthly(40), 50.0, 0.004)]
    early = run_study(base, M)
    later = run_study(with_outlier, M)
    # the huge later surprise changes the scale for the NEXT release, not how the earlier cases were bucketed
    assert later.train == run_study(with_outlier[:-1], M).train == early.train
    assert later.scale is not None and early.scale is not None and later.scale > early.scale


def test_every_exclusion_is_counted() -> None:
    cases = [
        *pattern(3),
        Case("nofig", monthly(20), None, 0.01),
        Case("crowd", monthly(21), 0.3, 0.01, crowded=True),
        Case("noprice", monthly(22), 0.3, None),
    ]
    study = run_study(cases, M)
    assert study.excluded == {MISSING_FIGURES: 1, CROWDED: 1, NO_Z: 3, NO_PRICE: 1}
    assert study.n == 3


def test_a_bucket_with_few_training_cases_says_unclear_even_when_validated() -> None:
    # two "as expected" releases early on, both followed by a rise — two cases are no rule
    extra = [Case(f"in{i}", monthly(4) + timedelta(days=i + 1), 0.0, 0.01) for i in range(2)]
    study = run_study([*pattern(20), *extra], M)
    assert study.validated
    assert study.train["inline"].n == 2
    assert study.direction("inline", M) is None
    assert study.direction("above", M) == "down"


def test_zero_median_never_becomes_a_direction() -> None:
    cases = [Case(f"s{i}", monthly(i), s, 0.0) for i, s in enumerate(SURPRISES)]
    cases += [Case(f"z{i}", monthly(i + 3), 0.3, 0.0) for i in range(20)]
    study = run_study(cases, M)
    assert study.buckets["above"].median == 0
    assert study.direction("above", M) is None


def test_ties_in_time_are_ordered_stably() -> None:
    cases = pattern(20)
    assert run_study(cases, M) == run_study(list(reversed(cases)), M)
