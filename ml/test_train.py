import numpy as np
import pandas as pd
import pytest

from train import (
    LABEL_HORIZON_S,
    MAX_PER_DEPLOYER,
    TEST_WEEKS,
    WEEK_S,
    Fold,
    Score,
    bootstrap_gap,
    cap_per_deployer,
    evaluate,
    features,
    load,
    on_time,
    pick_grey_threshold,
    rules_alert,
    score,
    verdict,
    week_split,
)

HOUR = 3600
WEEK = int(pd.Timestamp("2026-11-16", tz="UTC").timestamp())


def rows(times, deployer=None, **cols):
    n = len(times)
    return pd.DataFrame(
        {
            "id": [f"x:{i}:{t}" for i, t in enumerate(times)],
            "funded_at": times,
            "deployer": deployer if deployer is not None else [""] * n,
            **cols,
        }
    )


def test_week_split_leaves_a_label_horizon_between_its_parts():
    # One launch an hour for four weeks, each from its own deployer.
    df = rows(
        [WEEK - 3 * WEEK_S + i * HOUR for i in range(4 * 7 * 24)],
        [f"0x{i}" for i in range(4 * 7 * 24)],
    )
    train, valid, test = week_split(df, WEEK)
    assert test["funded_at"].min() == WEEK and test["funded_at"].max() < WEEK + WEEK_S
    assert len(test) == 7 * 24
    # The threshold week ends a day before the test week, and training ends a day before the threshold week.
    assert valid["funded_at"].min() == WEEK - WEEK_S
    assert valid["funded_at"].max() + LABEL_HORIZON_S <= WEEK
    assert train["funded_at"].max() + LABEL_HORIZON_S <= valid["funded_at"].min()
    assert len(valid) == 6 * 24 + 1 and len(train) == 13 * 24 + 1


def test_one_deployer_keeps_its_first_launches_in_each_part():
    burst = [WEEK + i * 60 for i in range(50)]
    before = [WEEK - 2 * WEEK_S + i * 60 for i in range(30)]
    others = [WEEK + HOUR * 30 + i for i in range(5)]
    df = rows(
        before + burst + others, ["0xabc"] * 80 + ["", "", "0xdef", "0xdef", ""]
    ).sort_values("funded_at", kind="stable")
    train, _, test = week_split(df, WEEK)
    assert (train["deployer"] == "0xabc").sum() == MAX_PER_DEPLOYER
    assert (test["deployer"] == "0xabc").sum() == MAX_PER_DEPLOYER
    assert (
        test[test["deployer"] == "0xabc"]["funded_at"].tolist()
        == burst[:MAX_PER_DEPLOYER]
    )
    # Unknown deployers are not one account: each stays.
    assert (test["deployer"] == "").sum() == 3 and (
        test["deployer"] == "0xdef"
    ).sum() == 2


def test_cap_treats_a_missing_deployer_as_its_own():
    df = rows(list(range(40)), [np.nan] * 40)
    assert len(cap_per_deployer(df, 5)) == 40


def test_on_time_drops_late_and_unknown_checks():
    df = rows([0, 1, 2, 3], ["a", "b", "c", "d"], check_lag_s=[0, -2, 121, np.nan])
    assert on_time(df)["check_lag_s"].tolist() == [0, -2]


def test_the_deployer_and_check_lag_are_not_features():
    df = rows([0], ["0xabc"], check_lag_s=[3])
    for c in ("chain", "dex", "source", "rules_level", "live_level", "pulled", "bait"):
        df[c] = ["x"]
    for c in ("buys", "sells", "minutes_to_pull"):
        df[c] = [0]
    df["sim_ran"] = [1]
    assert features(df).columns.tolist() == ["sim_ran"]


def test_load_refuses_a_dataset_from_before_the_protocol(tmp_path):
    old = tmp_path / "old.csv"
    pd.DataFrame({"id": ["a"], "funded_at": [0], "pulled": [True]}).to_csv(
        old, index=False
    )
    with pytest.raises(SystemExit, match="check_lag_s, deployer"):
        load(old)


def test_score_counts_against_the_truth():
    y = np.array([1, 1, 0, 0, 1], bool)
    s = score(y, np.array([1, 0, 1, 0, 1], bool))
    assert s.alerts == 3 and s.precision == 2 / 3 and s.recall == 2 / 3


def test_rules_alert_on_high_risk_and_scam_only():
    df = pd.DataFrame({"rules_level": ["clear", "caution", "high-risk", "scam"]})
    assert rules_alert(df).tolist() == [False, False, True, True]


def test_grey_threshold_only_looks_at_what_the_rules_let_through():
    y = np.array([0, 0, 1, 1, 0, 1, 1, 1, 1], bool)
    rules = np.array([1, 1, 0, 0, 0, 1, 1, 1, 1], bool)
    # The two highest scores are alerts the rules already sent, both wrong. They must not spoil the threshold.
    p = np.array([0.99, 0.98, 0.7, 0.6, 0.2, 0.9, 0.9, 0.9, 0.9])
    t = pick_grey_threshold(y, p, rules)
    assert t == 0.6
    assert score(y[~rules], p[~rules] >= t).recall == 1.0


def test_grey_threshold_adds_nothing_when_added_alerts_would_be_mostly_wrong():
    y = np.array([0, 0, 0, 1, 1], bool)
    rules = np.array([0, 0, 0, 0, 1], bool)
    p = np.array([0.9, 0.8, 0.7, 0.6, 0.1])
    assert (p[~rules] >= pick_grey_threshold(y, p, rules)).sum() == 0


def test_grey_threshold_adds_nothing_when_the_rules_cannot_be_beaten():
    y = np.array([1, 1, 0], bool)
    rules = np.array([1, 1, 0], bool)
    p = np.array([0.9, 0.8, 0.7])
    assert (p[~rules] >= pick_grey_threshold(y, p, rules)).sum() == 0


def test_bootstrap_gap_is_zero_for_identical_alerts_and_brackets_the_point():
    y = np.array([1, 0, 1, 0, 1, 1, 0, 1] * 5, bool)
    a = np.array([1, 0, 1, 0, 1, 0, 0, 1] * 5, bool)
    assert bootstrap_gap(y, a, a, n=100)["f1"] == (0.0, 0.0, 0.0)
    b = np.array([1, 1, 0, 0, 1, 0, 1, 0] * 5, bool)
    point, low, high = bootstrap_gap(y, a, b, n=200)["f1"]
    assert low <= point <= high and point > 0


def test_bootstrap_by_deployer_is_wider_when_launches_come_in_batches():
    # Ten deployers with twenty launches each; within a batch, a and b do equally well or badly. Resampled one launch
    # at a time, the gap looks far more certain than ten accounts can show.
    rng = np.random.default_rng(1)
    y, a, b, groups = [], [], [], []
    for g in range(10):
        good = rng.random() < 0.6
        y += [True] * 20
        a += [good] * 20
        b += [rng.random() < 0.5] * 20
        groups += [f"0x{g}"] * 20
    y, a, b = np.array(y), np.array(a), np.array(b)
    _, lo_rows, hi_rows = bootstrap_gap(y, a, b, n=500)["f1"]
    _, lo_dep, hi_dep = bootstrap_gap(y, a, b, np.array(groups), n=500)["f1"]
    assert hi_dep - lo_dep > 2 * (hi_rows - lo_rows)


def fold(week, rules_f1, combined_f1):
    def s(f1):
        return Score(10, f1, f1)

    return Fold(week, rules=s(rules_f1), combined=s(combined_f1))


def test_verdict_needs_every_week_and_an_interval_above_zero():
    better = [fold(w, 0.80, 0.85) for w in TEST_WEEKS]
    assert verdict(better, (0.05, 0.01, 0.09))[0]
    assert not verdict(better, (0.05, -0.01, 0.09))[0]
    one_tie = better[:2] + [fold(TEST_WEEKS[2], 0.80, 0.80)]
    passed, why = verdict(one_tie, (0.05, 0.01, 0.09))
    assert not passed and TEST_WEEKS[2] in why
    skipped = better[:2] + [Fold(TEST_WEEKS[2], skipped="no test launches")]
    assert not verdict(skipped, (0.05, 0.01, 0.09))[0]


def synthetic(chain: str, seed: int = 3, informative: bool = True) -> pd.DataFrame:
    """Four weeks before the first test week to the end of the last. If informative, one feature predicts the pulls
    the rules miss; otherwise those pulls are chance, and no feature says anything about them."""
    rng = np.random.default_rng(seed)
    start = int(pd.Timestamp(TEST_WEEKS[0], tz="UTC").timestamp()) - 3 * WEEK_S
    n = 6 * 7 * 24
    t = start + np.arange(n) * HOUR
    signal = rng.random(n)
    rules_hit = rng.random(n) < 0.3
    pulled = rules_hit | ((signal if informative else rng.random(n)) > 0.7)
    return pd.DataFrame(
        {
            "id": [f"{chain}:{i}" for i in range(n)],
            "chain": chain,
            "dex": np.where(rng.random(n) < 0.5, "uniswap-v2", "uniswap-v3"),
            "funded_at": t,
            "source": "live",
            "rules_level": np.where(rules_hit, "high-risk", "caution"),
            "live_level": np.where(rules_hit, "high-risk", "caution"),
            "pulled": pulled,
            "bait": False,
            "buys": 0,
            "sells": 0,
            "minutes_to_pull": np.nan,
            # Every tenth launch was checked late; the burst deployer launches a quarter of everything.
            "check_lag_s": np.where(np.arange(n) % 10 == 0, 3600, 1),
            "deployer": np.where(
                np.arange(n) % 4 == 0, "0xburst", [f"0x{i}" for i in range(n)]
            ),
            "signal": signal,
            "noise": rng.random(n),
        }
    )


def test_evaluate_judges_one_chain_on_every_test_week():
    df = pd.concat([synthetic("ethereum"), synthetic("base", seed=4)])
    ev = evaluate(df, "ethereum")
    assert ev.rows == 6 * 7 * 24 and ev.late == 6 * 7 * 24 // 10 + 1
    assert [f.week for f in ev.folds] == list(TEST_WEEKS) and not any(
        f.skipped for f in ev.folds
    )
    for f in ev.folds:
        assert set(f.test_rows["chain"]) == {"ethereum"}
        assert (f.test_rows["deployer"] == "0xburst").sum() <= MAX_PER_DEPLOYER
        assert (f.test_rows["check_lag_s"] <= 120).all()
    # The model sees what the rules cannot, so here it must pass.
    assert ev.passed, ev.report
    assert "verdict: PASS" in ev.report


def test_evaluate_fails_a_model_with_nothing_to_go_on():
    ev = evaluate(synthetic("ethereum", informative=False), "ethereum")
    assert not any(f.skipped for f in ev.folds)
    assert not ev.passed, ev.report
    assert "verdict: FAIL" in ev.report


def test_evaluate_fails_a_chain_without_data_for_its_test_weeks():
    ev = evaluate(synthetic("ethereum"), "base")
    assert not ev.passed and "verdict: FAIL" in ev.report
