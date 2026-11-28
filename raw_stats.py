"""POR 회차와 DOE의 ITEM별 원데이터 통계를 낸다. 판정에는 쓰지 않는 참고 표다.

  python raw_stats.py --por POR1/ --por POR2/ --doe DOE/ --out 결과

모든 숫자 행을 그대로 쓴다. die 맞추기, 중복 제거, 이상치 제거, 절삭을 하지 않는다.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from infra_compare import find_files, read_dcnormal
from por_doe_compare import add_common_args


DOE_COLUMNS = ("n_raw_DOE", "n_nonnum_DOE", "median_raw_DOE", "sd_raw_DOE")
RUN_COLUMNS = ("n_raw", "n_nonnum", "median_raw", "sd_raw", "med_shift", "sigma_ratio",
               "ms3_limit", "ms3_limit_pct", "raw_note",
               "med_shift_log", "sigma_ratio_log", "raw_note_log")
MS3_NO_PCT_NOTE = "median_ref=0 (ms3 % 없음)"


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


def _log_shift_ratio(ref: np.ndarray, doe: np.ndarray) -> tuple[float, float, str]:
    combined = np.concatenate((ref, doe))
    if (combined == 0).any():
        return np.nan, np.nan, "0 포함"
    if (combined < 0).any() and (combined > 0).any():
        return np.nan, np.nan, "부호 혼재"
    if not np.isfinite(combined).all():
        return np.nan, np.nan, "비유한 값"
    if len(ref) < 2 or len(doe) < 2:
        return np.nan, np.nan, "n<2"
    sign = 1.0 if (combined > 0).all() else -1.0
    ref_log = np.log10(sign * ref)
    doe_log = np.log10(sign * doe)
    sd_ref_log = float(np.std(ref_log, ddof=1))
    sd_doe_log = float(np.std(doe_log, ddof=1))
    if sd_ref_log == 0:
        return np.nan, np.nan, "σ_ref_log=0"
    shift = abs(float(np.median(ref_log)) - float(np.median(doe_log))) / sd_ref_log
    return shift, (0.0 if sd_doe_log == 0 else sd_doe_log / sd_ref_log), ""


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


def raw_stats(por_frames: list[pd.DataFrame], doe_frame: pd.DataFrame) -> pd.DataFrame:
    """긴 형식 POR 회차들과 DOE 에서 ITEM 별 원데이터 통계를 계산한다."""
    frames = [*por_frames, doe_frame]
    grouped = [_by_item(frame) for frame in frames]
    items = sorted({str(item) for frame in frames if frame is not None and not frame.empty
                    for item in frame["ITEM"].dropna().unique()})
    rows = []
    for item in items:
        doe, doe_nonnum = grouped[-1].get(item, (np.array([], dtype=float), 0))
        doe_median, doe_sd = _median_sd(doe)
        row = {"ITEM": item, "n_raw_DOE": len(doe), "n_nonnum_DOE": doe_nonnum,
               "median_raw_DOE": doe_median, "sd_raw_DOE": doe_sd}
        for k, values in enumerate(grouped[:-1], 1):
            ref, ref_nonnum = values.get(item, (np.array([], dtype=float), 0))
            ref_median, ref_sd = _median_sd(ref)
            shift, ratio, note = _shift_ratio(ref, doe, ref_sd, doe_sd)
            shift_log, ratio_log, note_log = _log_shift_ratio(ref, doe)
            ms3 = _ms3_limit(ref, ref_sd)
            ms3_pct = _ms3_limit_pct(ms3, ref_median)
            if np.isfinite(ms3) and ref_median == 0:
                note = "; ".join(part for part in (note, MS3_NO_PCT_NOTE) if part)
            row.update({f"n_raw_POR{k}": len(ref), f"n_nonnum_POR{k}": ref_nonnum,
                        f"median_raw_POR{k}": ref_median, f"sd_raw_POR{k}": ref_sd,
                        f"med_shift_POR{k}": shift, f"sigma_ratio_POR{k}": ratio,
                        f"ms3_limit_POR{k}": ms3, f"ms3_limit_pct_POR{k}": ms3_pct,
                        f"raw_note_POR{k}": note,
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
    a = ap.parse_args(argv)
    por_frames = [read_side(run, a.encoding) for run in a.por]
    result = raw_stats(por_frames, read_side(a.doe, a.encoding))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "raw_stats.csv"
    result.to_csv(path, index=False, encoding="utf-8-sig")
    print(f"원데이터 통계: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
