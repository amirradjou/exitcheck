"""Train and evaluate exitcheck's launch classifier (M4) on one chain.

Reads the CSV that `exitcheck dataset` writes and asks one question: do the rules, with the model raising launches they
let through, catch pulled liquidity better than the rules alone? The target is whether a launch's liquidity was pulled
within a day. The protocol below was fixed on 2026-11-28, before the data it judges was labelled:

- Rows: a launch counts only if its check read the chain within MAX_CHECK_LAG_S of the launch's funding. A check made
  hours late (the analyzers behind, a catch-up after downtime) sees a pool that may already be pulled.
- One deployer: at most MAX_PER_DEPLOYER launches per deployer in each part of a split. One account can launch thousands
  of near-identical tokens in a day; they would swamp the rest and are not independent samples.
- Folds: each week in TEST_WEEKS is tested in turn. Thresholds are chosen on the week before it, the model trains on all
  that came before, and each part ends a day before the next begins, since a label looks a day past its launch.
- Verdict: the model passes on a chain if rules and model together beat the rules alone on F1 in every test week, and
  the gap over all test weeks has a 95% interval above zero, resampling whole deployers.

Each run is tracked in MLflow (local: ml/mlflow.db and ml/mlruns).

usage: uv run train.py --chain ethereum|base [data/dataset.csv]
"""

import argparse
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import mlflow
import numpy as np
import pandas as pd
from xgboost import XGBClassifier

HERE = Path(__file__).parent
META = [
    "id",
    "chain",
    "dex",
    "funded_at",
    "source",
    "rules_level",
    "live_level",
    "pulled",
    "bait",
    "buys",
    "sells",
    "minutes_to_pull",
    "check_lag_s",
    "deployer",
]
ALERT_LEVELS = {"high-risk", "scam"}
LABEL_HORIZON_S = (
    24 * 3600
)  # internal/outcome.Horizon: how far past its launch a label looks
WEEK_S = 7 * 24 * 3600
MAX_CHECK_LAG_S = 120
MAX_PER_DEPLOYER = 20
TEST_WEEKS = ("2026-11-09", "2026-11-16", "2026-11-23")  # Mondays, UTC
PARAMS = {
    "n_estimators": 600,
    "learning_rate": 0.05,
    "max_depth": 4,
    "min_child_weight": 2,
    "subsample": 0.8,
    "colsample_bytree": 0.8,
    "eval_metric": "aucpr",
    "early_stopping_rounds": 50,
    "random_state": 7,
    # A few thousand rows train in seconds on one core. Every core, on a machine already busy, made a 2 s run take
    # three minutes: the threads mostly wait for each other.
    "n_jobs": 1,
}


def load(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    missing = [c for c in ("check_lag_s", "deployer") if c not in df.columns]
    if missing:
        raise SystemExit(
            f"{path} has no {', '.join(missing)} column: it was written before the evaluation protocol. "
            "Write a new one with `exitcheck dataset`."
        )
    return df.sort_values("funded_at", kind="stable").reset_index(drop=True)


def features(df: pd.DataFrame) -> pd.DataFrame:
    return df.drop(columns=META)


def on_time(df: pd.DataFrame) -> pd.DataFrame:
    """The launches whose check read the chain within MAX_CHECK_LAG_S of their funding. A check with no block time
    cannot show that and is left out too."""
    return df[df["check_lag_s"] <= MAX_CHECK_LAG_S]


def group_key(df: pd.DataFrame) -> pd.Series:
    """Who launched each row. A row whose deployer is unknown is a group of its own."""
    d = df["deployer"]
    return d.where(d.notna() & (d != ""), "id:" + df["id"].astype(str))


def cap_per_deployer(df: pd.DataFrame, k: int = MAX_PER_DEPLOYER) -> pd.DataFrame:
    """Each deployer's first k launches (df is in time order)."""
    return df[df.groupby(group_key(df)).cumcount() < k]


def week_split(df: pd.DataFrame, week_start: int):
    """Test on the launches funded in the week from week_start (unix seconds), choose thresholds on the week before
    it, train on everything before that. A label looks a day past its launch, so each part ends a day before the next
    begins: the model and its thresholds only use outcomes known by then. Each part is capped per deployer."""
    t = df["funded_at"]
    test = df[(t >= week_start) & (t < week_start + WEEK_S)]
    valid = df[(t >= week_start - WEEK_S) & (t + LABEL_HORIZON_S <= week_start)]
    train = df[t + LABEL_HORIZON_S <= week_start - WEEK_S]
    return tuple(cap_per_deployer(part) for part in (train, valid, test))


def rules_alert(df: pd.DataFrame) -> np.ndarray:
    return df["rules_level"].isin(ALERT_LEVELS).to_numpy()


def fit(train: pd.DataFrame, valid: pd.DataFrame) -> XGBClassifier:
    model = XGBClassifier(**PARAMS)
    model.fit(
        features(train),
        train["pulled"].to_numpy(bool),
        eval_set=[(features(valid), valid["pulled"].to_numpy(bool))],
        verbose=False,
    )
    return model


def proba(model: XGBClassifier, df: pd.DataFrame) -> np.ndarray:
    return model.predict_proba(features(df))[:, 1]


@dataclass
class Score:
    alerts: int
    precision: float
    recall: float

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0


def score(y: np.ndarray, alert: np.ndarray) -> Score:
    y, alert = np.asarray(y, bool), np.asarray(alert, bool)
    tp = int((y & alert).sum())
    return Score(
        int(alert.sum()),
        tp / alert.sum() if alert.sum() else 0.0,
        tp / y.sum() if y.sum() else 0.0,
    )


def pick_grey_threshold(
    y: np.ndarray, p: np.ndarray, rules: np.ndarray, min_precision: float = 0.5
) -> float:
    """The threshold for launches the rules let through: the verdict is the rules first, the model only speaks where
    they are silent, and it can only add alerts. Of the thresholds whose added alerts are right more often than not
    (the reason shown to a reader says "usually"), the one where rules and model together have the best F1. If adding
    alerts never beats the rules alone, it adds none (a threshold above any score)."""
    grey = ~rules
    chosen, best = 1.01, score(y, rules).f1
    for t in np.unique(p[grey])[::-1]:
        added = score(y[grey], p[grey] >= t)
        together = score(y, rules | (p >= t)).f1
        if added.precision >= min_precision and together > best:
            chosen, best = float(t), together
    return chosen


def _ratio(x: np.ndarray, d: np.ndarray) -> np.ndarray:
    return np.divide(x, d, out=np.zeros(len(x)), where=d > 0)


def bootstrap_gap(
    y: np.ndarray,
    a: np.ndarray,
    b: np.ndarray,
    groups: np.ndarray | None = None,
    n: int = 2000,
    seed: int = 7,
) -> dict[str, tuple[float, float, float]]:
    """How much better alerts a are than alerts b on the same launches, with a 95% interval. With groups, whole groups
    are drawn (a deployer's launches together): drawing one account's launches one by one would make the interval too
    narrow. A gap whose interval spans zero is not established, however good the point estimate looks."""
    y, a, b = (np.asarray(x, bool) for x in (y, a, b))
    codes = pd.factorize(
        pd.Series(groups if groups is not None else np.arange(len(y)))
    )[0]
    g = int(codes.max()) + 1
    # Per group: true alerts and alerts for a and b, and pulls. A resample's totals are these weighted by how often
    # each group was drawn.
    per = np.stack(
        [
            np.bincount(codes, weights=w.astype(float), minlength=g)
            for w in (y & a, a, y & b, b, y)
        ]
    )
    rng = np.random.default_rng(seed)
    draws = np.empty((n, 5))
    for k in range(n):
        draws[k] = per @ np.bincount(rng.integers(0, g, g), minlength=g)
    tp_a, al_a, tp_b, al_b, pos = draws.T

    def metrics(tp, al_x, pos):
        return {
            "precision": _ratio(tp, al_x),
            "recall": _ratio(tp, pos),
            "f1": _ratio(2 * tp, al_x + pos),
        }

    ma, mb = metrics(tp_a, al_a, pos), metrics(tp_b, al_b, pos)
    sa, sb = score(y, a), score(y, b)
    point = {
        "precision": sa.precision - sb.precision,
        "recall": sa.recall - sb.recall,
        "f1": sa.f1 - sb.f1,
    }
    return {
        k: (
            point[k],
            float(np.percentile(ma[k] - mb[k], 2.5)),
            float(np.percentile(ma[k] - mb[k], 97.5)),
        )
        for k in point
    }


@dataclass
class Fold:
    week: str
    train: int = 0
    valid: int = 0
    test: int = 0
    skipped: str = ""  # why the week could not be evaluated
    rules: Score | None = None
    combined: Score | None = None
    threshold: float = 1.01
    test_rows: pd.DataFrame | None = field(default=None, repr=False)
    combined_alert: np.ndarray | None = field(default=None, repr=False)
    model: XGBClassifier | None = field(default=None, repr=False)


def run_fold(df: pd.DataFrame, week: str) -> Fold:
    train, valid, test = week_split(df, int(pd.Timestamp(week, tz="UTC").timestamp()))
    f = Fold(week, len(train), len(valid), len(test))
    if len(test) == 0:
        f.skipped = "no test launches"
    elif train["pulled"].nunique() < 2 or valid["pulled"].nunique() < 2:
        f.skipped = "training or threshold launches have one outcome only"
    if f.skipped:
        return f
    f.model = fit(train, valid)
    f.threshold = pick_grey_threshold(
        valid["pulled"].to_numpy(bool), proba(f.model, valid), rules_alert(valid)
    )
    y, rules = test["pulled"].to_numpy(bool), rules_alert(test)
    f.combined_alert = rules | (proba(f.model, test) >= f.threshold)
    f.rules, f.combined = score(y, rules), score(y, f.combined_alert)
    f.test_rows = test
    return f


def verdict(folds: list[Fold], f1_gap: tuple[float, float, float]) -> tuple[bool, str]:
    if any(f.skipped for f in folds):
        return False, "not every test week could be evaluated"
    worse = [f.week for f in folds if f.combined.f1 <= f.rules.f1]
    if worse:
        return (
            False,
            f"no better than the rules alone in the week of {', '.join(worse)}",
        )
    if f1_gap[1] <= 0:
        return False, "the F1 gain's 95% interval does not exclude zero"
    return (
        True,
        "better than the rules alone in every test week, and the gain's interval excludes zero",
    )


def table(rows: dict[str, Score]) -> str:
    out = ["| | alerts | precision | recall | F1 |", "|---|---|---|---|---|"]
    for name, s in rows.items():
        out.append(
            f"| {name} | {s.alerts} | {s.precision:.1%} | {s.recall:.1%} | {s.f1:.2f} |"
        )
    return "\n".join(out)


@dataclass
class Evaluation:
    chain: str
    rows: int
    late: int
    folds: list[Fold]
    f1_gap: tuple[float, float, float] | None
    passed: bool
    why: str
    report: str


def evaluate(df: pd.DataFrame, chain: str) -> Evaluation:
    df = df[df["chain"] == chain]
    kept = on_time(df)
    folds = [run_fold(kept, w) for w in TEST_WEEKS]
    ran = [f for f in folds if not f.skipped]
    lines = [
        (
            f"{chain}: {len(df)} labelled launches, {len(df) - len(kept)} left out as checked over "
            f"{MAX_CHECK_LAG_S} s after funding; at most {MAX_PER_DEPLOYER} per deployer in each part"
        ),
        "",
        "| test week | train | threshold | test | rules P / R / F1 | rules + model P / R / F1 | added alerts (right) |",
        "|---|---|---|---|---|---|---|",
    ]
    for f in folds:
        if f.skipped:
            lines.append(
                f"| {f.week} | {f.train} | {f.valid} | {f.test} | not evaluated: {f.skipped} | | |"
            )
            continue
        r, c = f.rules, f.combined
        added = f.combined_alert & ~rules_alert(f.test_rows)
        right = int((added & f.test_rows["pulled"].to_numpy(bool)).sum())
        lines.append(
            f"| {f.week} | {f.train} | {f.valid} | {f.test} | {r.precision:.1%} / {r.recall:.1%} / {r.f1:.2f} "
            f"| {c.precision:.1%} / {c.recall:.1%} / {c.f1:.2f} | {int(added.sum())} ({right}) |"
        )
    gap = None
    if ran:
        test = pd.concat([f.test_rows for f in ran])
        y = test["pulled"].to_numpy(bool)
        rules = rules_alert(test)
        combined = np.concatenate([f.combined_alert for f in ran])
        gap = bootstrap_gap(y, combined, rules, group_key(test).to_numpy())["f1"]
        lines += [
            "",
            (
                f"all test weeks ({len(test)} launches, {y.mean():.0%} pulled), rules + model against the rules "
                f"alone: F1 {gap[0]:+.3f} (95% interval {gap[1]:+.3f} to {gap[2]:+.3f}, resampling deployers)"
            ),
        ]
        for dex in sorted(test["dex"].unique()):
            m = (test["dex"] == dex).to_numpy()
            lines += [
                "",
                f"{dex} ({m.sum()} test launches, {y[m].mean():.0%} pulled)",
                table(
                    {
                        "rules alone": score(y[m], rules[m]),
                        "rules + model": score(y[m], combined[m]),
                    }
                ),
            ]
    passed, why = (
        verdict(folds, gap) if gap else (False, "no test week could be evaluated")
    )
    lines += ["", f"verdict: {'PASS' if passed else 'FAIL'}: {why}"]
    return Evaluation(
        chain, len(df), len(df) - len(kept), folds, gap, passed, why, "\n".join(lines)
    )


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--chain", required=True, choices=["ethereum", "base"])
    ap.add_argument("path", nargs="?", type=Path, default=HERE / "data" / "dataset.csv")
    args = ap.parse_args(argv)
    ev = evaluate(load(args.path), args.chain)
    print(ev.report)

    mlflow.set_tracking_uri(
        os.environ.get("MLFLOW_TRACKING_URI", f"sqlite:///{HERE / 'mlflow.db'}")
    )
    mlflow.set_experiment("exitcheck-m4")
    with mlflow.start_run(run_name=f"protocol-{args.chain}"):
        mlflow.log_params(
            {
                **PARAMS,
                "chain": args.chain,
                "rows": ev.rows,
                "late": ev.late,
                "max_check_lag_s": MAX_CHECK_LAG_S,
                "max_per_deployer": MAX_PER_DEPLOYER,
                "test_weeks": ",".join(TEST_WEEKS),
            }
        )
        for i, f in enumerate(ev.folds):
            if f.skipped:
                continue
            mlflow.log_metrics(
                {
                    f"week{i}_rules_f1": f.rules.f1,
                    f"week{i}_combined_f1": f.combined.f1,
                    f"week{i}_threshold": f.threshold,
                }
            )
        if ev.f1_gap:
            mlflow.log_metrics(
                {
                    "f1_gap": ev.f1_gap[0],
                    "f1_gap_low": ev.f1_gap[1],
                    "f1_gap_high": ev.f1_gap[2],
                }
            )
        mlflow.log_metric("passed", float(ev.passed))
        out = HERE / "out" / args.chain
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.md").write_text(ev.report + "\n")
        last = next((f for f in reversed(ev.folds) if f.model is not None), None)
        if last:
            last.model.save_model(out / "model.json")
            importance = dict(
                sorted(
                    zip(
                        last.model.get_booster().feature_names,
                        last.model.feature_importances_.tolist(),
                    ),
                    key=lambda kv: -kv[1],
                )
            )
            (out / "importance.json").write_text(json.dumps(importance, indent=1))
        mlflow.log_artifacts(str(out))


if __name__ == "__main__":
    main()
