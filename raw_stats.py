"""POR 회차와 DOE의 ITEM별 원데이터 통계를 낸다. 판정에는 쓰지 않는 참고 표다.

  python raw_stats.py --por POR1/ --por POR2/ --doe DOE/ --out 결과

숫자 행을 ITEM × 그룹(POR 회차 하나, 또는 DOE)으로 모은 뒤 4.5σ flier 만 뺀다.
그룹의 평균과 표본 표준편차(ddof=1)를 내고 |x − 평균| ≥ 4.5σ 인 값을 모두 한 번에 뺀다.
반복하지 않는다(그룹별 1회). 선형 통계는 원 값에서, log 통계는 log10 값에서 따로 뺀다.
값이 3개 미만이거나, 비유한 값이 있거나, σ 가 0 또는 비유한이면 그 그룹은 빼지 않는다.
n_raw_* / n_nonnum_* 는 빼기 전 개수이고, 뺀 개수는 n_flier_* 열에 남긴다.
--flier-sigma 0 이면 빼지 않는다.
die 맞추기, 중복 제거, 절삭은 하지 않는다.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from infra_compare import find_files, read_dcnormal
from por_doe_compare import add_common_args


DOE_COLUMNS = ("n_raw_DOE", "n_nonnum_DOE", "n_flier_DOE", "median_raw_DOE", "sd_raw_DOE")
RUN_COLUMNS = ("n_raw", "n_nonnum", "n_flier", "median_raw", "sd_raw", "med_shift", "sigma_ratio",
               "ms3_limit", "ms3_limit_pct", "raw_note",
               "n_flier_log", "n_flier_log_DOE",
               "med_shift_log", "sigma_ratio_log", "raw_note_log")
MS3_NO_PCT_NOTE = "median_ref=0 (ms3 % 없음)"
FLIER_SIGMAS = 4.5


def remove_fliers(values: np.ndarray, sigmas: float) -> tuple[np.ndarray, int]:
    """평균에서 sigmas·표본σ 이상 떨어진 값을 한 번에 뺀다. (남은 값, 뺀 개수)."""
    values = np.asarray(values, dtype=float)
    if sigmas <= 0 or len(values) < 3 or not np.isfinite(values).all():
        return values, 0
    sd = float(np.std(values, ddof=1))
    if not np.isfinite(sd) or sd == 0:
        return values, 0
    keep = np.abs(values - float(np.mean(values))) < sigmas * sd
    return values[keep], int((~keep).sum())


def column_names(n_runs: int) -> list[str]:
    """raw_stats.csv 열 순서. report_v2 가 파일이 없을 때 빈 열을 만드는 데도 쓴다."""
    return ["ITEM", *DOE_COLUMNS, *(f"{name}_POR{k}" for k in range(1, n_runs + 1) for name in RUN_COLUMNS)]


def _by_item(frame: pd.DataFrame) -> dict[str, tuple[np.ndarray, int]]:
    if frame is None or frame.empty:
        return {}
    work = pd.DataFrame({"ITEM": frame["ITEM"].astype(str),
                         "DATA": pd.to_numeric(frame["DATA"], errors="coerce")})
    return {item: (data.dropna().to_numpy(dtype=float), int(data.isna().sum()))
            for item, data in work.groupby("ITEM")["DATA"]}


def _median_sd(values: np.ndarray) -> tuple[float, float]:
    if not len(values):
        return np.nan, np.nan
    return float(np.median(values)), float(np.std(values, ddof=1)) if len(values) > 1 else np.nan


def _shift_ratio(ref: np.ndarray, doe: np.ndarray, sd_ref: float, sd_doe: float) -> tuple[float, float, str]:
    if len(ref) < 2 or len(doe) < 2:
        return np.nan, np.nan, "n<2"
    if not np.isfinite(ref).all() or not np.isfinite(doe).all():
        return np.nan, np.nan, "비유한 값"
    if sd_ref == 0:
        return np.nan, np.nan, "σ_ref=0"
    shift = abs(float(np.median(ref)) - float(np.median(doe))) / sd_ref
    return shift, (0.0 if sd_doe == 0 else sd_doe / sd_ref), ""


def _log_shift_ratio(ref: np.ndarray, doe: np.ndarray,
                     flier_sigma: float = FLIER_SIGMAS) -> tuple[float, float, str, int, int]:
    """log10 중앙값 이동·σ 비. 전제 점검은 빼기 전 값, flier 는 log 값에서 그룹별로 뺀다.

    돌려주는 값: (shift, ratio, note, POR log flier 수, DOE log flier 수).
    """
    combined = np.concatenate((ref, doe))
    if (combined == 0).any():
        return np.nan, np.nan, "0 포함", 0, 0
    if (combined < 0).any() and (combined > 0).any():
        return np.nan, np.nan, "부호 혼재", 0, 0
    if not np.isfinite(combined).all():
        return np.nan, np.nan, "비유한 값", 0, 0
    if len(ref) < 2 or len(doe) < 2:
        return np.nan, np.nan, "n<2", 0, 0
    sign = 1.0 if (combined > 0).all() else -1.0
    ref_log, ref_fliers = remove_fliers(np.log10(sign * ref), flier_sigma)
    doe_log, doe_fliers = remove_fliers(np.log10(sign * doe), flier_sigma)
    if len(ref_log) < 2 or len(doe_log) < 2:
        return np.nan, np.nan, "n<2", ref_fliers, doe_fliers
    sd_ref_log = float(np.std(ref_log, ddof=1))
    sd_doe_log = float(np.std(doe_log, ddof=1))
    if sd_ref_log == 0:
        return np.nan, np.nan, "σ_ref_log=0", ref_fliers, doe_fliers
    shift = abs(float(np.median(ref_log)) - float(np.median(doe_log))) / sd_ref_log
    return shift, (0.0 if sd_doe_log == 0 else sd_doe_log / sd_ref_log), "", ref_fliers, doe_fliers


def _ms3_limit(ref: np.ndarray, sd_ref: float) -> float:
    """POR 원 표본 표준편차의 3배 (원 단위). 비유한 값이 있거나 σ 를 못 내면 빈 칸."""
    if not np.isfinite(sd_ref) or not np.isfinite(ref).all():
        return np.nan
    return 3.0 * sd_ref


def _ms3_limit_pct(ms3: float, ref_median: float) -> float:
    """ms3 리밋을 POR 원 중앙값 절댓값으로 나눈 백분율. 중앙값이 0 이면 빈 칸."""
    if not np.isfinite(ms3) or not np.isfinite(ref_median) or ref_median == 0:
        return np.nan
    return ms3 / abs(ref_median) * 100


def raw_stats(por_frames: list[pd.DataFrame], doe_frame: pd.DataFrame,
              flier_sigma: float = FLIER_SIGMAS) -> pd.DataFrame:
    """긴 형식 POR 회차들과 DOE 에서 ITEM 별 원데이터 통계를 계산한다.

    통계는 ITEM × 그룹별로 flier_sigma flier 를 뺀 값으로 낸다 (0 이면 빼지 않음).
    """
    frames = [*por_frames, doe_frame]
    grouped = [_by_item(frame) for frame in frames]
    items = sorted({str(item) for frame in frames if frame is not None and not frame.empty
                    for item in frame["ITEM"].dropna().unique()})
    rows = []
    for item in items:
        doe_all, doe_nonnum = grouped[-1].get(item, (np.array([], dtype=float), 0))
        doe, doe_fliers = remove_fliers(doe_all, flier_sigma)
        doe_median, doe_sd = _median_sd(doe)
        row = {"ITEM": item, "n_raw_DOE": len(doe_all), "n_nonnum_DOE": doe_nonnum,
               "n_flier_DOE": doe_fliers, "median_raw_DOE": doe_median, "sd_raw_DOE": doe_sd}
        for k, values in enumerate(grouped[:-1], 1):
            ref_all, ref_nonnum = values.get(item, (np.array([], dtype=float), 0))
            ref, ref_fliers = remove_fliers(ref_all, flier_sigma)
            ref_median, ref_sd = _median_sd(ref)
            shift, ratio, note = _shift_ratio(ref, doe, ref_sd, doe_sd)
            shift_log, ratio_log, note_log, ref_fliers_log, doe_fliers_log = \
                _log_shift_ratio(ref_all, doe_all, flier_sigma)
            ms3 = _ms3_limit(ref, ref_sd)
            ms3_pct = _ms3_limit_pct(ms3, ref_median)
            if np.isfinite(ms3) and ref_median == 0:
                note = "; ".join(part for part in (note, MS3_NO_PCT_NOTE) if part)
            row.update({f"n_raw_POR{k}": len(ref_all), f"n_nonnum_POR{k}": ref_nonnum,
                        f"n_flier_POR{k}": ref_fliers,
                        f"median_raw_POR{k}": ref_median, f"sd_raw_POR{k}": ref_sd,
                        f"med_shift_POR{k}": shift, f"sigma_ratio_POR{k}": ratio,
                        f"ms3_limit_POR{k}": ms3, f"ms3_limit_pct_POR{k}": ms3_pct,
                        f"raw_note_POR{k}": note,
                        f"n_flier_log_POR{k}": ref_fliers_log,
                        f"n_flier_log_DOE_POR{k}": doe_fliers_log,
                        f"med_shift_log_POR{k}": shift_log, f"sigma_ratio_log_POR{k}": ratio_log,
                        f"raw_note_log_POR{k}": note_log})
        rows.append(row)
    return pd.DataFrame(rows, columns=column_names(len(por_frames)))


def read_side(inputs: list[str], encoding: str = "auto") -> pd.DataFrame:
    """load_side 와 같은 파일 찾기·파싱을 쓰되 숫자 아닌 DATA 행도 남긴다."""
    files = find_files(inputs)
    if not files:
        raise ValueError(f"DCNORMAL 파일이 없습니다 ({inputs})")
    return pd.concat([read_dcnormal(path, encoding) for path in files], ignore_index=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(ap)
    ap.add_argument("--out", default="por_doe_out")
    ap.add_argument("--flier-sigma", type=float, default=FLIER_SIGMAS,
                    help=f"ITEM × 그룹별 평균±Nσ flier 제거 기준 (기본 {FLIER_SIGMAS}, 0 이면 빼지 않음)")
    a = ap.parse_args(argv)
    por_frames = [read_side(run, a.encoding) for run in a.por]
    result = raw_stats(por_frames, read_side(a.doe, a.encoding), a.flier_sigma)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "raw_stats.csv"
    result.to_csv(path, index=False, encoding="utf-8-sig")
    print(f"원데이터 통계: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
