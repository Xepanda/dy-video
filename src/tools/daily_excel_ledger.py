# -*- coding: utf-8 -*-
"""
daily_excel_ledger.py - 每日商品与产出视频 Excel 自动追加台账工具 (V3.6)
==========================================================================
面向 AI Agent 的原子化记录与查询工具：
  1. 每次视频通过双层 QC 并签署 `deliver` 后，自动将商品信息、来源账号、素材概况、
     成片/3:4 封面路径、质检结论、字幕校对摘要与手机清理状态追加写入 Excel；
  2. 支持同商品产出多条视频：以 `(日期, SKU编码, 成片文件名)` 为唯一幂等键，
     同文件重跑则原地更新，不同版本（如 `_v1.mp4` / `_v2.mp4`）各自成行；
  3. 支持原子落盘（写 `.tmp.xlsx` 后 `os.replace`）与表格样式自动排版；
  4. 提供 `--list` / `--check-sku` 查询能力，方便 AI Agent 每日选品前读取历史记录去重。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

DEFAULT_EXCEL_PATH = os.path.join(PROJECT_ROOT, "workspace", "daily_production_ledger.xlsx")
SHEET_NAME = "每日产品产出记录"

EXCEL_COLUMNS: List[tuple] = [
    ("date", "日期", 13),
    ("sku_id", "SKU编码", 14),
    ("product_name", "商品名称", 28),
    ("category", "品类", 12),
    ("source_account", "素材来源账号", 14),
    ("source_videos", "原始素材文件", 32),
    ("source_total_sec", "素材总时长(s)", 14),
    ("video_filename", "成片文件名", 34),
    ("video_duration_sec", "成片时长(s)", 13),
    ("playback_speed", "倍速", 9),
    ("cover_filename", "封面文件(3:4)", 34),
    ("selling_points", "核心卖点与发布摘要", 36),
    ("product_url", "商品链接", 30),
    ("technical_qc", "技术QC", 10),
    ("editorial_qc", "内容QC", 10),
    ("review_notes", "导演审片与字幕校对备注", 34),
    ("phone_cleaned", "手机清理状态", 14),
    ("video_path", "成片路径", 44),
    ("cover_path", "封面路径", 44),
    ("recorded_at", "记录时间", 20),
]


def _ensure_openpyxl():
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        return openpyxl, Alignment, Border, Font, PatternFill, Side
    except ImportError as e:
        raise RuntimeError("缺少 openpyxl 依赖，请执行 `pip install openpyxl` 后重试") from e


def _open_or_create_workbook(excel_path: str):
    openpyxl, Alignment, Border, Font, PatternFill, Side = _ensure_openpyxl()
    if os.path.isfile(excel_path):
        wb = openpyxl.load_workbook(excel_path)
        if SHEET_NAME in wb.sheetnames:
            ws = wb[SHEET_NAME]
        else:
            ws = wb.create_sheet(title=SHEET_NAME)
            _init_header_row(ws)
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = SHEET_NAME
        _init_header_row(ws)
    return wb, ws


def _init_header_row(ws: Any) -> None:
    _, Alignment, Border, Font, PatternFill, Side = _ensure_openpyxl()
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
    thin_side = Side(style="thin", color="D9D9D9")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    for col_idx, (_, title, width) in enumerate(EXCEL_COLUMNS, 1):
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
        col_letter = ws.cell(row=1, column=col_idx).column_letter
        ws.column_dimensions[col_letter].width = width
    ws.row_dimensions[1].height = 26
    ws.freeze_panes = "A2"


def _style_data_row(ws: Any, row_idx: int) -> None:
    _, Alignment, Border, Font, PatternFill, Side = _ensure_openpyxl()
    alt_fill = PatternFill(start_color="F5F8FC", end_color="F5F8FC", fill_type="solid")
    pass_font = Font(name="Microsoft YaHei", size=10, bold=True, color="1E7E34")
    fail_font = Font(name="Microsoft YaHei", size=10, bold=True, color="C82333")
    base_font = Font(name="Microsoft YaHei", size=10, color="1F2328")
    thin_side = Side(style="thin", color="E2E6EA")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    for col_idx, (key, _, _) in enumerate(EXCEL_COLUMNS, 1):
        cell = ws.cell(row=row_idx, column=col_idx)
        val_str = str(cell.value or "")
        if key in ("technical_qc", "editorial_qc"):
            cell.font = pass_font if "PASS" in val_str.upper() else (fail_font if "FAIL" in val_str.upper() or "BLOCK" in val_str.upper() else base_font)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        elif key in ("date", "sku_id", "playback_speed", "video_duration_sec", "source_total_sec", "phone_cleaned"):
            cell.font = base_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        else:
            cell.font = base_font
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        if row_idx % 2 == 1:
            cell.fill = alt_fill
        cell.border = border
    ws.row_dimensions[row_idx].height = 24


def append_product_record(
    record: Dict[str, Any],
    *,
    excel_path: str = DEFAULT_EXCEL_PATH,
) -> Dict[str, Any]:
    """向 Excel 台账幂等追加或更新一条产品视频产出记录（按 日期+SKU+成片文件名 去重）。"""
    abs_excel = os.path.abspath(excel_path)
    os.makedirs(os.path.dirname(abs_excel), exist_ok=True)
    wb, ws = _open_or_create_workbook(abs_excel)

    norm_rec = dict(record)
    norm_rec.setdefault("date", time.strftime("%Y-%m-%d"))
    norm_rec.setdefault("recorded_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    if norm_rec.get("video_path") and not norm_rec.get("video_filename"):
        norm_rec["video_filename"] = os.path.basename(str(norm_rec["video_path"]))
    if norm_rec.get("cover_path") and not norm_rec.get("cover_filename"):
        norm_rec["cover_filename"] = os.path.basename(str(norm_rec["cover_path"]))

    key_date = str(norm_rec.get("date") or "").strip()
    key_sku = str(norm_rec.get("sku_id") or "").strip().upper()
    key_vfn = str(norm_rec.get("video_filename") or "").strip()

    # 动态从 EXCEL_COLUMNS 定位唯一键列号，避免未来调列导致去重错位
    col_index_by_key = {k: idx for idx, (k, _, _) in enumerate(EXCEL_COLUMNS, 1)}
    date_col = col_index_by_key["date"]
    sku_col = col_index_by_key["sku_id"]
    vfn_col = col_index_by_key["video_filename"]

    # 查找是否已有相同 (日期, SKU, 成片文件名) 行
    target_row: Optional[int] = None
    action = "APPENDED"
    for r in range(2, ws.max_row + 1):
        r_date = str(ws.cell(row=r, column=date_col).value or "").strip()
        r_sku = str(ws.cell(row=r, column=sku_col).value or "").strip().upper()
        r_vfn = str(ws.cell(row=r, column=vfn_col).value or "").strip()
        if r_date == key_date and r_sku == key_sku and r_vfn == key_vfn:
            target_row = r
            action = "UPDATED"
            break

    if target_row is None:
        target_row = max(2, ws.max_row + 1)

    for col_idx, (field_key, _, _) in enumerate(EXCEL_COLUMNS, 1):
        val = norm_rec.get(field_key, "")
        if isinstance(val, list):
            val = "；".join(str(x) for x in val if str(x).strip())
        ws.cell(row=target_row, column=col_idx, value=val)

    _style_data_row(ws, target_row)
    last_col_letter = ws.cell(row=1, column=len(EXCEL_COLUMNS)).column_letter
    ws.auto_filter.ref = f"A1:{last_col_letter}{ws.max_row}"

    tmp_path = f"{abs_excel}.tmp.xlsx"
    wb.save(tmp_path)
    wb.close()
    try:
        os.replace(tmp_path, abs_excel)
    except PermissionError as e:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise PermissionError(
            f"无法写入 Excel 台账（文件可能正被 Excel/WPS 占用，请先关闭后重试）: {abs_excel}"
        ) from e

    return {
        "status": action,
        "excel_path": abs_excel,
        "sheet_name": SHEET_NAME,
        "row_index": target_row,
        "total_rows": ws.max_row - 1,
        "date": key_date,
        "sku_id": key_sku,
        "video_filename": key_vfn,
    }


def append_from_delivered_run(
    work_dir: str,
    *,
    excel_path: str = DEFAULT_EXCEL_PATH,
    publish_video_path: Optional[str] = None,
    publish_cover_path: Optional[str] = None,
    source_account: Optional[str] = None,
    phone_cleaned: Optional[str] = None,
    review_notes: Optional[str] = None,
    date_str: Optional[str] = None,
) -> Dict[str, Any]:
    """从已完成 `deliver` 的运行目录提取全部真实元数据与 QC 结论，追加记录至每日 Excel 台账。"""
    abs_work = os.path.abspath(work_dir)
    ctx_path = os.path.join(abs_work, "run_context.json")
    if not os.path.isfile(ctx_path):
        raise FileNotFoundError(f"未找到 run_context.json: {ctx_path}")
    with open(ctx_path, "r", encoding="utf-8") as f:
        ctx = json.load(f)

    output_dir = str(ctx.get("output_dir") or "")
    deliv_path = os.path.join(output_dir, "delivery_manifest.json")
    if not os.path.isfile(deliv_path):
        raise FileNotFoundError(f"当前运行尚未完成正式交付签署（缺少 delivery_manifest.json）: {deliv_path}")
    with open(deliv_path, "r", encoding="utf-8") as f:
        deliv = json.load(f)

    prof: Dict[str, Any] = {}
    prof_path = os.path.join(abs_work, "product_profile.json")
    if os.path.isfile(prof_path):
        with open(prof_path, "r", encoding="utf-8") as f:
            prof = json.load(f)

    spec: Dict[str, Any] = {}
    spec_path = os.path.join(abs_work, "spec_snapshot.json")
    if os.path.isfile(spec_path):
        with open(spec_path, "r", encoding="utf-8") as f:
            spec = json.load(f)

    plan: Dict[str, Any] = {}
    plan_path = os.path.join(abs_work, "validated_plan.json")
    if os.path.isfile(plan_path):
        with open(plan_path, "r", encoding="utf-8") as f:
            plan = json.load(f)

    manifest: Dict[str, Any] = {}
    im_path = os.path.join(abs_work, "input_manifest.json")
    if os.path.isfile(im_path):
        with open(im_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

    # 尝试关联原始素材目录里的 product_meta.json 获取来源账号与手机清理状态
    raw_meta: Dict[str, Any] = {}
    raw_dir_hint = str(spec.get("raw_video_path") or ctx.get("materials_dir") or "")
    if raw_dir_hint and os.path.isfile(os.path.join(raw_dir_hint, "product_meta.json")):
        try:
            with open(os.path.join(raw_dir_hint, "product_meta.json"), "r", encoding="utf-8") as f:
                raw_meta = json.load(f)
        except Exception:
            raw_meta = {}

    tech_qc_status = "PASS" if deliv.get("qc_passed") else "FAIL"
    ed_qc_status = "PASS" if deliv.get("qc_passed") else "FAIL"
    tqc_path = deliv.get("technical_qc_path") or os.path.join(output_dir, "technical_qc.json")
    eqc_path = deliv.get("editorial_qc_path") or os.path.join(output_dir, "editorial_qc.json")
    if os.path.isfile(tqc_path):
        with open(tqc_path, "r", encoding="utf-8") as f:
            tech_qc_status = "PASS" if json.load(f).get("passed") else "FAIL"
    if os.path.isfile(eqc_path):
        with open(eqc_path, "r", encoding="utf-8") as f:
            eqc_d = json.load(f)
            ed_qc_status = "PASS" if eqc_d.get("passed") else "FAIL"

    src_list = manifest.get("source_videos") or []
    src_names = [os.path.basename(str(s.get("path") or "")) for s in src_list if s.get("path")]
    src_total_sec = round(
        sum(float(s.get("duration_sec") or s.get("duration_s") or s.get("duration") or 0.0) for s in src_list), 1
    )
    if src_total_sec <= 0 and raw_meta.get("downloaded_clips"):
        src_total_sec = round(
            sum(float(c.get("duration_sec") or 0.0) for c in (raw_meta.get("downloaded_clips") or []) if isinstance(c, dict)),
            1,
        )

    video_p = os.path.abspath(publish_video_path or deliv.get("video_path") or os.path.join(output_dir, "final.mp4"))
    cover_p = os.path.abspath(publish_cover_path or deliv.get("cover_path") or os.path.join(output_dir, "cover.jpg"))

    sub_repls = ((plan.get("subtitles") or {}).get("replacements") or {}) if isinstance(plan.get("subtitles"), dict) else {}
    auto_note = review_notes or (
        f"字幕校对 {len(sub_repls)} 处" + (f" ({', '.join(f'{k}->{v}' for k, v in list(sub_repls.items())[:4])})" if sub_repls else "")
        + f" | run_id={ctx.get('run_id')}"
    )

    cleaned_label = phone_cleaned
    if not cleaned_label:
        cleaned_cnt = int(raw_meta.get("phone_cleaned_count") or 0)
        cleaned_label = f"已清理({cleaned_cnt}段)" if cleaned_cnt > 0 else "待清理/未标记"

    prod_cfg = spec.get("product") or {}
    rec = {
        "date": date_str or time.strftime("%Y-%m-%d"),
        "sku_id": str(prof.get("sku_id") or prod_cfg.get("sku_id") or raw_meta.get("sku_id") or ctx.get("project_id") or "").upper(),
        "product_name": str(prof.get("name") or prod_cfg.get("name") or raw_meta.get("product_name") or "").strip(),
        "category": str(prof.get("category") or prod_cfg.get("category") or "女装"),
        "source_account": source_account or str(raw_meta.get("source_account_tab") or "主号"),
        "source_videos": " / ".join(src_names),
        "source_total_sec": src_total_sec,
        "video_filename": os.path.basename(video_p),
        "video_duration_sec": round(float(plan.get("total_expected_duration") or 0.0), 2),
        "playback_speed": float(plan.get("playback_speed") or 1.15),
        "cover_filename": os.path.basename(cover_p),
        "selling_points": "｜".join(str(x) for x in (prof.get("selling_points") or [])[:6]),
        "product_url": str(prod_cfg.get("product_url") or raw_meta.get("product_url") or ""),
        "technical_qc": tech_qc_status,
        "editorial_qc": ed_qc_status,
        "review_notes": auto_note,
        "phone_cleaned": cleaned_label,
        "video_path": video_p,
        "cover_path": cover_p,
    }
    return append_product_record(rec, excel_path=excel_path)


def query_ledger_records(
    *,
    excel_path: str = DEFAULT_EXCEL_PATH,
    sku_filter: Optional[str] = None,
    date_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """查询 Excel 台账中的历史产出记录，供 AI Agent 每日选品去重与复盘。"""
    abs_excel = os.path.abspath(excel_path)
    if not os.path.isfile(abs_excel):
        return {
            "exists": False,
            "excel_path": abs_excel,
            "total_rows": 0,
            "skus": [],
            "records": [],
        }
    openpyxl, *_ = _ensure_openpyxl()
    wb = openpyxl.load_workbook(abs_excel, read_only=True)
    if SHEET_NAME not in wb.sheetnames:
        wb.close()
        return {"exists": True, "excel_path": abs_excel, "total_rows": 0, "skus": [], "records": []}
    ws = wb[SHEET_NAME]
    keys = [c[0] for c in EXCEL_COLUMNS]
    rows: List[Dict[str, Any]] = []
    all_skus = set()
    sku_u = sku_filter.strip().upper() if sku_filter else None
    for row_vals in ws.iter_rows(min_row=2, values_only=True):
        if not any(row_vals):
            continue
        item = {keys[i]: (row_vals[i] if i < len(row_vals) else "") for i in range(len(keys))}
        s_val = str(item.get("sku_id") or "").strip().upper()
        d_val = str(item.get("date") or "").strip()
        if s_val:
            all_skus.add(s_val)
        if sku_u and s_val != sku_u:
            continue
        if date_filter and d_val != date_filter:
            continue
        rows.append(item)
    wb.close()
    return {
        "exists": True,
        "excel_path": abs_excel,
        "total_rows": len(rows),
        "skus": sorted(all_skus),
        "records": rows,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="每日商品与成品视频 Excel 自动追加/查询工具")
    p.add_argument("--excel", default=DEFAULT_EXCEL_PATH, help="Excel 台账路径（默认 workspace/daily_production_ledger.xlsx）")
    p.add_argument("--run", default=None, help="已交付运行目录 work/<run_id>，自动提取元数据并追加一行")
    p.add_argument("--publish-video", default=None, help="可选：已归档的最终发布视频路径")
    p.add_argument("--publish-cover", default=None, help="可选：已归档的 3:4 封面路径")
    p.add_argument("--source-account", default=None, help="可选：覆盖素材来源账号说明（如 主号 / 矩阵号）")
    p.add_argument("--phone-cleaned", default=None, help="可选：手机素材清理状态说明")
    p.add_argument("--notes", default=None, help="可选：导演审片与字幕校对备注")
    p.add_argument("--date", default=None, help="可选：记录日期 YYYY-MM-DD（默认当天）")
    p.add_argument("--list", action="store_true", help="查询台账中已有商品记录")
    p.add_argument("--check-sku", default=None, help="查询指定 SKU 是否已在历史台账中")
    args = p.parse_args(argv)

    if args.list or args.check_sku:
        res = query_ledger_records(excel_path=args.excel, sku_filter=args.check_sku, date_filter=args.date)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not args.run:
        p.error("请提供 --run <work_dir> 追加交付记录，或使用 --list / --check-sku 查询台账")

    res = append_from_delivered_run(
        work_dir=args.run,
        excel_path=args.excel,
        publish_video_path=args.publish_video,
        publish_cover_path=args.publish_cover,
        source_account=args.source_account,
        phone_cleaned=args.phone_cleaned,
        review_notes=args.notes,
        date_str=args.date,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
