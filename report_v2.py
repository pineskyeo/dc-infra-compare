"""새 리포트의 표, 요약 데이터와 브라우저 페이지를 만든다.

  python report_v2.py <out_folder> [--anon] [--images fail|fail+pending|all|none]

POR/DOE 공통 인자를 함께 주면 ITEM 원데이터 chunk 도 만든다. 인자가 없으면
표와 페이지만 만들고 ITEM 상세 원데이터는 비워 둔다.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import concurrent.futures.process
import html
import json
import math
import multiprocessing
import os
import re
import shutil
import sys
import time
from pathlib import Path

import matplotlib
import numpy as np
import pandas as pd

import columns_doc
import fail_evidence
import item_view
import loq_check
import por_doe_compare
import raw_stats as raw_stats_module
import simple_xlsx
from compare_before_after import pct_of_median
from explain import BASIS_NAMES, LOQ_ZONES
from report import Namer


ITEM_COLUMNS = (
    "zone", "data_type", "cls_scale", "route", "verdict_final", "verdict_legacy", "verdict_legacy_reason",
    "verdict_legacy_log", "verdict_legacy_log_reason", "verdict_legacy_basis",
    "verdict_b", "verdict_b_reason", "judged_by_b",
    "verdict_basis", "judged_by", "reason",
    "center", "calcval", "center_meas", "meas_note", "ci_low", "ci_high", "ci_low_meas", "ci_high_meas",
    "center_log", "ci_low_log", "ci_high_log", "delta", "delta_meas", "delta_log", "abs_delta",
    "accuracy_margin", "delta_pct", "sigma_die", "sigma_run", "rsd_pct", "LoQ", "LoD", "limit_source",
    "por_median", "loq_ratio",
)
# 실제 측정 단위 열: 파일 값을 CALCVAL 로 나눈 값. --level 이 없거나 판정할 수 없으면 비운다.
MEAS_COLUMNS = ("calcval", "center_meas", "meas_note", "ci_low_meas", "ci_high_meas", "delta_meas")
OVERALL_RULE = "전체 판정 규칙(가정): 차이 ITEM이 1개라도 있으면 전체 차이, 아니면 미결이 있으면 전체 미결, 아니면 동등. 판정 제외는 전체 판정에 넣지 않고 개수로 따로 보인다."
LEGACY_OVERALL_RULE = "전체 판정 규칙(방식 B): Fail ITEM이 1개라도 있으면 전체 Fail, 아니면 Pass. LoQ 구간 Fail 도 Fail 로 세고, 판정 불가는 전체 판정에 넣지 않고 개수를 따로 보인다."
VERDICTS = ("동등", "미결", "차이", "판정 제외")
LEGACY_VERDICTS = ("Pass", "Fail", "판정 불가", "동등", "미결", "차이")
LEGACY_SHIFT_LIMIT = 3.0
LEGACY_SIGMA_LIMIT = 1.8
TABLE_DEFAULT_COLUMNS = ("data_type", "verdict_final", "judged_by", "center", "center_meas", "ci_low", "ci_high",
                         "ci_low_meas", "ci_high_meas", "delta", "delta_meas", "delta_pct", "sigma_die", "sigma_run",
                         "rsd_pct", "LoQ", "por_median")
TABLE_B_DEFAULT_COLUMNS = tuple(
    replacement
    for column in TABLE_DEFAULT_COLUMNS
    for replacement in (("verdict_b", "verdict_b_reason", "judged_by_b")
                        if column == "verdict_final" else () if column == "judged_by" else (column,))
)
TABLE_A_ONLY_COLUMNS = ("verdict_final", "judged_by", "verdict_basis", "reason", "route")
TABLE_B_ONLY_COLUMNS = ("verdict_b", "verdict_b_reason", "judged_by_b", "verdict_legacy", "verdict_legacy_reason",
                        "verdict_legacy_log", "verdict_legacy_log_reason", "verdict_legacy_basis")
CHUNK_SIZE = 100


def _text(value) -> str:
    return "" if value is None or (isinstance(value, float) and math.isnan(value)) else str(value).strip()


def _anon_text(value, namer: Namer, anon: bool):
    return html.unescape(namer.text(value)) if anon and isinstance(value, str) else value


def _basis_name(row) -> str:
    basis = _text(row.get("verdict_basis"))
    return BASIS_NAMES.get(basis, basis)


def judged_by(row) -> str:
    """최종 판정이 어느 근거로 나왔는지, 기존 pass_kind 분기를 그대로 표시한다."""
    final = _text(row.get("verdict_final"))
    if final == "판정 제외":
        return final
    basis = _basis_name(row)
    if final in ("차이", "미결") or _text(row.get("zone")) not in LOQ_ZONES:
        return basis
    if final == "동등":
        kind = loq_check.pass_kind(row)
        if kind == loq_check.K_SHIFT:
            return "TOST"
        if kind in loq_check.RULE_PASSES:
            return "LoQ 규칙"
        if kind == loq_check.K_STAGE3:
            return f"판정 길({basis})"
    return basis


def _n_runs(items: pd.DataFrame) -> int:
    runs = [int(match.group(1)) for col in items.columns if (match := re.fullmatch(r"POR(\d+)_mean", str(col)))]
    return max(runs, default=0)


def _read_csv(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, encoding="utf-8-sig")


def _num(value) -> float:
    """숫자로 읽을 수 있는 유한값이면 float, 아니면 NaN."""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return math.nan
    return x if math.isfinite(x) else math.nan


def _loq_verdict_b(row) -> tuple[str, str]:
    """LoQ 구간 ITEM 의 방식 B 판정: 동등은 Pass, 미결·차이는 Fail(LoQ), 그 밖은 판정 불가."""
    final = _text(row.get("verdict_final"))
    if final == "동등":
        return "Pass", ""
    if final in ("미결", "차이"):
        return "Fail", "LoQ"
    return "판정 불가", "LoQ 판정 불가"


def legacy_verdict(row, n_runs: int) -> tuple[str, str]:
    """방식 B 기존식 판정. LoQ 구간은 최종 판정을 Pass / Fail / 판정 불가로 바꿔 쓰고
    (동등→Pass, 미결·차이→Fail 사유 LoQ, 그 밖→판정 불가 사유 LoQ 판정 불가), die 부족 구간은 판정 불가다.
    그 밖은 POR 회차마다 med_shift 와 sigma_ratio 가 기준을 넘는지 보고, 기준과 같은 값은 통과다."""
    if _text(row.get("zone")) in LOQ_ZONES:
        return _loq_verdict_b(row)
    if _text(row.get("zone")) == "die 부족":
        return "판정 불가", "die 부족"
    if n_runs <= 0:
        return "판정 불가", "값 없음"
    shift_fail = sigma_fail = missing = False
    for k in range(1, n_runs + 1):
        shift = _num(row.get(f"med_shift_POR{k}"))
        sigma = _num(row.get(f"sigma_ratio_POR{k}"))
        if math.isnan(shift) or math.isnan(sigma):
            missing = True
        if not math.isnan(shift) and shift > LEGACY_SHIFT_LIMIT:
            shift_fail = True
        if not math.isnan(sigma) and sigma > LEGACY_SIGMA_LIMIT:
            sigma_fail = True
    if shift_fail or sigma_fail:
        if shift_fail and sigma_fail:
            reason = "shift / sigma"
        else:
            reason = "shift" if shift_fail else "sigma"
        return "Fail", reason
    if missing:
        return "판정 불가", "값 없음"
    return "Pass", ""


def legacy_verdict_log(row, n_runs: int, linear: tuple[str, str]) -> tuple[str, str, str]:
    """선형 Fail 인 log TOST ITEM 만 log 원데이터 통계로 다시 판정한다.
    LoQ 구간 ITEM 은 log 재판정하지 않고 선형 판정을 그대로 쓴다."""
    if _text(row.get("zone")) in LOQ_ZONES:
        return linear[0], linear[1], "linear"
    if linear[0] != "Fail" or _text(row.get("route")) != "log TOST":
        return linear[0], linear[1], "linear"
    shift_fail = sigma_fail = False
    missing = n_runs <= 0
    first_note = ""
    for k in range(1, n_runs + 1):
        shift = _num(row.get(f"med_shift_log_POR{k}"))
        sigma = _num(row.get(f"sigma_ratio_log_POR{k}"))
        if math.isnan(shift) or math.isnan(sigma):
            missing = True
        if not first_note:
            first_note = _text(row.get(f"raw_note_log_POR{k}"))
        if not math.isnan(shift) and shift > LEGACY_SHIFT_LIMIT:
            shift_fail = True
        if not math.isnan(sigma) and sigma > LEGACY_SIGMA_LIMIT:
            sigma_fail = True
    if shift_fail or sigma_fail:
        if shift_fail and sigma_fail:
            reason = "shift / sigma"
        else:
            reason = "shift" if shift_fail else "sigma"
        return "Fail", reason, "log"
    if missing:
        return "Fail", f"{linear[1]} (log 재판정 불가: {first_note})", "linear"
    return "Pass", "", "log"


def verdict_b(row, legacy_log) -> tuple[str, str]:
    """방식 B 표시 판정: LoQ 구간은 동등만 Pass, 미결·차이는 Fail로 바꾼다."""
    if _text(row.get("zone")) in LOQ_ZONES:
        return _loq_verdict_b(row)
    return legacy_log[0], legacy_log[1]


def judged_by_b(row, basis) -> str:
    """방식 B 표시 근거를 LoQ, die 부족, shift·sigma log·선형으로 정리한다."""
    if _text(row.get("zone")) in LOQ_ZONES:
        return "LoQ"
    if _text(row.get("zone")) == "die 부족":
        return "die 부족"
    if _text(basis) == "log":
        return "shift·sigma log"
    return "shift·sigma 선형"


def _meas_values(row: dict, levels: dict | None) -> dict:
    """실제 측정 단위 열 여섯 개. 파일 값 = 원측정값 × CALCVAL 이므로 원측정 단위는 파일 값 / CALCVAL."""
    info = None if levels is None else levels.get(str(row["ITEM"]).strip())
    c = info.calcval if info is not None and info.calcval else None
    out = {"calcval": math.nan if c is None else c, "center_meas": math.nan, "ci_low_meas": math.nan,
           "ci_high_meas": math.nan, "delta_meas": math.nan, "meas_note": ""}
    if levels is None:
        note = "--level 없음"
    elif info is None:
        note = "level.csv에 ITEM 없음"
    elif info.derived:
        note = "변형(DERIVED=Y)"
    elif c is None:
        note = "CALCVAL 없음"
    else:
        note = None
    if note is not None:
        out["meas_note"] = note
        return out
    center, lo, hi, delta = (_num(row.get(k)) for k in ("center", "ci_low", "ci_high", "delta"))
    out["center_meas"] = center / c
    low_meas, high_meas = lo / c, hi / c
    if math.isfinite(low_meas) and math.isfinite(high_meas):
        low_meas, high_meas = min(low_meas, high_meas), max(low_meas, high_meas)
    out["ci_low_meas"], out["ci_high_meas"] = low_meas, high_meas
    out["delta_meas"] = delta / abs(c)
    out["meas_note"] = "" if math.isfinite(center) else "center 없음"
    return out


def make_table(items: pd.DataFrame, raw: pd.DataFrame | None = None, anon: bool = False,
               levels: dict[str, por_doe_compare.ItemInfo] | None = None) -> pd.DataFrame:
    """items.csv 행 순서를 지켜 표를 만들고 raw_stats.csv 는 ITEM 으로 붙인다.
    levels 가 있으면 실제 측정 단위 열(MEAS_COLUMNS)을 채운다."""
    items = items.copy().reset_index(drop=True)
    raw_columns = raw_stats_module.column_names(_n_runs(items))[1:] if raw is None else [c for c in raw.columns if c != "ITEM"]
    if raw is None:
        raw = pd.DataFrame({"ITEM": pd.Series(dtype=str), **{c: pd.Series(dtype=float) for c in raw_columns}})
    merged = items.merge(raw, on="ITEM", how="left", sort=False, validate="one_to_one", suffixes=("", "_raw_stats"))
    n_runs = _n_runs(items)
    always = {"data_type", "judged_by", "delta_pct", "verdict_legacy", "verdict_legacy_reason",
              "verdict_legacy_log", "verdict_legacy_log_reason", "verdict_legacy_basis",
              "verdict_b", "verdict_b_reason", "judged_by_b"}
    present = [c for c in ITEM_COLUMNS if c in always or c in MEAS_COLUMNS or c in items.columns]
    records = []
    namer = Namer(items, anon)
    for number, row in enumerate(merged.to_dict("records"), 1):
        zone = _text(row.get("zone"))
        out = {"row": number, "ITEM": namer.label(row["ITEM"])}
        meas = _meas_values(row, levels)
        legacy = legacy_verdict(row, n_runs)
        legacy_log = legacy_verdict_log(row, n_runs, legacy)
        legacy_b = verdict_b(row, legacy_log)
        for col in ITEM_COLUMNS:
            if col == "data_type":
                out[col] = "LoQ" if zone in LOQ_ZONES else zone
            elif col == "judged_by":
                out[col] = judged_by(row)
            elif col == "delta_pct":
                out[col] = pct_of_median(row.get("delta"), row.get("por_median"))
            elif col == "verdict_legacy":
                out[col] = legacy[0]
            elif col == "verdict_legacy_reason":
                out[col] = legacy[1]
            elif col == "verdict_legacy_log":
                out[col] = legacy_log[0]
            elif col == "verdict_legacy_log_reason":
                out[col] = legacy_log[1]
            elif col == "verdict_legacy_basis":
                out[col] = legacy_log[2]
            elif col == "verdict_b":
                out[col] = legacy_b[0]
            elif col == "verdict_b_reason":
                out[col] = legacy_b[1]
            elif col == "judged_by_b":
                out[col] = judged_by_b(row, legacy_log[2])
            elif col in MEAS_COLUMNS:
                out[col] = meas[col]
            elif col in items.columns:
                out[col] = row.get(col)
        out.update({col: row.get(col, np.nan) for col in raw_columns})
        records.append({key: _anon_text(value, namer, anon) for key, value in out.items()})
    return pd.DataFrame(records, columns=["row", "ITEM", *present, *raw_columns])


def legacy_overall(legacy_counts: dict) -> str:
    """방식 B 전체 판정: Fail 이 1개라도 있으면 Fail, 아니면 Pass. LoQ 미결·차이도 Fail 이며 판정 불가는 Fail 이 아니다."""
    return "Fail" if legacy_counts.get("Fail", 0) else "Pass"


def summarize(table: pd.DataFrame) -> dict:
    """표의 최종 판정과 LoQ 구간을 센다. 판정 규칙을 새로 만들지 않는다."""
    records = table.to_dict("records")
    verdict_counts = {verdict: sum(_text(r.get("verdict_final")) == verdict for r in records) for verdict in VERDICTS}
    in_loq = [r for r in records if _text(r.get("zone")) in LOQ_ZONES]
    labels = [_text(r.get("judged_by")) for r in in_loq]
    loq = {
        "n_items": len(in_loq),
        "동등": sum(_text(r.get("verdict_final")) == "동등" for r in in_loq),
        "TOST로 동등": labels.count("TOST"),
        "LoQ 규칙으로 동등": labels.count("LoQ 규칙"),
        "판정 길": sum(label.startswith("판정 길(") for label in labels),
        "미결": sum(_text(r.get("verdict_final")) == "미결" for r in in_loq),
        "차이": sum(_text(r.get("verdict_final")) == "차이" for r in in_loq),
    }
    if verdict_counts["차이"]:
        overall = "차이"
    elif verdict_counts["미결"]:
        overall = "미결"
    elif verdict_counts["동등"]:
        overall = "동등"
    else:
        overall = "판정 없음"
    legacy_column = "verdict_legacy_log" if "verdict_legacy_log" in table.columns else "verdict_legacy"
    legacy_counts_r13 = {v: sum(_text(r.get(legacy_column)) == v for r in records) for v in LEGACY_VERDICTS}
    legacy_counts = {v: sum(_text(r.get("verdict_b")) == v for r in records)
                     for v in ("Pass", "Fail", "판정 불가")}
    legacy_counts_linear = {v: sum(_text(r.get("verdict_legacy")) == v for r in records) for v in LEGACY_VERDICTS}
    legacy_fail_reasons = {reason: sum(_text(r.get("verdict_b")) == "Fail"
                                       and _text(r.get("verdict_b_reason")) == reason for r in records)
                           for reason in ("shift", "sigma", "shift / sigma", "LoQ")}
    legacy_log_rejudged = sum(_text(r.get("verdict_legacy_basis")) == "log" for r in records)
    legacy_log_fail_to_pass = sum(_text(r.get("verdict_legacy_basis")) == "log"
                                  and _text(r.get("verdict_legacy")) == "Fail"
                                  and _text(r.get("verdict_legacy_log")) == "Pass" for r in records)
    return {"verdict_counts": verdict_counts, "loq": loq, "overall": overall,
            "overall_rule": OVERALL_RULE, "loq_headline": [], "loq_headline_b": [],
            "legacy_counts": legacy_counts, "legacy_counts_r13": legacy_counts_r13,
            "legacy_fail_reasons": legacy_fail_reasons,
            "legacy_counts_linear": legacy_counts_linear, "legacy_log_rejudged": legacy_log_rejudged,
            "legacy_log_fail_to_pass": legacy_log_fail_to_pass,
            "legacy_overall": legacy_overall(legacy_counts),
            "legacy_flier": legacy_flier(table)}


def legacy_flier(table: pd.DataFrame) -> dict:
    """방식 B 원데이터 통계의 선형 4.5σ flier 제거 수: flier 가 있는 ITEM 수와 뺀 값 수. log 는 세지 않는다."""
    columns = [c for c in table.columns if c == "n_flier_DOE" or re.fullmatch(r"n_flier_POR\d+", str(c))]
    if not columns or table.empty:
        return {"items": 0, "values": 0}
    per_row = table[columns].apply(pd.to_numeric, errors="coerce").fillna(0).sum(axis=1)
    return {"items": int((per_row > 0).sum()), "values": int(per_row.sum())}


def legacy_flier_line(flier: dict) -> str:
    """요약 방식 B 머리말에 붙는 flier 제거 한 줄."""
    if not flier.get("values"):
        return "4.5σ flier 제거: 없음"
    return f"4.5σ flier 제거: ITEM {flier['items']:,}개에서 값 {flier['values']:,}개 (선형 기준)"


def _json_value(value):
    if isinstance(value, np.generic):
        value = value.item()
    if value is None or value is pd.NA or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return value


def _write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def write_reports(out: Path, anon: bool = False,
                  levels: dict[str, por_doe_compare.ItemInfo] | None = None) -> tuple[pd.DataFrame, dict]:
    items = _read_csv(out / "items.csv")
    raw_path = out / "raw_stats.csv"
    raw = _read_csv(raw_path) if raw_path.is_file() else None
    if raw is None:
        print(f"경고: {raw_path} 가 없어 원데이터 통계 열을 빈 칸으로 둡니다.", file=sys.stderr)
    table = make_table(items, raw, anon=anon, levels=levels)
    summary = summarize(table)
    if (out / "loq" / "loq_items.csv").is_file():
        namer = Namer(items, anon)
        book = loq_check.load(out)
        summary["loq_headline"] = [_anon_text(line, namer, anon) for line in book.headline_lines()]
        summary["loq_headline_b"] = [_anon_text(line, namer, anon) for line in book.headline_lines_b()]
    summary["loq_headline_b"] = [*summary.get("loq_headline_b", []), legacy_flier_line(summary["legacy_flier"])]
    folder = out / ("report_anon" if anon else "report")
    folder.mkdir(parents=True, exist_ok=True)
    table.to_csv(folder / "table.csv", index=False, encoding="utf-8-sig")
    simple_xlsx.write(folder / "table.xlsx", [("ITEM 표", table, ())])
    _write_json(folder / "table.json", {"cols": list(table.columns),
                                       "rows": [[_json_value(v) for v in row] for row in table.itertuples(index=False, name=None)]})
    _write_json(folder / "summary.json", summary)
    print(f"report v2 데이터: {folder}")
    return table, summary


def _page(title: str, current: str, body: str, scripts: list[str]) -> str:
    pages = (("index.html", "요약"), ("table.html", "ITEM 표"), ("analysis.html", "ITEM 분석"))
    nav_parts = []
    for href, label in pages:
        current_attr = ' aria-current="page"' if href == current else ""
        nav_parts.append(f'<a href="{href}"{current_attr}>{label}</a>')
    nav = "".join(nav_parts)
    script_tags = "".join(f'<script defer src="{src}"></script>\n' for src in scripts)
    return f'''<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="stylesheet" href="assets/report.css">
{script_tags}</head>
<body>
<header class="top"><a class="brand" href="index.html">DC 리포트</a><span>{html.escape(title)}</span></header>
<nav class="side" aria-label="리포트 페이지"><p class="nav-h">리포트</p>{nav}</nav>
{body}
</body>
</html>
'''


def _summary_html(summary: dict) -> str:
    overall = html.escape(_text(summary["overall"]))
    rule = html.escape(_text(summary["overall_rule"]))
    counts = "".join(f'<div class="count-card"><dt>{html.escape(v)}</dt><dd>{summary["verdict_counts"].get(v, 0)}</dd></div>'
                     for v in VERDICTS)
    legacy_counts = summary.get("legacy_counts", {})
    legacy = "".join(f'<div class="count-card"><dt>{html.escape(v)}</dt><dd>{legacy_counts.get(v, 0)}</dd></div>'
                     for v in ("Pass", "Fail", "판정 불가"))
    legacy_overall_text = html.escape(_text(summary.get("legacy_overall", legacy_overall(summary.get("legacy_counts", {})))))
    legacy_rule = html.escape(LEGACY_OVERALL_RULE)
    n_undecided = summary.get("legacy_counts", {}).get("판정 불가", 0)
    reasons = summary.get("legacy_fail_reasons", {})
    reason_a, reason_b, reason_c = (
        reasons.get(r, 0) for r in ("shift", "sigma", "shift / sigma"))
    reason_loq = reasons.get("LoQ", 0)
    legacy_log_rejudged = summary.get("legacy_log_rejudged", 0)
    legacy_log_fail_to_pass = summary.get("legacy_log_fail_to_pass", 0)
    loq = summary["loq"]
    loq_pass = loq.get("동등", sum(loq.get(key, 0) for key in ("TOST로 동등", "LoQ 규칙으로 동등", "판정 길")))
    loq_pending, loq_diff = loq.get("미결", 0), loq.get("차이", 0)
    loq_rows = "".join(f'<div class="count-card"><dt>{html.escape(label)}</dt><dd>{loq.get(key, 0)}</dd></div>'
                       for key, label in (("TOST로 동등", "TOST로 동등"), ("LoQ 규칙으로 동등", "LoQ 규칙으로 동등"),
                                          ("판정 길", "판정 길"), ("미결", "미결"), ("차이", "차이")))
    loq_b_counts = {"LoQ Pass": loq_pass, "LoQ Fail": loq_pending + loq_diff,
                    "LoQ 판정 불가": loq["n_items"] - loq_pass - loq_pending - loq_diff}
    loq_b_rows = "".join(f'<div class="count-card"><dt>{html.escape(label)}</dt><dd>{count}</dd></div>'
                         for label, count in loq_b_counts.items())
    headlines = "".join(f"<li>{html.escape(_text(line))}</li>" for line in summary["loq_headline"])
    if not headlines:
        headlines = "<li>LoQ 점검 요약이 없습니다.</li>"
    headlines_b = "".join(f"<li>{html.escape(_text(line))}</li>" for line in summary.get("loq_headline_b", []))
    if not headlines_b:
        headlines_b = "<li>LoQ 점검 요약이 없습니다.</li>"
    return f'''<main class="page">
<div class="mode-a" id="mode-a-overall"><h1 class="overall">전체 판정: {overall}</h1>
<p class="overall-rule">{rule}</p></div>
<div class="mode-b" id="mode-b-overall"><h1 class="overall">전체 판정: {legacy_overall_text}</h1>
<p class="overall-rule">{legacy_rule} (판정 불가 {n_undecided}개)</p></div>
<div class="verdict-mode" id="verdict-mode" role="radiogroup" aria-label="판정 방식"><label><input type="radio" name="verdict-mode" value="A" checked> 방식 A (현재: TOST·LoQ)</label><label><input type="radio" name="verdict-mode" value="B"> 방식 B (기존식: shift·sigma)</label></div>
<section class="mode-a" id="mode-a-cards"><h2>최종 판정</h2><dl class="card-grid">{counts}</dl></section>
<section class="mode-b" id="mode-b-cards"><h2>기존식 판정 (방식 B)</h2><dl class="card-grid">{legacy}</dl><p class="legacy-reasons">Fail 사유: shift {reason_a} · sigma {reason_b} · shift / sigma {reason_c} · LoQ Fail {reason_loq}</p><p class="legacy-log-rejudged">log 재판정: {legacy_log_rejudged}개 (Fail→Pass {legacy_log_fail_to_pass}개)</p><p class="legacy-loq-converted">LoQ 항목: Pass {loq_pass} · Fail {loq_pending + loq_diff} (방식 A 의 LoQ 판정을 Pass/Fail 로 바꿈)</p></section>
<section class="mode-a"><h2>LoQ 구간 ({loq["n_items"]} ITEM)</h2><dl class="card-grid">{loq_rows}</dl></section>
<section class="mode-b"><h2>LoQ 구간 ({loq["n_items"]} ITEM)</h2><dl class="card-grid">{loq_b_rows}</dl></section>
<section class="mode-a"><h2>LoQ 점검</h2><ul class="headline">{headlines}</ul></section>
<section class="mode-b"><h2>LoQ 점검</h2><ul class="headline">{headlines_b}</ul></section>
</main>'''


TABLE_BODY = '''<main class="page page-wide">
<h1>ITEM 표</h1>
<div id="dc-error" class="dc-error" role="alert" hidden></div>
<div class="table-tools" aria-label="표 필터">
<div class="menu" role="group" aria-label="LoQ 필터"><button type="button" data-filter="all" aria-pressed="true">전체</button><button type="button" data-filter="loq" aria-pressed="false">LoQ만</button><button type="button" data-filter="not-loq" aria-pressed="false">LoQ 아님</button></div>
<div class="verdict-mode" id="verdict-mode" role="radiogroup" aria-label="판정 방식"><label><input type="radio" name="verdict-mode" value="A" checked> 방식 A (현재: TOST·LoQ)</label><label><input type="radio" name="verdict-mode" value="B"> 방식 B (기존식: shift·sigma)</label></div>
<a class="download" href="table.xlsx" download>엑셀 내려받기 (.xlsx, 전체 {n_rows}행)</a>
<label>ITEM 검색 <input id="table-search" type="search" autocomplete="off"></label>
<strong id="table-count" aria-live="polite"></strong>
</div>
<div class="table-panels">
<details class="table-panel" id="verdict-panel"><summary>판정 필터</summary><div class="panel-body">{verdict_boxes}</div></details>
<details class="table-panel" id="column-panel"><summary>열 설정 (<span id="col-count">{col_count}</span>)</summary><div class="panel-body"><div class="panel-buttons"><button type="button" id="cols-all">전체 켜기</button><button type="button" id="cols-default">기본값 복원</button></div><div id="column-list" class="column-list"></div></div></details>
</div>
<p class="hint">열 머리글을 누륵면 정렬합니다. 행을 누륵면 ITEM 분석으로 이동합니다.</p>
<div class="dc-table-scroll"><div id="dc-table-head" class="dc-grid dc-head"></div><div id="dc-viewport"><div id="dc-spacer"><div id="dc-rows"></div></div></div></div>
</main>'''


def _report_column_docs(columns) -> dict[str, dict[str, str]]:
    """table.js 의 실제 열에 맞춘 설명. {k} 자리에는 실제 POR 회차 번호를 넣는다."""
    docs = {}
    for column in columns:
        column = str(column)
        doc = columns_doc.doc_for("report/table.csv", column)
        if doc is None:
            continue
        match = None
        if "{k}" in doc.column:
            pattern = re.escape(doc.column).replace(re.escape("{k}"), r"(\d+)")
            match = re.fullmatch(pattern, column)
        k = match.group(1) if match else ""
        docs[column] = {"name": doc.easy_name.replace("{k}", k),
                        "desc": doc.meaning.replace("{k}", k),
                        "formula": doc.formula.replace("{k}", k)}
    return docs


def _verdict_boxes_html(table: pd.DataFrame) -> str:
    boxes = []
    for v in VERDICTS:
        n = int((table["verdict_final"] == v).sum()) if "verdict_final" in table.columns else 0
        boxes.append(f'<label><input type="checkbox" name="verdict" value="{html.escape(v)}" checked> '
                     f'{html.escape(v)} ({n})</label>')
    return "".join(boxes)


def _column_docs_html(col_docs: dict[str, dict[str, str]]) -> str:
    fixed = (
        "median shift = |median_ref − median_com| / σ_ref (ref = POR 회차, com = DOE)",
        "sigma ratio = σ_com / σ_ref",
        "ms3 limit = 3 · σ_ref (기존 median shift 3 기준 리밋, 원 단위)",
        "ms3 limit % = 3 · σ_ref / |median_ref| × 100 (median_ref = 0 이면 빈 칸)",
        "σ = 표본 표준편차(n−1)",
        "4.5σ flier 제거 후 (평균±4.5σ, 그룹별 1회): 원 중앙값·표본 표준편차·median shift·sigma ratio·ms3 limit 는 die 를 맞추지 않고, ITEM × 그룹(POR 회차, DOE)마다 평균±4.5σ 밖 값을 한 번 뺀 원데이터로 계산 (n_raw 는 빼기 전 개수, 뺀 개수는 n_flier 열)",
    )
    fixed_html = "".join(f"<li>{html.escape(sentence)}</li>" for sentence in fixed)
    fixed_html += (f'<li class="mode-a">{html.escape(OVERALL_RULE)}</li>'
                   f'<li class="mode-b">{html.escape(LEGACY_OVERALL_RULE)}</li>')
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(column)}</td><td>{html.escape(doc['name'])}</td>"
        f"<td>{html.escape(doc['desc'])}</td><td>{html.escape(doc['formula'])}</td>"
        "</tr>"
        for column, doc in col_docs.items()
    )
    return ('<section id="col-docs" class="col-docs"><h2>열 설명</h2>'
            f"<ul>{fixed_html}</ul>"
            '<table><thead><tr><th>열</th><th>쉬운 이름</th><th>뜻</th><th>식</th></tr></thead>'
            f"<tbody>{rows}</tbody></table></section>")


ANALYSIS_BODY = '''<main class="page">
<h1>ITEM 분석</h1>
<div id="dc-error" class="dc-error" role="alert" hidden></div>
<div class="verdict-mode" id="verdict-mode" role="radiogroup" aria-label="판정 방식"><label><input type="radio" name="verdict-mode" value="A" checked> 방식 A (현재: TOST·LoQ)</label><label><input type="radio" name="verdict-mode" value="B"> 방식 B (기존식: shift·sigma)</label></div>
<form id="analysis-search" class="analysis-search"><label>ITEM 검색 <input id="analysis-query" type="search" autocomplete="off"></label><button type="submit">첫 항목 열기</button></form>
<section id="item-detail" aria-live="polite"></section>
<section class="charts" aria-label="ITEM 차트"><div id="chart-scatter-lin" class="chart-slot">ITEM 원데이터를 읽는 중</div><div id="chart-scatter-log" class="chart-slot">ITEM 원데이터를 읽는 중</div><div id="chart-box" class="chart-slot">ITEM 원데이터를 읽는 중</div><div id="chart-ci" class="chart-slot">ITEM 원데이터를 읽는 중</div></section>
</main>'''


def _write_js(path: Path, name: str, value) -> None:
    path.write_text(f"window.{name} = {json.dumps(value, ensure_ascii=False, allow_nan=False)};\n", encoding="utf-8")


def _init_worker() -> None:
    matplotlib.use("Agg")
    fail_evidence.configure_font()


def _plot_one(task) -> tuple[int, str | None]:
    row_number, rows, srow, path = task
    try:
        item_view.plot_item_view(rows, srow, path)
    except Exception as e:
        path.unlink(missing_ok=True)
        return row_number, f"{type(e).__name__}: {e}"
    return row_number, None


def _write_item_images(table: pd.DataFrame, items: pd.DataFrame, groups: dict, folder: Path,
                       mode: str, anon: bool, jobs: int) -> list[int]:
    """선택한 ITEM을 fail_evidence와 같은 rows/srow 형태로 item_view에 넘긴다."""
    wanted = {"차이"} if mode == "fail" else {"차이", "미결"} if mode == "fail+pending" else set(VERDICTS)
    records = [row for row in table.to_dict("records") if _text(row.get("verdict_final")) in wanted]
    image_dir = folder / "img"
    tasks = []
    if records:
        image_dir.mkdir(parents=True, exist_ok=True)
        namer = Namer(items, anon)
        fail_evidence.configure_font()
    for record in records:
        row_number = int(record["row"])
        raw_item = items.iloc[row_number - 1]["ITEM"]
        rows = groups.get(raw_item)
        if rows is None or rows.empty:
            print(f"경고: {raw_item} 의 원데이터가 없어 정적 그림을 만들지 않았습니다.", file=sys.stderr)
            continue
        summary = fail_evidence.item_summary(items, str(raw_item).strip(), None)
        if summary.empty:
            print(f"경고: {raw_item} 의 items.csv 행이 없어 정적 그림을 만들지 않았습니다.", file=sys.stderr)
            continue
        srow = summary.iloc[0].to_dict()
        if anon:
            srow = {key: _anon_text(value, namer, True) for key, value in srow.items()}
            srow["ITEM"] = record["ITEM"]
        tasks.append((row_number, rows, srow, image_dir / f"i{row_number:05d}.png"))

    started = time.perf_counter()
    workers = 1 if jobs == 1 or len(tasks) <= 1 else min(jobs, len(tasks))
    results = []
    if workers == 1:
        results = [_plot_one(task) for task in tasks]
    else:
        try:
            context = multiprocessing.get_context("spawn")
            with concurrent.futures.ProcessPoolExecutor(max_workers=workers, mp_context=context,
                                                        initializer=_init_worker) as executor:
                chunksize = max(1, len(tasks) // (workers * 4))
                for result in executor.map(_plot_one, tasks, chunksize=chunksize):
                    results.append(result)
        except Exception as e:
            done = {row_number for row_number, _ in results}
            remaining = [task for task in tasks if task[0] not in done]
            print(f"경고: 정적 그림 프로세스 풀 실패: {type(e).__name__}: {e}; "
                  f"남은 {len(remaining)}장을 순차로 다시 그립니다.", file=sys.stderr)
            results.extend(_plot_one(task) for task in remaining)

    image_rows = []
    failed = 0
    for task, (row_number, error) in zip(tasks, results):
        if error is None:
            image_rows.append(row_number)
        else:
            failed += 1
            print(f"경고: {task[2].get('ITEM')} 정적 그림 실패: {error}", file=sys.stderr)
    seconds = time.perf_counter() - started
    print(f"정적 그림 {len(image_rows)}장, 실패 {failed}장, {seconds:.2f}초 (jobs={workers})")
    return image_rows


def _write_pages(table: pd.DataFrame, summary: dict, out: Path, anon: bool, a: argparse.Namespace) -> None:
    """브라우저 페이지와 ITEM chunk 를 쓴다. 기존 CSV/JSON 작성과 분리한다."""
    folder = out / ("report_anon" if anon else "report")
    assets = folder / "assets"
    data = folder / "data"
    chunks_dir = data / "chunks"
    assets.mkdir(parents=True, exist_ok=True)
    chunks_dir.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parent
    for name in ("report.js", "report.css"):
        shutil.copyfile(root / "assets" / "report" / name, assets / name)
    for source, target in (("echarts.min.js", "echarts.min.js"), ("LICENSE", "echarts.LICENSE.txt"),
                           ("NOTICE", "echarts.NOTICE.txt")):
        try:
            shutil.copyfile(root / "assets" / "report" / "vendor" / source, assets / target)
        except FileNotFoundError:
            print(f"경고: vendor 파일 {source} 가 없어 복사하지 않았습니다.", file=sys.stderr)

    col_docs = _report_column_docs(table.columns)
    (folder / "index.html").write_text(_page("요약", "index.html", _summary_html(summary), []), encoding="utf-8")
    shown = int("ITEM" in table.columns) + sum(1 for c in TABLE_DEFAULT_COLUMNS if c != "ITEM" and c in table.columns)
    table_body = (TABLE_BODY.replace("</main>", _column_docs_html(col_docs) + "\n</main>", 1)
                  .replace("{n_rows}", str(len(table)))
                  .replace("{verdict_boxes}", _verdict_boxes_html(table))
                  .replace("{col_count}", f"{shown}/{len(table.columns)}"))
    (folder / "table.html").write_text(_page("ITEM 표", "table.html", table_body,
                                                ["data/table.js", "assets/report.js"]), encoding="utf-8")
    (folder / "analysis.html").write_text(_page("ITEM 분석", "analysis.html", ANALYSIS_BODY,
                                                   ["assets/echarts.min.js", "data/table.js", "data/index.js",
                                                    "assets/report.js"]), encoding="utf-8")

    has_raw = bool(a.por and a.doe)
    image_dir = folder / "img"
    if image_dir.exists():
        for old in image_dir.iterdir():
            if old.is_file() and re.fullmatch(r"i\d{5}\.png", old.name):
                old.unlink()

    wide = groups = items = None
    por_cols, units = [], {}
    image_rows = []
    if not has_raw:
        print("경고: --por/--doe 가 없어 ITEM 원데이터 chunk 를 만들지 않았습니다.", file=sys.stderr)
        if a.images != "none":
            print("경고: --por/--doe 가 없어 정적 그림도 만들지 않았습니다.", file=sys.stderr)
    else:
        items = _read_csv(out / "items.csv")
        # load_raw는 load_wide의 값에 blank·d 열을 더한 표다. chunk 값은 바뀌지 않는다.
        wide = fail_evidence.load_raw(a, items["ITEM"].astype(str).tolist())
        por_cols = [col for col in wide.columns if re.fullmatch(r"POR\d+", str(col))]
        if "UNIT" in items:
            units = items.drop_duplicates("ITEM").set_index("ITEM")["UNIT"].to_dict()
        groups = {item: group for item, group in wide.groupby("ITEM", sort=False)}
        if a.images != "none":
            image_rows = _write_item_images(table, items, groups, folder, a.images, anon, a.jobs)

    rows = [[_json_value(v) for v in row] for row in table.itertuples(index=False, name=None)]
    table_text = "window.__dcTable = " + json.dumps({
        "cols": list(table.columns), "rows": rows,
        "meta": {"name": folder.name, "anon": anon, "n_items": len(table), "chunk_size": CHUNK_SIZE,
                 "chunks": has_raw, "images": a.images, "img_rows": image_rows,
                 "log_bases": list(item_view.LOG_BASES), "overall": summary["overall"], "col_docs": col_docs,
                 "default_cols": list(TABLE_DEFAULT_COLUMNS),
                 "verdict_modes": {"A": {"column": "verdict_final", "values": list(VERDICTS),
                                         "default_cols": list(TABLE_DEFAULT_COLUMNS),
                                         "hide_cols": list(TABLE_B_ONLY_COLUMNS)},
                                   "B": {"column": "verdict_b", "values": ["Pass", "Fail", "판정 불가"],
                                         "default_cols": list(TABLE_B_DEFAULT_COLUMNS),
                                         "hide_cols": list(TABLE_A_ONLY_COLUMNS)}}},
    }, ensure_ascii=False, allow_nan=False) + ";\n"
    (data / "table.js").write_text(table_text, encoding="utf-8")
    if len(table_text.encode("utf-8")) > 5 * 1024 * 1024:
        print("경고: data/table.js 가 5 MB를 넘습니다. 첫 화면이 느려질 수 있습니다.", file=sys.stderr)

    for old in chunks_dir.iterdir():
        if re.fullmatch(r"c\d{5}\.js", old.name):
            old.unlink()
    index = {}
    if has_raw:
        die_cols = [key for key in a.key.split(",") if key != "ITEM"]
        value_cols = [*por_cols, "DOE"]
        chunk_lines = []
        for position, row in enumerate(table.to_dict("records")):
            key = str(row["row"])
            raw_item = items.iloc[position]["ITEM"]
            group = groups.get(raw_item)
            if group is None:
                die, values = [], []
            else:
                die = [[_json_value(v) for v in values_in] for values_in in
                       group[die_cols].itertuples(index=False, name=None)]
                values = [[_json_value(v) for v in values_in] for values_in in
                          group[value_cols].itertuples(index=False, name=None)]
            payload = {"key": key, "item": _json_value(row["ITEM"]), "unit": _json_value(units.get(raw_item)),
                       "cols": value_cols, "die": die, "v": values}
            chunk_lines.append(f"window.__dcItem[{json.dumps(key)}] = "
                               f"{json.dumps(payload, ensure_ascii=False, allow_nan=False)};\n")
            chunk_number = position // CHUNK_SIZE
            index[key] = chunk_number
            if len(chunk_lines) == CHUNK_SIZE or position == len(table) - 1:
                text = "window.__dcItem = window.__dcItem || {};\n" + "".join(chunk_lines)
                (chunks_dir / f"c{chunk_number:05d}.js").write_text(text, encoding="utf-8")
                chunk_lines = []
    _write_js(data / "index.js", "__dcIndex", index)
    print(f"report v2 브라우저 페이지: {folder / 'index.html'}")


def _add_optional_common_args(ap: argparse.ArgumentParser) -> None:
    """por_doe_compare.add_common_args 와 같되, 페이지만 만들 수 있게 선택으로 둔다."""
    ap.add_argument("--por", nargs="+", action="append", required=False,
                    help="POR 1회분. 회차마다 --por 를 따로")
    ap.add_argument("--doe", nargs="+", required=False, help="DOE 1회분")
    ap.add_argument("--r", type=float, default=0.05, help="허용폭 = r × |POR| + POR 회차 흔들림 (기본 0.05)")
    ap.add_argument("--level", help="item_info CSV: ITEM,LEVEL,CALCVAL,DERIVED. 장비 분해능·정확도와 blank 환산에 씀")
    ap.add_argument("--blank", nargs="*", default=[], help="blank 데이터. LoQ 하한으로만 씀")
    ap.add_argument("--blank-map", help="CSV ITEM,BLANK_ITEM. 없으면 같은 이름끼리 연결")
    ap.add_argument("--key", default="WAFERID,COORD_X_Y,ITEM")
    ap.add_argument("--encoding", default="auto")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("out_folder", type=Path)
    ap.add_argument("--anon", action="store_true")
    ap.add_argument("--images", choices=("fail", "fail+pending", "all", "none"), default="fail",
                    help="정적 PNG 범위: 차이만(기본), 차이+미결, 전체, 만들지 않음")
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1,
                    help="정적 PNG 를 만들 프로세스 수 (1 이면 순차)")
    _add_optional_common_args(ap)
    a = ap.parse_args(argv)
    if a.jobs < 1:
        ap.error("--jobs 는 1 이상이어야 합니다")
    if bool(a.por) != bool(a.doe):
        ap.error("--por 와 --doe 는 함께 주거나 함께 생략해야 합니다")
    levels = por_doe_compare.load_levels(a.level, a.encoding) if a.level else None
    table, summary = write_reports(a.out_folder, anon=a.anon, levels=levels)
    _write_pages(table, summary, a.out_folder, a.anon, a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
