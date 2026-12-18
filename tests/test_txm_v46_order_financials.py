from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
import xml.etree.ElementTree as ET

import openpyxl
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts import import_douyin_exports as importer
from src.tools.account_analytics_diagnostician import compute_order_metrics


HEADERS = [
    "子订单id", "订单id", "商品id", "商品名称", "订单状态", "状态更新时间",
    "成交金额", "实付金额", "结算金额", "预估总佣金收入", "个人已结算佣金",
]


def _row(child, parent, status, stamp, settle, commission, paid=None):
    return [child, parent, "sku-" + child, "B0807 雪地靴", status, stamp,
            settle, paid, settle, commission, None]


def _write_orders(path):
    rows = [
        _row("r1", "p1", "订单支付", "2026-12-01 09:00", 89.90, 6.29),
        _row("r2", "p2", "订单支付", "2026-12-01 09:00", 899.90, 98.99),
        _row("r3", "p3", "订单支付", "2026-12-01 09:00", 399.90, 43.99),
        _row("r4", "p4", "订单支付", "2026-12-01 09:00", 520.00, 57.20),
        _row("r5", "p5", "订单支付", "2026-12-01 09:00", 899.90, 98.99),
        _row("b1", "b-parent-1", "订单支付", "2026-12-02 10:00", 139.90, 15.39, 121.42),
        _row("b2", "b-parent-2", "订单支付", "2026-12-02 10:01", 139.90, 15.39, 138.61),
        _row("r1", "p1", "订单退货退款", "2026-12-03 08:00", 89.90, 6.29),
        _row("r2", "p2", "订单退货退款", "2026-12-03 08:01", 899.90, 98.99),
        _row("r3", "p3", "订单退货退款", "2026-12-03 08:02", 399.90, 43.99),
        _row("r4", "p4", "订单退货退款", "2026-12-03 08:03", 520.00, 57.20),
        _row("r5", "p5", "订单退货退款", "2026-12-03 08:04", 899.90, 98.99),
        _row("r1", "p1", "订单支付", "2026-12-01 09:00", 89.90, 6.29),
    ]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HEADERS)
    for row in rows:
        ws.append(row)
    wb.save(path)


def test_real_import_cli_dedupes_refund_updates_and_reports_cents(tmp_path):
    orders_path = tmp_path / "buyin_orders.xlsx"
    _write_orders(orders_path)
    output = tmp_path / "orders.json"
    report = tmp_path / "account.md"

    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.run([
        sys.executable, os.path.join(ROOT, "scripts", "import_douyin_exports.py"),
        "--buyin-orders", str(orders_path), "--output", str(output),
        "--diagnose-out-md", str(report), "--mode", "ecommerce",
    ], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="strict", env=env)
    assert proc.returncode == 0, proc.stderr
    assert '"orders": 7' in proc.stdout
    payload = json.loads(output.read_text(encoding="utf-8"))
    orders = payload["jiuyifang_orders"]
    assert len(orders) == 7
    assert next(o for o in orders if o["sub_order_id"] == "r1")["status"] == "refunded"
    metrics = compute_order_metrics(orders)
    assert metrics["orders_count"] == 7
    assert sum(1 for o in orders if o["status"] == "refunded") == 5
    assert metrics["order_financials"] == {
        "estimated_settlement_amount": 3089.40,
        "estimated_commission": 336.24,
        "effective_commission_after_refunds": 30.78,
        "effective_paid_amount": 260.03,
        "personal_settled_commission": None,
    }
    markdown = report.read_text(encoding="utf-8")
    assert "订单预估结算额 | 3089.40" in markdown
    assert "退款后有效佣金 | 30.78" in markdown
    assert "个人已结算佣金 | -" in markdown


def test_import_cli_is_idempotent_for_repeated_snapshot(tmp_path, capsys):
    orders_path = tmp_path / "buyin_orders.xlsx"
    _write_orders(orders_path)
    output = tmp_path / "orders.json"
    for _ in range(2):
        assert importer.main(["--buyin-orders", str(orders_path), "--output", str(output)]) == 0
        capsys.readouterr()
        payload = json.loads(output.read_text(encoding="utf-8"))
        assert len(payload["jiuyifang_orders"]) == 7


def test_missing_video_id_is_not_used_for_strong_order_attribution():
    orders = [{"sub_order_id": "x1", "order_id": "o1", "status": "paid",
               "pay_amount": 10, "commission": 1}]
    metrics = compute_order_metrics(orders)
    assert metrics["orders_count"] == 1
    assert not any("video_id" in order for order in orders)


def test_no_reliable_suborder_key_is_not_guessed_as_duplicate():
    records = [
        {"order_id": "parent-only", "status": "paid", "gmv": 10},
        {"order_id": "parent-only", "status": "refunded", "gmv": 10},
    ]
    assert compute_order_metrics(records)["orders_count"] == 2


def test_sources_do_not_stack_same_stable_suborder():
    metrics = compute_order_metrics([
        {"source": "legacy", "order_id": "a", "sub_order_id": "stable-1",
         "status": "paid", "status_updated_at": "2026-12-01 10:00",
         "estimated_commission": 15.39, "estimated_settlement_amount": 139.90},
        {"source": "buyin", "order_id": "different-parent", "sub_order_id": "stable-1",
         "status": "refunded", "status_updated_at": "2026-12-02 10:00",
         "estimated_commission": 15.39, "estimated_settlement_amount": 139.90},
    ])
    assert metrics["orders_count"] == 1
    assert metrics["order_financials"]["effective_commission_after_refunds"] == 0.0


def test_payment_time_does_not_override_refund_status_time():
    headers = ["子订单id", "订单id", "商品名称", "订单状态", "成交金额", "订单支付时间"]
    rows = [
        ["stable", "parent", "B0807", "订单退货退款", 139.90, "2026-12-03 08:00"],
        ["stable", "parent", "B0807", "订单付款", 139.90, "2026-12-10 08:00"],
    ]
    parsed = importer.parse_buyin_orders(headers, rows)
    assert len(parsed) == 1
    assert parsed[0]["status"] == "refunded"
    assert parsed[0]["status_updated_at"] is None


def test_missing_money_remains_unknown_not_zero():
    financials = compute_order_metrics([{
        "sub_order_id": "unknown", "status": "paid", "gmv": 0,
    }])["order_financials"]
    assert financials["estimated_settlement_amount"] is None
    assert financials["estimated_commission"] is None
    assert financials["effective_paid_amount"] is None
    assert financials["personal_settled_commission"] is None


def test_a1_bytedance_sheet_has_5_rows_and_67_columns(tmp_path):
    path = tmp_path / "buyin_orders.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    headers = [
        "订单id", "商品id", "商品名称", "订单状态", "成交金额", "佣金率",
        "预估总佣金收入", "结算金额", "结算佣金收入-达人（税后）",
        "结算佣金收入-机构", "订单支付时间", "订单收货时间", "订单结算时间", "支付补贴",
    ] + [f"保留字段{i}" for i in range(67 - 14)]
    ws.append(headers)
    for index in range(4):
        ws.append([f"order-{index}", "sku", "B0807 雪地靴", "订单付款", 139.90,
                   "11%", 15.39, 0, 0, 0, "2026-12-01 09:00", None, None, 0]
                  + [None] * (67 - 14))
    wb.save(path)
    with zipfile.ZipFile(path, "r") as source:
        members = [(name, source.read(name)) for name in source.namelist()]
    temp_path = path.with_suffix(".rewritten.xlsx")
    with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, content in members:
            if name == "xl/worksheets/sheet1.xml":
                content = content.replace(b'<dimension ref="A1:BO5"', b'<dimension ref="A1"')
            target.writestr(name, content)
    temp_path.replace(path)

    with zipfile.ZipFile(path, "r") as archive:
        xml = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    assert xml.find("x:dimension", ns).attrib["ref"] == "A1"
    physical_rows = xml.findall("x:sheetData/x:row", ns)
    assert len(physical_rows) == 5
    refs = [cell.attrib["r"] for row in physical_rows for cell in row.findall("x:c", ns)]
    assert "BO1" in refs

    headers_read, rows = importer.read_table(str(path))
    assert len(headers_read) == 67
    assert len(rows) == 4
    imported = importer.parse_buyin_orders(headers_read, rows)
    assert len(imported) == 4
    for order in imported:
        assert order["gmv"] == 139.90
        assert order["actual_paid_amount"] is None
        assert order["pay_amount"] is None
        assert order["status_updated_at"] is None
        assert order["personal_settled_commission"] is None
