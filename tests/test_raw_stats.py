"""raw_stats.py: 원데이터 전체 집계, 경계 조건, DCNORMAL 명령행."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import golden_cases as gc  # noqa: E402
import raw_stats as rs  # noqa: E402


def frame(values, item="A") -> pd.DataFrame:
    return pd.DataFrame({"ITEM": [item] * len(values), "DATA": values,
                         "COORD_X_Y": [f"{i // 2}_{i % 2}" for i in range(len(values))]})


def test_matches_direct_numpy_with_duplicate_and_run_only_die():
    por_values = [[1.0, 2.0, 2.0, 8.0], [2.0, 3.0, 4.0], [0.0, 1.0, 5.0]]
    doe_values = [2.0, 4.0, 8.0]
    table = rs.raw_stats([frame(v) for v in por_values], frame(doe_values))
    assert table["ITEM"].tolist() == ["A"]
    row = table.iloc[0]
    for k, values in enumerate(por_values, 1):
        ref, doe = np.array(values), np.array(doe_values)
        assert row[f"n_raw_POR{k}"] == len(values)  # POR1 의 중복 행과 이 회차에만 있는 die 포함
        assert row[f"median_raw_POR{k}"] == np.median(ref)
        assert row[f"sd_raw_POR{k}"] == pytest.approx(np.std(ref, ddof=1), rel=1e-12)
        assert row[f"med_shift_POR{k}"] == pytest.approx(
            abs(np.median(ref) - np.median(doe)) / np.std(ref, ddof=1), rel=1e-12)
        assert row[f"sigma_ratio_POR{k}"] == pytest.approx(np.std(doe, ddof=1) / np.std(ref, ddof=1), rel=1e-12)


def test_doe_outlier_changes_ratio_and_raw_counts_include_all_rows():
    por = frame([1.0, 2.0, 2.0, 1e90, "bad"])  # 다른 회차에 없는 die, 중복, Open 코드, 숫자 아님
    doe = frame([2.0, 3.0])
    before = rs.raw_stats([por], doe).iloc[0]
    after = rs.raw_stats([por], frame([2.0, 3.0, 100 * np.std([1.0, 2.0, 2.0, 1e90], ddof=1)])).iloc[0]
    assert (before["n_raw_POR1"], before["n_nonnum_POR1"]) == (4, 1)
    assert after["n_raw_DOE"] == 3
    assert after["sd_raw_DOE"] != before["sd_raw_DOE"]
    assert after["sigma_ratio_POR1"] != before["sigma_ratio_POR1"]


def test_edge_rules_first_match_and_zero_doe_is_valid():
    por = pd.concat([frame([1.0], "N_ONE"), frame([1.0, 1.0], "ZERO_REF"),
                     frame([1.0, 2.0], "ZERO_DOE"), frame([1.0, np.inf], "INF")], ignore_index=True)
    doe = pd.concat([frame([1.0, 2.0], "N_ONE"), frame([1.0, 2.0], "ZERO_REF"),
                     frame([2.0, 2.0], "ZERO_DOE"), frame([1.0, 2.0], "INF")], ignore_index=True)
    rows = rs.raw_stats([por], doe).set_index("ITEM")
    for item, note in [("N_ONE", "n<2"), ("ZERO_REF", "σ_ref=0"), ("INF", "비유한 값")]:
        assert rows.loc[item, "raw_note_POR1"] == note
        assert np.isnan(rows.loc[item, "med_shift_POR1"])
        assert np.isnan(rows.loc[item, "sigma_ratio_POR1"])
    assert rows.loc["ZERO_DOE", "sigma_ratio_POR1"] == 0
    assert rows.loc["ZERO_DOE", "raw_note_POR1"] == ""
    assert np.isfinite(rows.loc["ZERO_DOE", "med_shift_POR1"])


def test_ms3_limit_is_three_ref_sd_and_pct_uses_ref_median():
    por_values = [1.0, 2.0, 4.0, 8.0]
    row = rs.raw_stats([frame(por_values)], frame([2.0, 3.0])).iloc[0]
    sd = np.std(por_values, ddof=1)
    assert row["ms3_limit_POR1"] == pytest.approx(3 * sd, rel=1e-12)
    assert row["ms3_limit_pct_POR1"] == pytest.approx(3 * sd / abs(np.median(por_values)) * 100, rel=1e-12)
    assert row["raw_note_POR1"] == ""


def test_median_ref_zero_blanks_pct_and_adds_note():
    ref_values = [-1.0, 0.0, 1.0]
    rows = rs.raw_stats([frame(ref_values)], frame([2.0, 3.0])).set_index("ITEM")
    assert rows.loc["A", "ms3_limit_POR1"] == pytest.approx(3 * np.std(ref_values, ddof=1), rel=1e-12)
    assert np.isnan(rows.loc["A", "ms3_limit_pct_POR1"])
    assert rows.loc["A", "raw_note_POR1"] == "median_ref=0 (ms3 % 없음)"


def test_median_ref_zero_note_joins_after_existing_reason():
    rows = rs.raw_stats([frame([-1.0, 0.0, 1.0])], frame([2.0])).set_index("ITEM")
    assert rows.loc["A", "raw_note_POR1"] == "n<2; median_ref=0 (ms3 % 없음)"
    assert rows.loc["A", "ms3_limit_POR1"] == pytest.approx(3 * np.std([-1.0, 0.0, 1.0], ddof=1), rel=1e-12)
    assert np.isnan(rows.loc["A", "ms3_limit_pct_POR1"])


def test_zero_ref_sd_gives_zero_ms3_limit():
    row = rs.raw_stats([frame([1.0, 1.0, 1.0])], frame([1.0, 2.0])).iloc[0]
    assert row["ms3_limit_POR1"] == 0.0
    assert row["ms3_limit_pct_POR1"] == 0.0
    assert row["raw_note_POR1"] == "σ_ref=0"


def test_short_or_nonfinite_ref_gives_blank_ms3_limit_and_pct():
    por = pd.concat([frame([1.0], "ONE"), frame([1.0, np.inf], "INF")], ignore_index=True)
    doe = pd.concat([frame([1.0, 2.0], "ONE"), frame([1.0, 2.0], "INF")], ignore_index=True)
    rows = rs.raw_stats([por], doe).set_index("ITEM")
    for item in ("ONE", "INF"):
        assert np.isnan(rows.loc[item, "ms3_limit_POR1"])
        assert np.isnan(rows.loc[item, "ms3_limit_pct_POR1"])


def test_ms3_columns_sit_between_sigma_ratio_and_raw_note():
    cols = rs.column_names(1)
    start = cols.index("med_shift_POR1")
    assert cols[start:start + 5] == ["med_shift_POR1", "sigma_ratio_POR1",
                                     "ms3_limit_POR1", "ms3_limit_pct_POR1", "raw_note_POR1"]


def test_log_stats_match_hand_computation_for_all_positive_values():
    row = rs.raw_stats([frame([1.0, 10.0, 100.0, 1000.0])],
                       frame([10.0, 100.0, 1000.0])).iloc[0]
    # L_ref = [0, 1, 2, 3], L_doe = [1, 2, 3]:
    # shift = |1.5 - 2| / sqrt(5 / 3), ratio = 1 / sqrt(5 / 3).
    assert row["med_shift_log_POR1"] == pytest.approx(0.3872983346207417, rel=1e-12)
    assert row["sigma_ratio_log_POR1"] == pytest.approx(0.7745966692414834, rel=1e-12)
    assert row["raw_note_log_POR1"] == ""


def test_log_stats_use_log_of_negative_values_negated():
    row = rs.raw_stats([frame([-1.0, -10.0, -100.0, -1000.0])],
                       frame([-10.0, -100.0, -1000.0])).iloc[0]
    # log10(-x) gives the same transformed values as the positive hand computation above.
    assert row["med_shift_log_POR1"] == pytest.approx(0.3872983346207417, rel=1e-12)
    assert row["sigma_ratio_log_POR1"] == pytest.approx(0.7745966692414834, rel=1e-12)
    assert row["raw_note_log_POR1"] == ""


def test_log_stats_blank_when_values_contain_zero():
    row = rs.raw_stats([frame([0.0, 1.0, 10.0])], frame([1.0, 10.0])).iloc[0]
    assert np.isnan(row["med_shift_log_POR1"])
    assert np.isnan(row["sigma_ratio_log_POR1"])
    assert row["raw_note_log_POR1"] == "0 포함"


def test_log_stats_blank_for_mixed_signs():
    row = rs.raw_stats([frame([-1.0, 1.0, 10.0])], frame([1.0, 10.0])).iloc[0]
    assert np.isnan(row["med_shift_log_POR1"])
    assert np.isnan(row["sigma_ratio_log_POR1"])
    assert row["raw_note_log_POR1"] == "부호 혼재"


def test_log_stats_blank_when_log_ref_sd_is_zero():
    row = rs.raw_stats([frame([10.0, 10.0, 10.0])], frame([1.0, 100.0])).iloc[0]
    assert np.isnan(row["med_shift_log_POR1"])
    assert np.isnan(row["sigma_ratio_log_POR1"])
    assert row["raw_note_log_POR1"] == "σ_ref_log=0"


def test_log_columns_are_appended_without_reordering_existing_columns():
    legacy_doe_columns = ("n_raw_DOE", "n_nonnum_DOE", "median_raw_DOE", "sd_raw_DOE")
    legacy_run_columns = ("n_raw", "n_nonnum", "median_raw", "sd_raw", "med_shift", "sigma_ratio",
                          "ms3_limit", "ms3_limit_pct", "raw_note")
    expected_legacy = ["ITEM", *legacy_doe_columns,
                       *(f"{name}_POR{k}" for k in (1, 2) for name in legacy_run_columns)]
    log_names = {f"{name}_POR{k}" for k in (1, 2)
                 for name in ("med_shift_log", "sigma_ratio_log", "raw_note_log")}
    flier_names = {"n_flier_DOE", *(f"{name}_POR{k}" for k in (1, 2)
                                    for name in ("n_flier", "n_flier_log", "n_flier_log_DOE"))}
    cols = rs.column_names(2)
    assert [name for name in cols if name not in log_names | flier_names] == expected_legacy
    assert cols[cols.index("n_nonnum_DOE") + 1] == "n_flier_DOE"
    for k in (1, 2):
        assert cols[cols.index(f"n_nonnum_POR{k}") + 1] == f"n_flier_POR{k}"
        note_index = cols.index(f"raw_note_POR{k}")
        assert cols[note_index:note_index + 6] == [
            f"raw_note_POR{k}", f"n_flier_log_POR{k}", f"n_flier_log_DOE_POR{k}",
            f"med_shift_log_POR{k}", f"sigma_ratio_log_POR{k}", f"raw_note_log_POR{k}"]


def test_cli_reads_dcnormal_and_accepts_common_args(tmp_path):
    data = tmp_path / "por3"
    gc.make_por3(data)
    out = tmp_path / "out"
    gc._run([ROOT / "raw_stats.py",
             *(a for k in (1, 2, 3) for a in ("--por", data / f"por_run{k}")), "--doe", data / "doe",
             "--r", "0.05", "--level", data / "level.csv", "--blank", data / "blank",
             "--blank-map", data / "blank_map.csv", "--key", "WAFERID,COORD_X_Y,ITEM", "--encoding", "auto",
             "--out", out])
    table = pd.read_csv(out / "raw_stats.csv", encoding="utf-8-sig")
    assert (out / "raw_stats.csv").read_bytes().startswith(b"\xef\xbb\xbf")
    assert table["ITEM"].tolist() == sorted(table["ITEM"])
    assert {"med_shift_POR3", "sigma_ratio_POR3", "raw_note_POR3"} <= set(table.columns)
    assert (table["n_raw_DOE"] > 0).all()


# ---------------------------------------------------------------- 4.5σ flier 제거
# z 는 극값을 포함한 σ 로 재므로 표본 n 개에서 |z| 는 (n−1)/√n 을 넘지 못한다.
# n ≤ 22 면 그 최댓값이 4.5 보다 작아 flier 가 생길 수 없고, n = 31 이면 약 5.4 까지 간다.


def with_extreme(seed, size=30):
    """정규 값 size 개와, 그 평균 + 50·σ 에 놓인 극값 하나를 뒤에 붙인 배열."""
    base = np.random.default_rng(seed).normal(10.0, 1.0, size)
    return base, np.append(base, base.mean() + 50 * base.std(ddof=1))


def log_values(seed, size, center=0.0):
    return 10 ** np.random.default_rng(seed).normal(center, 0.1, size)


def flier_columns(table):
    return [c for c in table.columns if c.startswith("n_flier")]


def hand_log_shift_ratio(ref, doe):
    ref_log, doe_log = np.log10(ref), np.log10(doe)
    sd_ref = np.std(ref_log, ddof=1)
    return abs(np.median(ref_log) - np.median(doe_log)) / sd_ref, np.std(doe_log, ddof=1) / sd_ref


def test_extreme_value_is_removed_from_linear_stats_but_counted_in_n_raw():
    ref_base, ref_all = with_extreme(1)
    doe_base, doe_all = with_extreme(2)
    row = rs.raw_stats([frame(ref_all)], frame(doe_all)).iloc[0]
    assert (row["n_raw_POR1"], row["n_flier_POR1"]) == (31, 1)
    assert (row["n_raw_DOE"], row["n_flier_DOE"]) == (31, 1)
    assert row["median_raw_POR1"] == np.median(ref_base)
    assert row["median_raw_DOE"] == np.median(doe_base)
    sd_ref, sd_doe = np.std(ref_base, ddof=1), np.std(doe_base, ddof=1)
    assert row["sd_raw_POR1"] == pytest.approx(sd_ref, rel=1e-12)
    assert row["sd_raw_DOE"] == pytest.approx(sd_doe, rel=1e-12)
    assert row["med_shift_POR1"] == pytest.approx(
        abs(np.median(ref_base) - np.median(doe_base)) / sd_ref, rel=1e-12)
    assert row["sigma_ratio_POR1"] == pytest.approx(sd_doe / sd_ref, rel=1e-12)
    assert row["ms3_limit_POR1"] == pytest.approx(3 * sd_ref, rel=1e-12)


def test_remove_fliers_boundary_is_inclusive():
    _, values = with_extreme(1)
    mean, sd = float(np.mean(values)), float(np.std(values, ddof=1))
    distance = abs(values[-1] - mean)
    z = distance / sd
    # z·sd 가 반올림으로 distance 를 넘으면 경계 바로 아래 float 로 내려 정확히 경계에 둔다.
    while z * sd > distance:
        z = np.nextafter(z, 0.0)
    assert z >= rs.FLIER_SIGMAS
    kept, removed = rs.remove_fliers(values, z)
    assert removed == 1
    assert kept.tolist() == values[:-1].tolist()
    kept, removed = rs.remove_fliers(values, z * (1 + 1e-9))
    assert removed == 0
    assert kept.tolist() == values.tolist()


def test_short_flat_and_nonfinite_groups_keep_all_values():
    _, spiky = with_extreme(3)
    groups = {"SHORT": [1.0, 100.0], "FLAT": [5.0] * 30, "INF": [*spiky, np.inf]}
    for values in groups.values():
        kept, removed = rs.remove_fliers(np.array(values), rs.FLIER_SIGMAS)
        assert removed == 0
        assert len(kept) == len(values)
    por = pd.concat([frame(values, item) for item, values in groups.items()], ignore_index=True)
    doe = pd.concat([frame(values, item) for item, values in groups.items()], ignore_index=True)
    default = rs.raw_stats([por], doe)
    pd.testing.assert_frame_equal(default, rs.raw_stats([por], doe, flier_sigma=0))
    assert (default[flier_columns(default)] == 0).all().all()


def test_flier_sigma_zero_matches_default_without_fliers_and_plain_numpy_with_one():
    rng = np.random.default_rng(4)
    por = [frame(rng.normal(10.0, 1.0, 20)), frame(rng.normal(10.0, 1.0, 15))]
    doe = frame(rng.normal(10.5, 1.0, 20))  # 그룹마다 n ≤ 22 라 선형·log 모두 flier 가 없다
    pd.testing.assert_frame_equal(rs.raw_stats(por, doe, flier_sigma=0), rs.raw_stats(por, doe))

    _, ref_all = with_extreme(1)
    _, doe_all = with_extreme(2)
    table = rs.raw_stats([frame(ref_all)], frame(doe_all), flier_sigma=0)
    assert (table[flier_columns(table)] == 0).all().all()
    row = table.iloc[0]
    sd_ref, sd_doe = np.std(ref_all, ddof=1), np.std(doe_all, ddof=1)
    assert (row["n_raw_POR1"], row["n_raw_DOE"]) == (31, 31)
    assert row["median_raw_POR1"] == np.median(ref_all)
    assert row["median_raw_DOE"] == np.median(doe_all)
    assert row["sd_raw_POR1"] == pytest.approx(sd_ref, rel=1e-12)
    assert row["sd_raw_DOE"] == pytest.approx(sd_doe, rel=1e-12)
    assert row["med_shift_POR1"] == pytest.approx(
        abs(np.median(ref_all) - np.median(doe_all)) / sd_ref, rel=1e-12)
    assert row["sigma_ratio_POR1"] == pytest.approx(sd_doe / sd_ref, rel=1e-12)
    assert row["ms3_limit_POR1"] == pytest.approx(3 * sd_ref, rel=1e-12)
    shift_log, ratio_log = hand_log_shift_ratio(ref_all, doe_all)
    assert row["med_shift_log_POR1"] == pytest.approx(shift_log, rel=1e-12)
    assert row["sigma_ratio_log_POR1"] == pytest.approx(ratio_log, rel=1e-12)


def test_cli_flier_sigma_zero_matches_direct_call_without_removal(tmp_path):
    data = tmp_path / "por3"
    gc.make_por3(data)
    runs = [data / f"por_run{k}" for k in (1, 2, 3)]
    out = tmp_path / "out"
    gc._run([ROOT / "raw_stats.py", *(a for run in runs for a in ("--por", run)), "--doe", data / "doe",
             "--flier-sigma", "0", "--out", out])
    table = pd.read_csv(out / "raw_stats.csv", encoding="utf-8-sig")
    expected = rs.raw_stats([rs.read_side([str(run)]) for run in runs], rs.read_side([str(data / "doe")]),
                            flier_sigma=0)
    expected.to_csv(tmp_path / "expected.csv", index=False, encoding="utf-8-sig")
    pd.testing.assert_frame_equal(table, pd.read_csv(tmp_path / "expected.csv", encoding="utf-8-sig"))
    assert (table[flier_columns(table)] == 0).all().all()


def test_flat_ref_after_flier_removal_blanks_stats_and_counts_the_flier():
    # 결정 (Dev 2026-11-30): flier 를 뺀 뒤 σ=0 이면 통계는 빈 칸, n_flier 는 실제로 뺀 개수
    ref = [1.0] * 30 + [2.0]  # n = 31: 2.0 의 |z| ≈ 5.4 ≥ 4.5 라 빠지고 남은 30개는 모두 1.0
    doe = np.random.default_rng(9).normal(1.0, 0.1, 31)
    row = rs.raw_stats([frame(ref)], frame(doe)).iloc[0]
    assert row["n_flier_POR1"] == 1
    assert np.isnan(row["med_shift_POR1"])
    assert np.isnan(row["sigma_ratio_POR1"])
    assert "σ_ref=0" in row["raw_note_POR1"]


def test_log_flier_in_por_run_is_removed_only_from_log_stats():
    ref_base = log_values(5, 30)
    doe = log_values(6, 20, center=0.05)
    ref_all = np.append(ref_base, 1e-5)  # log10 = −5: log 에서만 멀고 선형으로는 |z| ≈ 3~4
    row = rs.raw_stats([frame(ref_all)], frame(doe)).iloc[0]
    assert row["n_flier_log_POR1"] == 1
    assert row["n_flier_log_DOE_POR1"] == 0
    assert row["n_flier_POR1"] == 0
    assert row["median_raw_POR1"] == np.median(ref_all)
    shift_log, ratio_log = hand_log_shift_ratio(ref_base, doe)
    assert row["med_shift_log_POR1"] == pytest.approx(shift_log, rel=1e-12)
    assert row["sigma_ratio_log_POR1"] == pytest.approx(ratio_log, rel=1e-12)
    assert row["raw_note_log_POR1"] == ""


def test_log_flier_in_doe_is_removed_only_from_log_stats():
    ref = log_values(7, 20)
    doe_base = log_values(8, 30, center=0.05)
    doe_all = np.append(doe_base, 1e-5)
    row = rs.raw_stats([frame(ref)], frame(doe_all)).iloc[0]
    assert row["n_flier_log_DOE_POR1"] == 1
    assert row["n_flier_log_POR1"] == 0
    assert row["n_flier_DOE"] == 0
    assert row["median_raw_DOE"] == np.median(doe_all)
    shift_log, ratio_log = hand_log_shift_ratio(ref, doe_base)
    assert row["med_shift_log_POR1"] == pytest.approx(shift_log, rel=1e-12)
    assert row["sigma_ratio_log_POR1"] == pytest.approx(ratio_log, rel=1e-12)
    assert row["raw_note_log_POR1"] == ""
