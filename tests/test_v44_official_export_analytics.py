# -*- coding: utf-8 -*-
"""V4.4 官方 5 表零风控导入器 + 四维漏斗诊断升级 —— 离线单元测试。

全部测试用 openpyxl 在 tmp_path 动态构造 5 份符合抖音官方真实表头的测试工作簿，
100% 离线自包含，不依赖任何外部目录。

运行：pytest tests/test_v44_official_export_analytics.py -q
"""
from __future__ import annotations

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import openpyxl

from scripts import import_douyin_exports as importer
from src.tools.account_analytics_diagnostician import (
    build_health_card, compute_fan_mismatch, compute_retention_trend,
    diagnose_account_performance, render_markdown_report)

# ---------------------------------------------------------------- 官方真实表头

CREATOR_VIDEO_HEADERS = [
    "作品名称", "发布时间", "体裁", "审核状态", "播放量", "完播率", "5s完播率",
    "封面点击率", "2s跳出率", "平均播放时长", "点赞量", "分享量", "评论量",
    "收藏量", "主页访问量", "粉丝增量",
]

COMPASS_VIDEO_HEADERS = [
    "作品标题", "作品ID", "播放链接", "发布时间", "作品类型", "达人昵称",
    "达人抖音号", "作品时长", "直接成交金额", "成交订单数", "引流成交金额",
    "观看次数", "引流直播间成交金额", "引流直播间观看次数",
]

BUYIN_ORDER_HEADERS = [
    "订单id", "商品id", "商品名称", "订单状态", "超时未结算原因", "达人昵称",
    "达人抖音号", "成交金额", "佣金率", "预估总佣金收入",
    "预估让利佣金（合力推订单）", "初始佣金收入", "是否是合力推订单",
    "预估佣金收入-达人（税前）", "预估佣金收入-机构", "结算金额",
    "结算佣金收入-达人（税前）", "结算佣金收入-达人（税金）",
    "结算佣金收入-达人（税后）", "结算佣金收入-机构", "订单支付时间",
    "订单收货时间", "订单结算时间", "分成比例", "技术服务费率",
    "预估技术服务费", "结算技术服务费", "预估专项服务商服务费",
    "结算专项服务商服务费", "新老账户", "商品来源", "尾款支付时间", "定金金额",
    "店铺id", "店铺名称", "商品数量", "安心购", "佣金发票", "冻结比例",
    "是否阶梯佣金", "门槛销量", "基础佣金率", "升佣佣金率",
    "达人预估奖励佣金收入（税前）", "机构预估奖励佣金收入",
    "达人结算奖励佣金收入（税前）", "达人结算奖励佣金收入（税金）",
    "达人结算奖励佣金收入（税后）", "机构结算奖励佣金收入", "阶梯计划ID",
    "支付补贴", "平台补贴", "达人补贴", "运费", "税费", "运费补贴", "分销来源",
    "营销活动id", "推广费率", "推广技术服务费", "预估推广费收入", "结算推广费收入",
    "佣金类型", "订单来源", "流量细分来源", "流量来源", "订单类型",
]

WORKS_7D_HEADERS = [
    "日期", "投稿量", "总播放量", "总点赞量", "总分享量", "总评论量",
    "5秒完播率", "2秒跳出率", "封面点击率", "平均播放时长",
]

FANS_7D_HEADERS = [
    "日期", "总粉丝量", "粉丝净增", "吸粉量", "脱粉量", "回访粉丝量",
]

# ---------------------------------------------------------------- 工作簿工具

def _write_xlsx(path, headers, rows, sheet="Sheet1"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(headers)
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    return str(path)


def _creator_rows():
    return [
        [
            "冬季长款厚底雪地靴 B0807 #唐小木 #雪地靴 #冬季女鞋",
            "2026-12-11 20:20:00", "1min-视频", "公开", "1100", "0.021200",
            "0.275387", "-", "0.432874", "6.18", "3", "0", "0", "0", "10", "0",
        ],
        [
            "黑天鹅升级版羽绒服 YR26199 #唐小木 #羽绒服",
            "2026-12-12 15:24:00", "1min-视频", "公开", "348", "0.020761",
            "0.212308", "8.39%", "0.581538", "5.83", "0", "0", "0", "1", "5", "0",
        ],
        [
            "短款鹅绒服显瘦又保暖 #唐小木 #鹅绒服",
            "2026-12-10 11:45:00", "1min-视频", "公开", "12", "17.65%",
            "35.29%", "-", "47.06%", "24.88", "0", "0", "0", "0", "1", "0",
        ],
    ]


def _compass_rows():
    return [
        [
            "冬季长款厚底雪地靴 B0807 #唐小木 #雪地靴 #冬季女鞋",
            "7717846561775173732",
            "https://www.douyin.com/video/7717846561775173732",
            "2026/12/11 20:20", "视频", "唐小木（爆款穿搭）🔥", "23439220093",
            46, "¥261.32", "2", "¥819.9", "1126", "¥0", "0",
        ],
        [
            "黑天鹅升级版羽绒服 YR26199 #唐小木 #羽绒服",
            "7718315008518639588",
            "https://www.douyin.com/video/7718315008518639588",
            "2026/12/12 15:24", "视频", "唐小木（爆款穿搭）🔥", "23439220093",
            52, "¥480", "1", "¥0", "362", "¥0", "0",
        ],
        [
            "短款鹅绒服显瘦又保暖 #唐小木 #鹅绒服",
            "7717166494764886719",
            "https://www.douyin.com/video/7717166494764886719",
            "2026/12/10 11:45", "视频", "唐小木（爆款穿搭）🔥", "23439220093",
            51, "¥0", "0", "¥0", "17", "¥0", "0",
        ],
    ]


def _buyin_rows():
    def _row(order_id, product_id, title, status, amount, paid_at,
             traffic, order_type, agency):
        values = {h: None for h in BUYIN_ORDER_HEADERS}
        values.update({
            "订单id": order_id, "商品id": product_id, "商品名称": title,
            "订单状态": status, "达人昵称": "唐小木（爆款穿搭）🔥",
            "达人抖音号": "23439220093", "成交金额": amount, "佣金率": "11.00%",
            "预估总佣金收入": "15.39", "预估佣金收入-机构": agency,
            "结算金额": "0.00", "订单支付时间": paid_at,
            "流量细分来源": traffic, "流量来源": traffic,
            "订单类型": order_type, "平台补贴": "0.00",
        })
        return [values[h] for h in BUYIN_ORDER_HEADERS]

    return [
        _row("6932347304662563903", "3853614618786267428",
             "CONCISETXM【唐小木】冬季长款雪地靴 新款加绒加厚保暖棉鞋 B0807",
             "订单付款", "139.90", "2026-12-12 12:45:23", "视频", "非商品卡", "13.85"),
        _row("6920537145662909480", "3848343912230027643",
             "CONCISETXM【唐小木】轻薄款黑天鹅升级版 羽绒服 YR26199",
             "订单退货退款", "520.00", "2026-12-13 17:54:29", "视频", "非商品卡", "51.48"),
        _row("6920532102768242431", "3838551165545611314",
             "CONCISETXM【唐小木】幸运鹅 中长款连帽90鹅绒服265g 275g YR26201",
             "订单付款", "899.90", "2026-12-14 11:11:26", "橱窗", "商品卡", "89.09"),
        _row("6920461090937711930", "3853614618786267428",
             "CONCISETXM【唐小木】冬季长款雪地靴 新款加绒加厚保暖棉鞋 B0807",
             "订单付款", "139.90", "2026-12-12 07:44:13", "视频", "非商品卡", "13.85"),
    ]


def _works_7d_rows():
    return [
        ["2026-12-09", 2, 187, 0, 0, 0, "19.90%", "65.31%", "100.00%", "6.21s"],
        ["2026-12-10", 2, 117, 0, 2, 0, "20.17%", "68.07%", "0.00%", "5.42s"],
        ["2026-12-11", 2, 79, 0, 0, 0, "30.68%", "53.41%", "0.00%", "9.34s"],
        ["2026-12-12", 2, 698, 3, 0, 0, "30.09%", "50.14%", "0.00%", "6.74s"],
        ["2026-12-13", 2, 505, 0, 0, 0, "31.15%", "57.74%", "0.00%", "8.16s"],
        ["2026-12-14", 2, 350, 1, 0, 0, "27.99%", "55.22%", "0.00%", "7.09s"],
        ["2026-12-15", 0, 186, 0, 0, 0, "41.82%", "46.36%", "0.00%", "9.74s"],
    ]


def _fans_7d_rows():
    return [
        ["2026-12-09", 1291, 0, 0, 0, 0],
        ["2026-12-10", 1291, 0, 0, 0, 1],
        ["2026-12-11", 1290, -1, 0, 1, 0],
        ["2026-12-12", 1290, 0, 0, 0, 0],
        ["2026-12-13", 1290, 0, 0, 0, 0],
        ["2026-12-14", 1290, 0, 0, 0, 1],
        ["2026-12-15", 1290, 0, 0, 0, 0],
    ]


def _make_export_dir(tmp_path, include=("creator", "compass", "buyin",
                                         "works7d", "fans7d"), alias=False):
    d = tmp_path / "exports"
    d.mkdir(exist_ok=True)
    if "creator" in include:
        headers = list(CREATOR_VIDEO_HEADERS)
        if alias:
            headers[0] = "作品标题"
            headers[6] = "5秒完播率"
            headers[8] = "2秒跳出率"
        _write_xlsx(d / "creator_per_video_作品列表导出.xlsx", headers, _creator_rows())
    if "compass" in include:
        headers = list(COMPASS_VIDEO_HEADERS)
        if alias:
            headers[1] = "视频ID"
            headers[11] = "观看量"
        _write_xlsx(
            d / "compass_videos_[20261209-20261215]_全部视频_全部视频.xlsx",
            headers, _compass_rows())
    if "buyin" in include:
        _write_xlsx(
            d / "buyin_orders_2ca84dc4_3859920043102572558.xlsx",
            BUYIN_ORDER_HEADERS, _buyin_rows())
    if "works7d" in include:
        _write_xlsx(
            d / "creator_works_7d_数据表现_短视频全量指标.xlsx",
            WORKS_7D_HEADERS, _works_7d_rows())
    if "fans7d" in include:
        _write_xlsx(
            d / "creator_fans_7d_数据表现_粉丝全量指标.xlsx",
            FANS_7D_HEADERS, _fans_7d_rows())
    return str(d)


# ================================================================ 解析与合并

def test_parse_rates_dash_percent_and_currency():
    """小数比率 / 百分数 / 货币 / '-' 占位统一解析。"""
    assert importer.parse_rate("0.500000") == pytest.approx(0.5)
    assert importer.parse_rate("50%") == pytest.approx(0.5)
    assert importer.parse_rate("-") is None
    assert importer.parse_rate("") is None
    assert importer.parse_rate(0.0839) == pytest.approx(0.0839)
    assert importer.parse_number("¥1,699.7") == pytest.approx(1699.7)
    assert importer.parse_number("¥819.9") == pytest.approx(819.9)
    assert importer.parse_number("11.00%") == pytest.approx(0.11)
    assert importer.parse_number("-") is None
    assert importer.parse_number(None) is None
    assert importer.parse_duration("7.3s") == pytest.approx(7.3)
    assert importer.parse_duration("1:05") == pytest.approx(65.0)


def test_snapshot_observations_keep_source_and_missing_distinct(tmp_path):
    export_dir = _make_export_dir(tmp_path)
    payload = importer.build_payload(export_dir=export_dir)
    work = next(w for w in payload["videos"] if w.get("video_id") == "7717846561775173732")
    observations = work["snapshot_observations"]
    assert {row["source"] for row in observations} == {"creator_center", "compass"}
    assert observations[0]["observation_hours"] is None
    assert observations[1]["product_clicks"] is None
    review = diagnose_account_performance(payload)["metrics"]["observation_review"]
    assert review["recommend_views"] is None
    assert any("未列出的来源" in note for note in review["notes"])
    md = render_markdown_report(diagnose_account_performance(payload))
    assert "24 小时" in md and "72 小时" in md


def test_snapshot_cli_history_idempotent_across_processes(tmp_path):
    rows = [
        {"platform": "douyin", "video_id": "SYNTH-1", "title": "雪地靴", "category": "女鞋",
         "source": "creator_center", "snapshot_at": "2026-12-18T21:36:00", "observation_hours": 24,
         "audit_status": "正常", "plays": 1, "source_counts": {"主页": 1},
         "source_shares": {"主页": 0.667, "朋友": 0.333}, "recommend_views": None},
        {"platform": "douyin", "video_id": "SYNTH-1", "title": "雪地靴", "category": "女鞋",
         "source": "compass", "snapshot_at": "2026-12-18T21:36:00", "observation_hours": 24,
         "plays": 10, "source_counts": {"推荐": 0, "主页": 6, "其他": 3}, "recommend_views": 0,
         "product_exposure": 9, "product_clicks": 0},
        {"platform": "douyin", "video_id": "SYNTH-2", "title": "合成样例", "category": "女鞋",
         "source": "compass", "snapshot_at": "2026-12-19T21:36:00", "observation_hours": 24,
         "plays": 1169, "recommend_views": 1153},
        {"platform": "douyin", "video_id": "SYNTH-3", "title": "合成样例", "category": "女鞋",
         "source": "compass", "snapshot_at": "2026-12-19T21:36:00", "observation_hours": 72,
         "plays": 1169, "recommend_views": 1153},
    ]
    source = tmp_path / "snapshots.json"
    source.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    history = tmp_path / "history.json"
    output = tmp_path / "payload.json"
    report = tmp_path / "report.md"
    import subprocess
    command = [sys.executable, os.path.join(ROOT, "scripts", "import_douyin_exports.py"),
               "--snapshot-input", str(source), "--snapshot-history", str(history),
               "--output", str(output), "--diagnose-out-md", str(report)]
    subprocess.run(command, check=True, capture_output=True, text=True)
    subprocess.run(command, check=True, capture_output=True, text=True)
    stored = json.loads(history.read_text(encoding="utf-8"))["observations"]
    assert len(stored) == 4
    payload = json.loads(output.read_text(encoding="utf-8"))
    result = diagnose_account_performance(payload)["metrics"]["observation_review"]
    assert result["recommend_views"] == 2306
    assert result["follow_up"]["24"] is None and result["follow_up"]["72"] is None
    assert "24 小时同平台/品类分组" in report.read_text(encoding="utf-8")


def test_snapshot_elapsed_timezone_conflict_and_chinese_csv(tmp_path):
    csv_path = tmp_path / "中文快照.csv"
    csv_path.write_text(
        "平台,作品ID,品类,来源,发布时间,快照时间,观察小时,播放量,推荐次数,来源次数,商品曝光,商品点击\n"
        "抖音,C1,鞋,罗盘,2026-12-17T21:36:00+08:00,2026-12-18T13:36:00Z,24,10,0,\"{\\\"推荐\\\":0}\",9,0\n"
        "抖音,C1,鞋,罗盘,2026-12-17T21:36:00+08:00,2026-12-18T13:36:00Z,48,10,0,{},9,0\n"
        "抖音,C2,家居,罗盘,2026-12-19T00:00:00Z,2026-12-18T00:00:00Z,,5,,{},,\n"
        "抖音,C3,鞋,罗盘,2026-12-17T00:00:00Z,2026-12-18T00:00:00Z,,20,,{},,\n",
        encoding="utf-8")
    rows = importer.load_snapshot_records(str(csv_path))
    assert rows[0]["elapsed_hours"] == 24
    assert rows[0]["cohort_eligible"] is True
    assert rows[1]["cohort_exclusion"] == "reported_elapsed_conflict"
    assert rows[2]["cohort_exclusion"] == "negative_elapsed"
    assert rows[3]["elapsed_hours"] == 24
    assert rows[0]["recommend_views"] == 0
    assert rows[3]["recommend_views"] is None


def test_douyin_naive_beijing_and_utc_equivalent_72h_deduplicate(tmp_path):
    records = [
        {"platform": "抖音", "video_id": "BEIJING-72", "category": "女鞋", "source": "compass",
         "published_at": "2026-12-15T12:00:00", "snapshot_at": "2026-12-18T12:00:00",
         "plays": 100, "recommend_views": None},
        {"platform": "抖音", "video_id": "BEIJING-72", "category": "女鞋", "source": "compass",
         "published_at": "2026-12-15T04:00:00Z", "snapshot_at": "2026-12-18T04:00:00Z",
         "plays": 100, "recommend_views": 0},
    ]
    path = tmp_path / "equivalent.json"
    path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    parsed = importer.load_snapshot_records(str(path))
    assert parsed[0]["timezone_assumption"] == "Asia/Shanghai (UTC+08:00)"
    assert parsed[0]["snapshot_at_utc"] == parsed[1]["snapshot_at_utc"]
    assert parsed[0]["elapsed_hours"] == parsed[1]["elapsed_hours"] == 72
    merged = importer.merge_snapshot_history(str(tmp_path / "history.json"), parsed)
    assert len(merged) == 1
    payload = {"videos": [{"video_id": "BEIJING-72", "category": "女鞋",
                            "snapshot_observations": merged}]}
    review = diagnose_account_performance(payload)["metrics"]["observation_review"]
    group = review["follow_up"]["72"][0]
    assert group["distinct_works"] == 1
    assert group["recommend_known_works"] == 1
    assert group["recommend_views"] == 0
    assert group["recommend_denominator_plays"] == 100
    assert group["recommend_play_share"] == 0


def test_extract_sku_only_when_explicit_in_title():
    """仅标题中显式出现的规范 SKU 才提取，不编造。"""
    assert importer.extract_sku("CONCISETXM【唐小木】雪地靴 B0807") == "B0807"
    assert importer.extract_sku("轻薄款黑天鹅升级版 羽绒服 YR26199") == "YR26199"
    assert importer.extract_sku("短款鹅绒服显瘦又保暖 #唐小木") is None
    assert importer.extract_sku("90鹅绒服265g") is None


def test_extract_hashtags_and_coarse_category():
    """自动提取话题列表与粗品类，不编造细分材质。"""
    title = "冬季长款厚底雪地靴 B0807 #唐小木 #雪地靴 #冬季女鞋"
    assert importer.extract_hashtags(title) == ["#唐小木", "#雪地靴", "#冬季女鞋"]
    assert importer.coarse_category(title) == "雪地靴"
    assert importer.coarse_category("黑天鹅升级版羽绒服") == "羽绒服"
    assert importer.coarse_category("未知标题无品类词") == ""


def test_auto_discover_five_tables_and_merge(tmp_path):
    """5 表自动发现 + 创作者中心与罗盘按发布时间+标题前缀精准合并。"""
    export_dir = _make_export_dir(tmp_path)
    payload = importer.build_payload(export_dir=export_dir)

    meta = payload["import_meta"]
    assert meta["counts"]["videos"] == 3
    assert meta["counts"]["orders"] == 4
    assert meta["counts"]["daily_works_trend"] == 7
    assert meta["counts"]["daily_fans_trend"] == 7
    assert set(meta["files"]) >= {"creator_videos", "compass_videos", "buyin_orders",
                                 "creator_works_7d", "creator_fans_7d"}

    by_sku = {v.get("sku"): v for v in payload["videos"] if v.get("sku")}
    boots = by_sku["B0807"]
    assert boots["video_id"] == "7717846561775173732"
    assert boots["duration_sec"] == pytest.approx(46.0)
    assert boots["direct_gmv"] == pytest.approx(261.32)
    assert boots["direct_orders"] == pytest.approx(2.0)
    assert boots["drainage_gmv"] == pytest.approx(819.9)
    assert boots["compass_views"] == pytest.approx(1126.0)
    assert boots["live_drainage_gmv"] == pytest.approx(0.0)
    assert boots["plays"] == pytest.approx(1100.0)

    goose = by_sku["YR26199"]
    assert goose["video_id"] == "7718315008518639588"
    assert goose["direct_gmv"] == pytest.approx(480.0)
    assert goose["cover_ctr"] == pytest.approx(0.0839)

    no_sku = [v for v in payload["videos"] if not v.get("sku")]
    assert len(no_sku) == 1
    assert no_sku[0]["completion_rate"] == pytest.approx(0.1765)
    assert no_sku[0]["completion_5s_rate"] == pytest.approx(0.3529)
    assert no_sku[0]["bounce_2s_rate"] == pytest.approx(0.4706)
    assert no_sku[0]["cover_ctr"] is None
    assert no_sku[0]["video_id"] == "7717166494764886719"


def test_header_alias_tolerance(tmp_path):
    """表头别名容错：作品标题 / 5秒完播率 / 2秒跳出率 / 视频ID / 观看量。"""
    export_dir = _make_export_dir(tmp_path, alias=True)
    payload = importer.build_payload(export_dir=export_dir)
    assert payload["import_meta"]["counts"]["videos"] == 3
    goose = [v for v in payload["videos"] if v.get("sku") == "YR26199"][0]
    assert goose["completion_5s_rate"] == pytest.approx(0.212308)
    assert goose["bounce_2s_rate"] == pytest.approx(0.581538)
    assert goose["video_id"] == "7718315008518639588"
    assert goose["compass_views"] == pytest.approx(362.0)


def test_missing_files_graceful_degradation(tmp_path):
    """缺失部分文件优雅降级并在 import_meta.warnings 记录。"""
    export_dir = _make_export_dir(tmp_path, include=("creator",))
    payload = importer.build_payload(export_dir=export_dir)
    meta = payload["import_meta"]
    assert meta["counts"]["videos"] == 3
    assert meta["counts"]["orders"] == 0
    assert meta["counts"]["daily_works_trend"] == 0
    assert any("罗盘" in w for w in meta["warnings"])
    assert any("联盟订单" in w for w in meta["warnings"])
    assert any("短视频日趋势" in w for w in meta["warnings"])
    assert any("粉丝日趋势" in w for w in meta["warnings"])
    assert payload["ecommerce_funnel"]["net_paid_gmv"] == 0.0


def test_buyin_order_status_and_extended_fields(tmp_path):
    """订单退货退款 → refunded；其余 → paid；保留流量来源/订单类型/机构佣金。"""
    export_dir = _make_export_dir(tmp_path, include=("buyin",))
    payload = importer.build_payload(export_dir=export_dir)
    orders = payload["jiuyifang_orders"]
    assert len(orders) == 4

    status_by_sku = {}
    for o in orders:
        status_by_sku.setdefault(o["sku"], []).append(o["status"])
    assert status_by_sku["YR26199"] == ["refunded"]
    assert status_by_sku["YR26201"] == ["paid"]
    assert status_by_sku["B0807"] == ["paid", "paid"]

    window = [o for o in orders if o["traffic_source"] == "橱窗"]
    assert len(window) == 1
    assert window[0]["sku"] == "YR26201"
    assert window[0]["order_type"] == "商品卡"
    assert window[0]["agency_commission"] == pytest.approx(89.09)
    assert window[0]["gmv"] == pytest.approx(899.9)
    assert window[0]["commission_rate"] == pytest.approx(0.11)

    video_orders = [o for o in orders if o["traffic_source"] == "视频"]
    assert len(video_orders) == 3
    assert all(o["order_type"] == "非商品卡" for o in video_orders)
    assert all("platform_subsidy" in o for o in orders)


def test_currency_dash_and_percent_in_tables(tmp_path):
    """表格中的 '-' / 百分数 / 货币格式被正确解析。"""
    export_dir = _make_export_dir(tmp_path)
    payload = importer.build_payload(export_dir=export_dir)
    compass_only = [v for v in payload["videos"] if v.get("sku") == "YR26199"][0]
    assert compass_only["direct_gmv"] == pytest.approx(480.0)
    assert compass_only["drainage_gmv"] == pytest.approx(0.0)
    no_sku = [v for v in payload["videos"] if not v.get("sku")][0]
    assert no_sku["cover_ctr"] is None
    assert no_sku["completion_rate"] == pytest.approx(0.1765)

    works = payload["daily_works_trend"]
    assert works[0]["completion_5s_rate"] == pytest.approx(0.199)
    assert works[0]["bounce_2s_rate"] == pytest.approx(0.6531)
    assert works[0]["avg_watch_sec"] == pytest.approx(6.21)
    assert works[-1]["date"] == "2026-12-15"
    assert works[-1]["completion_5s_rate"] == pytest.approx(0.4182)
    assert payload["account_summary"]["total_plays_7d"] == pytest.approx(2122.0)
    assert payload["account_summary"]["total_followers"] == pytest.approx(1290.0)
    assert payload["account_summary"]["net_fans_7d"] == pytest.approx(-1.0)


def test_drainage_window_gmv_attribution(tmp_path):
    """引流橱窗 GMV 归因到对应视频并汇总到 ecommerce_funnel（净 GPM / 综合 GPM 不双计）。"""
    export_dir = _make_export_dir(tmp_path)
    payload = importer.build_payload(export_dir=export_dir)
    funnel = payload["ecommerce_funnel"]
    assert funnel["drainage_gmv"] == pytest.approx(819.9)
    assert funnel["direct_gmv"] == pytest.approx(741.32)
    assert funnel["total_attributed_gmv"] == pytest.approx(741.32 + 819.9)
    assert funnel["net_paid_gmv"] == pytest.approx(139.9 + 899.9 + 139.9)
    assert funnel["refunded_orders"] == 1
    assert funnel["paid_orders"] == 3


def test_comprehensive_gpm_not_double_counting_window_orders(tmp_path):
    """[P1-2] 百应订单已含橱窗引流单时，comprehensive_gpm 基于 total_attributed_gmv，不双计。"""
    export_dir = _make_export_dir(tmp_path)
    payload = importer.build_payload(export_dir=export_dir)
    funnel = payload["ecommerce_funnel"]
    views = funnel["views"]
    assert funnel["net_gpm"] == pytest.approx(funnel["net_paid_gmv"] / views * 1000.0, abs=0.01)
    assert funnel["comprehensive_gpm"] == pytest.approx(
        funnel["total_attributed_gmv"] / views * 1000.0, abs=0.01)
    assert funnel["comprehensive_gpm"] != pytest.approx(
        (funnel["net_paid_gmv"] + funnel["drainage_gmv"]) / views * 1000.0, abs=1.0)

    result = diagnose_account_performance(payload, mode="ecommerce")
    diag_funnel = result["metrics"]["ecommerce_funnel"]
    assert diag_funnel["comprehensive_gpm"] == pytest.approx(funnel["comprehensive_gpm"], abs=0.01)
    assert diag_funnel["net_gpm"] == pytest.approx(funnel["net_gpm"], abs=0.01)


def test_exposure_to_pay_rate_percent_parsed_to_ratio():
    """[P1-1] 罗盘文本 `曝光-成交率 0.14%` 必须解析成 0.0014，与 traffic_sources 一致。"""
    text = "\n".join([
        "短视频观看次数 2,830",
        "66.84%",
        "商品曝光次数 2,838",
        "-",
        "8.39%",
        "商品点击次数 238",
        "-",
        "1.68%",
        "成交订单数 4",
        "-",
        "曝光-成交率",
        "0.14%",
    ])
    parsed = importer.parse_compass_review_text(text)
    assert parsed["product_ctr"] == pytest.approx(0.0839)
    assert parsed["click_to_pay_cvr"] == pytest.approx(0.0168)
    assert parsed["exposure_to_pay_rate"] == pytest.approx(0.0014)
    assert parsed["exposure_to_pay_rate"] < 0.01

    inline = importer.parse_compass_review_text("曝光-成交率 0.14% 商品曝光成交转化率 0.14%")
    assert inline["exposure_to_pay_rate"] == pytest.approx(0.0014)


def test_exposure_to_pay_rate_flows_into_payload_funnel(tmp_path):
    """[P1-1] 文本快照 → payload.ecommerce_funnel.exposure_to_pay_rate 保持 0.0014 口径。"""
    export_dir = _make_export_dir(tmp_path)
    review = "\n".join([
        "短视频观看次数 2,830",
        "商品曝光次数 2,838",
        "8.39%",
        "商品点击次数 238",
        "1.68%",
        "成交订单数 4",
        "曝光-成交率",
        "0.14%",
    ])
    with open(os.path.join(export_dir, "compass_video_review_text.txt"), "w",
              encoding="utf-8") as f:
        f.write(review)
    payload = importer.build_payload(export_dir=export_dir)
    funnel = payload["ecommerce_funnel"]
    assert funnel["exposure_to_pay_rate"] == pytest.approx(0.0014)
    assert funnel["product_ctr"] == pytest.approx(0.0839)
    assert funnel["click_to_pay_cvr"] == pytest.approx(0.0168)
    assert funnel["exposure_to_pay_rate"] < 0.01


# ================================================================ 诊断引擎

def _diagnose_payload(tmp_path):
    export_dir = _make_export_dir(tmp_path)
    return importer.build_payload(export_dir=export_dir)


def test_diagnose_ecommerce_high_ctr_low_cvr_branch(tmp_path):
    """高 CTR（≥5%）且低 CVR（<3%）→ HIGH_CTR_LOW_CVR 诊断分支。"""
    payload = _diagnose_payload(tmp_path)
    payload["ecommerce_funnel"]["product_ctr"] = 0.0839
    payload["ecommerce_funnel"]["click_to_pay_cvr"] = 0.0168
    result = diagnose_account_performance(payload, mode="ecommerce")
    codes = {d["code"]: d for d in result["diagnoses"]}
    assert "HIGH_CTR_LOW_CVR" in codes
    diag = codes["HIGH_CTR_LOW_CVR"]
    assert diag["priority"] == "P1"
    assert "商品点击高但支付转化偏低" in diag["title"]
    assert any("低客单" in a and "橱窗" in a for a in diag["actions"])
    assert any("尺码" in a for a in diag["actions"])
    assert "LOW_PRODUCT_CTR" not in codes


def test_diagnose_ecommerce_low_product_ctr_branch(tmp_path):
    """低商品点击（<3%）→ LOW_PRODUCT_CTR 诊断分支。"""
    payload = _diagnose_payload(tmp_path)
    payload["ecommerce_funnel"]["product_ctr"] = 0.018
    payload["ecommerce_funnel"]["click_to_pay_cvr"] = 0.05
    result = diagnose_account_performance(payload, mode="ecommerce")
    codes = {d["code"]: d for d in result["diagnoses"]}
    assert "LOW_PRODUCT_CTR" in codes
    diag = codes["LOW_PRODUCT_CTR"]
    assert diag["priority"] == "P1"
    assert "商品点击率偏低" in diag["title"]
    assert any("前 10s" in a or "前10s" in a for a in diag["actions"])
    assert "HIGH_CTR_LOW_CVR" not in codes


def test_diagnose_drainage_hero_videos_recorded(tmp_path):
    """引流爆品：报告与 guidance 记录 drainage_hero_videos / drainage_gmv_total。"""
    payload = _diagnose_payload(tmp_path)
    result = diagnose_account_performance(payload, mode="ecommerce")
    funnel = result["metrics"]["ecommerce_funnel"]
    assert funnel["drainage_gmv_total"] == pytest.approx(819.9)
    assert len(funnel["drainage_hero_videos"]) == 1
    assert funnel["drainage_hero_videos"][0]["video_id"] == "7717846561775173732"
    guidance = result["next_batch_guidance"]
    assert guidance["drainage_gmv_total"] == pytest.approx(819.9)
    assert len(guidance["drainage_hero_videos"]) == 1
    md = render_markdown_report(result)
    assert "引流爆品视频" in md and "819.90" in md


def test_retention_trend_improving_and_deteriorating():
    """留存趋势：首 2 日 vs 末 2 日变化量，识别正向改善与恶化。"""
    improving = compute_retention_trend(_works_7d_rows_dicts())
    assert improving["direction"] == "improving"
    assert improving["early_dates"] == ["2026-12-09", "2026-12-10"]
    assert improving["late_dates"] == ["2026-12-14", "2026-12-15"]
    assert improving["delta"]["completion_5s_rate"] == pytest.approx(
        (0.2799 + 0.4182) / 2 - (0.1990 + 0.2017) / 2, abs=1e-4)
    assert improving["delta"]["bounce_2s_rate"] < 0
    assert improving["delta"]["avg_watch_sec"] > 0

    worse = [
        {"date": "2026-12-09", "completion_5s_rate": 0.42, "bounce_2s_rate": 0.46,
         "avg_watch_sec": 9.74},
        {"date": "2026-12-10", "completion_5s_rate": 0.40, "bounce_2s_rate": 0.47,
         "avg_watch_sec": 9.10},
        {"date": "2026-12-14", "completion_5s_rate": 0.20, "bounce_2s_rate": 0.65,
         "avg_watch_sec": 5.42},
        {"date": "2026-12-15", "completion_5s_rate": 0.19, "bounce_2s_rate": 0.66,
         "avg_watch_sec": 5.10},
    ]
    deteriorating = compute_retention_trend(worse)
    assert deteriorating["direction"] == "deteriorating"
    assert compute_retention_trend([])["days"] == 0


def _works_7d_rows_dicts():
    out = []
    for row in _works_7d_rows():
        out.append({
            "date": row[0],
            "completion_5s_rate": importer.parse_rate(row[6]),
            "bounce_2s_rate": importer.parse_rate(row[7]),
            "avg_watch_sec": importer.parse_duration(row[9]),
        })
    return out


def test_growth_metrics_and_health_card(tmp_path):
    """涨粉效率指标（7 日同口径）+ 四维体检卡（达标 / 观察 / 告警）。"""
    payload = _diagnose_payload(tmp_path)
    payload["ecommerce_funnel"]["product_ctr"] = 0.0839
    result = diagnose_account_performance(payload, mode="ecommerce")
    growth = result["metrics"]["growth"]
    assert growth["period"] == "7d"
    assert growth["total_plays"] == pytest.approx(2122.0)
    assert growth["new_fans_per_1k_plays"] == pytest.approx(0.0)
    assert growth["net_fans_per_1k_plays"] == pytest.approx(-1.0 / 2122.0 * 1000.0, abs=1e-3)
    assert growth["net_fans_per_1k_plays"] <= growth["new_fans_per_1k_plays"]
    assert growth["profile_visit_rate"] == pytest.approx(16.0 / 1460.0, abs=1e-4)

    card = result["health_card"]
    dims = [c["dimension"] for c in card]
    assert dims == ["曝光度", "播放量", "粉丝增长", "销量变现"]
    assert all(c["status"] in ("达标", "观察", "告警") for c in card)
    assert card[0]["status"] == "达标"
    assert card[1]["status"] == "告警"
    md = render_markdown_report(result)
    assert "四维体检卡" in md


def test_fan_efficiency_same_period_no_cross_period_mix(tmp_path):
    """[P1-3] 作品 30 天汇总与 7 日账号口径不得混算，净涨粉效率不得超过吸粉效率。"""
    payload = _diagnose_payload(tmp_path)
    result = diagnose_account_performance(payload, mode="ecommerce")
    growth = result["metrics"]["growth"]
    assert growth["net_fans_per_1k_plays"] <= growth["new_fans_per_1k_plays"]
    assert growth["net_fans_per_1k_plays"] < 0, "7 日净增为 -1，不得显示 0.39 的正值"

    works_only = {
        "videos": [
            {"title": "A", "plays": 1000, "net_fans": 5},
            {"title": "B", "plays": 1000, "net_fans": 1},
        ],
    }
    g2 = diagnose_account_performance(works_only)["metrics"]["growth"]
    assert g2["period"] == "works"
    assert g2["net_fans_per_1k_plays"] == pytest.approx(3.0)
    assert g2["new_fans_per_1k_plays"] is None
    assert g2["net_fans_per_1k_plays"] <= g2["new_fans_per_1k_plays"] if g2[
        "new_fans_per_1k_plays"] is not None else True

    works_with_new = {
        "videos": [
            {"title": "A", "plays": 1000, "net_fans": 5, "new_fans": 6},
            {"title": "B", "plays": 1000, "net_fans": 1, "new_fans": 2},
        ],
    }
    g3 = diagnose_account_performance(works_with_new)["metrics"]["growth"]
    assert g3["net_fans_per_1k_plays"] == pytest.approx(3.0)
    assert g3["new_fans_per_1k_plays"] == pytest.approx(4.0)
    assert g3["net_fans_per_1k_plays"] <= g3["new_fans_per_1k_plays"]


def test_fan_mismatch_skips_missing_dimensions(tmp_path):
    """[P1-4a] 缺失 female_ratio 等维度时不按 0 计入，错配指数不得虚高到 0.96。"""
    payload = _diagnose_payload(tmp_path)
    payload["audience_profile"] = {"age_over_50_ratio": 0.83,
                                   "target_interest_ratio": 0.0}
    result = diagnose_account_performance(payload, mode="ecommerce")
    fm = result["metrics"]["fan"]
    assert fm["index"] == pytest.approx((0.83 + 1.0) / 2, abs=1e-3)
    assert "non_female" not in fm["components"]
    assert set(fm["dimensions_used"]) == {"age_over_50", "non_target_interest"}
    assert fm["index"] < 0.96

    full = compute_fan_mismatch({"age_over_50_ratio": 0.5, "female_ratio": 0.55,
                                 "target_interest_ratio": 0.3, "active_heavy_ratio": 0.3})
    assert full["index"] == pytest.approx((0.5 + 0.45 + 0.7 + 0.7) / 4, abs=1e-4)
    assert set(full["dimensions_used"]) == {
        "age_over_50", "non_active_heavy", "non_female", "non_target_interest"}
    assert compute_fan_mismatch({})["index"] == pytest.approx(0.0)


def test_price_band_gpm_uses_backfilled_price_and_dash_when_no_plays(tmp_path):
    """[P1-4b] 视频参考价回填后价格带不再全 0.00；仍无播放时渲染为 '-'。"""
    payload = _diagnose_payload(tmp_path)
    priced = {v.get("sku"): v.get("price") for v in payload["videos"] if v.get("price")}
    assert priced.get("YR26199") == pytest.approx(520.0)
    assert priced.get("B0807") == pytest.approx(139.9)

    result = diagnose_account_performance(payload, mode="ecommerce")
    gpm = result["metrics"]["gpm"]
    assert gpm["by_price_band"]["¥600+"] is None, "无播放价格带 GPM 必须为 None"
    assert gpm["by_price_band"]["¥80-299"] == pytest.approx(279.8 / 1100.0 * 1000.0, abs=0.01)
    md = render_markdown_report(result)
    band_section = md.split("### 按价格带成交与退款")[1].split("## 二")[0]
    assert "| ¥600+ | 1.0 | 899.90 | 0.0% | - |" in band_section
    assert "| ¥600+ | 1.0 | 899.90 | 0.0% | 0.00 |" not in band_section

    with_plays = {
        "videos": [
            {"title": "A", "plays": 1000, "category": "羽绒服", "price": 699.9},
        ],
        "orders": [
            {"sku": "YR26201", "category": "羽绒服", "gmv": 899.9, "status": "paid"},
        ],
    }
    gpm2 = diagnose_account_performance(with_plays)["metrics"]["gpm"]
    assert gpm2["by_price_band"]["¥600+"] == pytest.approx(899.9, abs=0.01)


def test_ip_mode_suppresses_ecommerce_alarms(tmp_path):
    """IP 模式：不报电商退款/GPM 告警，改看千次吸粉/收藏/评论/搜索占比/完播。"""
    payload = _diagnose_payload(tmp_path)
    payload["traffic_sources"] = [
        {"source": "推荐", "share": 0.70},
        {"source": "搜索", "share": 0.08},
        {"source": "关注", "share": 0.22},
    ]
    ecom = diagnose_account_performance(payload, mode="ecommerce")
    ip = diagnose_account_performance(payload, mode="ip")

    ip_codes = {d["code"] for d in ip["diagnoses"]}
    assert "REFUND" not in ip_codes
    assert "LOW_GPM" not in ip_codes
    assert "LOW_FANS_PER_1K" in ip_codes
    assert "LOW_SEARCH_SHARE" in ip_codes
    assert "LOW_SAVE_RATE" in ip_codes
    assert "IP_COMPLETION" in ip_codes
    assert ip["metrics"]["mode"] == "ip"
    assert ip["metrics"]["traffic"]["search_share"] == pytest.approx(0.08)

    ecom_codes = {d["code"] for d in ecom["diagnoses"]}
    assert "REFUND" in ecom_codes
    assert "LOW_FANS_PER_1K" not in ecom_codes
    assert ecom["metrics"]["mode"] == "ecommerce"


def test_ip_mode_no_orders_does_not_emit_gpm_or_refund(tmp_path):
    """IP 模式且无订单：不报 GPM / 退款告警。"""
    payload = {
        "mode": "ip",
        "videos": [
            {"title": "科技测评", "plays": 1000, "likes": 20, "comments": 0,
             "shares": 1, "saves": 0, "net_fans": 1, "new_fans": 2},
        ],
        "account_summary": {"completion_rate_7d": 0.25},
    }
    result = diagnose_account_performance(payload, mode="ip")
    codes = {d["code"] for d in result["diagnoses"]}
    assert "REFUND" not in codes and "LOW_GPM" not in codes
    assert result["metrics"]["growth"]["new_fans_per_1k_plays"] == pytest.approx(2.0)


def test_traffic_sources_and_profile_visit_rate(tmp_path):
    """流量来源占比计入曝光维度诊断；主页访问率正确计算。"""
    payload = _diagnose_payload(tmp_path)
    payload["traffic_sources"] = {
        "推荐": 0.60, "搜索": 0.10, "关注": 0.30,
    }
    result = diagnose_account_performance(payload, mode="ip")
    traffic = result["metrics"]["traffic"]
    assert traffic["recommend_share"] == pytest.approx(0.60)
    assert traffic["search_share"] == pytest.approx(0.10)
    assert traffic["follow_share"] == pytest.approx(0.30)
    card = build_health_card(result["metrics"], mode="ip")
    assert card[0]["dimension"] == "曝光度"
    assert card[0]["status"] == "观察"


def test_markdown_report_keeps_v43_sections(tmp_path):
    """V4.4 报告仍保留 V4.3 的核心指标 / 根因诊断 / next_batch_guidance 段。"""
    payload = _diagnose_payload(tmp_path)
    md = render_markdown_report(diagnose_account_performance(payload))
    for token in ("核心指标", "根因诊断", "next_batch_guidance", "零推流压流率",
                  "四维体检卡"):
        assert token in md


# ================================================================ CLI 闭环

def test_cli_import_diagnose_guidance_closed_loop(tmp_path):
    """一键 CLI 闭环：import → diagnose → guidance。"""
    export_dir = _make_export_dir(tmp_path)
    out_json = tmp_path / "v44.json"
    md_path = tmp_path / "report.md"
    guidance_path = tmp_path / "guidance.json"

    rc = importer.main([
        "--export-dir", export_dir,
        "--output", str(out_json),
        "--mode", "ecommerce",
        "--account-name", "唐小木（爆款穿搭）🔥",
        "--target-niche", "女装穿搭",
        "--diagnose-out-md", str(md_path),
        "--guidance-out", str(guidance_path),
    ])
    assert rc == 0
    assert out_json.is_file() and md_path.is_file() and guidance_path.is_file()

    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "v4.4"
    assert payload["account_name"] == "唐小木（爆款穿搭）🔥"
    assert payload["mode"] == "ecommerce"

    md = md_path.read_text(encoding="utf-8")
    assert "V4.4" in md and "四维体检卡" in md

    guidance = json.loads(guidance_path.read_text(encoding="utf-8"))
    for key in ("boost_categories", "penalize_skus", "high_refund_skus",
                "recommended_price_band", "recommended_cover_style",
                "hook_directives", "tagging_directives",
                "drainage_hero_videos", "drainage_gmv_total"):
        assert key in guidance
    assert "YR26199" in guidance["high_refund_skus"]
    assert guidance["drainage_gmv_total"] == pytest.approx(819.9)


def test_cli_explicit_file_paths_and_ip_mode(tmp_path):
    """显式指定单文件路径 + --mode ip。"""
    export_dir = _make_export_dir(tmp_path)
    out_json = tmp_path / "ip.json"
    rc = importer.main([
        "--creator-videos", os.path.join(export_dir, "creator_per_video_作品列表导出.xlsx"),
        "--creator-works-7d",
        os.path.join(export_dir, "creator_works_7d_数据表现_短视频全量指标.xlsx"),
        "--output", str(out_json),
        "--mode", "ip",
    ])
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["mode"] == "ip"
    assert payload["import_meta"]["counts"]["videos"] == 3
    assert payload["import_meta"]["counts"]["orders"] == 0
    assert payload["import_meta"]["counts"]["daily_works_trend"] == 7
    assert any("未发现" in w for w in payload["import_meta"]["warnings"])


def test_cli_requires_output_target(tmp_path):
    """缺少输出参数时 argparse 报错（退出码 2）。"""
    with pytest.raises(SystemExit) as exc:
        importer.main([])
    assert exc.value.code == 2


def test_cli_csv_fallback(tmp_path):
    """xlsx 缺失时回退 csv（文件名同规则嗅探）。"""
    import csv

    export_dir = tmp_path / "csv_exports"
    export_dir.mkdir()
    with open(export_dir / "creator_works_7d_数据表现.csv", "w",
              encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(WORKS_7D_HEADERS)
        for row in _works_7d_rows():
            writer.writerow(row)
    payload = importer.build_payload(export_dir=str(export_dir))
    assert payload["import_meta"]["counts"]["daily_works_trend"] == 7
    assert payload["account_summary"]["total_plays_7d"] == pytest.approx(2122.0)


def test_non_finite_nan_inf_inputs_sanitized():
    """编程直传 NaN/Inf 时应安全降级，绝不向报告泄漏 nan/inf 字符串。"""
    payload = {
        "videos": [
            {
                "title": "异常浮点样本",
                "plays": 0,
                "likes": 0,
                "completion_rate": float("nan"),
                "bounce_2s_rate": float("inf"),
                "completion_5s_rate": float("-inf"),
                "avg_watch_sec": float("nan"),
            }
        ],
        "jiuyifang_orders": [
            {"sku": "B0807", "price": float("nan"), "gmv": 139.9, "status": "paid"}
        ],
        "ecommerce_funnel": {
            "views": 0,
            "product_exposure": 0,
            "product_clicks": 0,
            "product_ctr": float("nan"),
            "click_to_pay_cvr": float("inf"),
            "exposure_to_pay_rate": float("nan"),
            "net_gpm": float("inf"),
            "comprehensive_gpm": float("nan"),
        },
        "daily_works_trend": [
            {
                "date": "2026-12-15",
                "completion_5s_rate": float("nan"),
                "bounce_2s_rate": float("inf"),
                "avg_watch_sec": float("-inf"),
            }
        ],
        "account_summary": {
            "total_plays_7d": float("nan"),
            "net_fans_7d": float("inf"),
            "new_fans_7d": float("nan"),
        },
        "audience_profile": {},
    }
    diag = diagnose_account_performance(payload, mode="ecommerce")
    md = render_markdown_report(diag)
    assert "nan" not in md.lower()
    assert "inf" not in md.lower()
    assert diag["metrics"]["ecommerce_funnel"]["product_ctr"] is None
    assert diag["metrics"]["ecommerce_funnel"]["click_to_pay_cvr"] is None
    assert diag["metrics"]["ecommerce_funnel"]["exposure_to_pay_rate"] is None
    assert diag["metrics"]["works"]["bounce_2s_rate_avg"] == 0.0
    assert diag["metrics"]["works"]["completion_5s_rate_avg"] == 0.0


def test_merge_previous_guidance_preserves_older_high_refund_skus():
    """跨周滚动合并：保留历史窗口外高退款/降权 SKU，不覆盖最新选品与封面策略。"""
    previous = {
        "high_refund_skus": ["yr26193", " ", 123],
        "penalize_skus": ["YR26193", "OLD001"],
        "boost_categories": ["历史过时品类"],
        "recommended_cover_style": "gold_template",
    }
    current = {
        "high_refund_skus": ["YR26199"],
        "penalize_skus": ["YR26199"],
        "boost_categories": ["雪地靴"],
        "recommended_cover_style": "clean_natural",
    }
    merged = importer.merge_previous_guidance(current, previous)
    assert merged["high_refund_skus"] == ["YR26193", "YR26199"]
    assert merged["penalize_skus"] == ["OLD001", "YR26193", "YR26199"]
    assert merged["inherited_prev_skus"] == ["OLD001", "YR26193"]
    assert merged["boost_categories"] == ["雪地靴"]
    assert merged["recommended_cover_style"] == "clean_natural"


def test_cli_merge_prev_guidance_inplace_and_missing_safe(tmp_path, capsys):
    """CLI --merge-prev-guidance 支持同路径原子合并、报告展示继承项，且损坏文件记录显式告警。"""
    export_dir = _make_export_dir(tmp_path)
    guidance_path = tmp_path / "next_batch_guidance.json"
    guidance_path.write_text(
        json.dumps({"high_refund_skus": ["YR26193"], "penalize_skus": ["YR26193"]}),
        encoding="utf-8",
    )
    md_path = tmp_path / "diag.md"
    rc = importer.main([
        "--export-dir", export_dir,
        "--diagnose-out-md", str(md_path),
        "--guidance-out", str(guidance_path),
        "--merge-prev-guidance", str(guidance_path),
    ])
    assert rc == 0
    merged = json.loads(guidance_path.read_text(encoding="utf-8"))
    assert merged["high_refund_skus"] == ["YR26193", "YR26199"]
    assert "YR26193" in merged["penalize_skus"] and "YR26199" in merged["penalize_skus"]
    md_txt = md_path.read_text(encoding="utf-8")
    assert "YR26193" in md_txt
    assert "历史继承黑名单 SKU" in md_txt

    bad_prev = tmp_path / "broken.json"
    bad_prev.write_text("{not valid json", encoding="utf-8")
    out2 = tmp_path / "g2.json"
    payload_out = tmp_path / "p2.json"
    rc2 = importer.main([
        "--export-dir", export_dir,
        "--output", str(payload_out),
        "--guidance-out", str(out2),
        "--merge-prev-guidance", str(bad_prev),
    ])
    assert rc2 == 0
    captured = capsys.readouterr()
    assert "解析失败" in captured.err
    p2 = json.loads(payload_out.read_text(encoding="utf-8"))
    assert any("解析失败" in w for w in p2["import_meta"]["warnings"])
    g2 = json.loads(out2.read_text(encoding="utf-8"))
    assert g2["high_refund_skus"] == ["YR26199"]


def test_non_finite_importer_views_and_strict_json():
    """P1 回归：导入器对 NaN/Inf 的 views/漏斗/汇总必须降级为 None，且输出严格 JSON。"""
    assert importer.parse_number(float("nan")) is None
    assert importer.parse_number(float("inf")) is None
    assert importer.parse_number("1e999") is None
    assert importer.parse_duration(float("nan")) is None
    assert importer.parse_rate(float("nan")) is None

    funnel = importer.build_ecommerce_funnel(
        [], [], {"views": float("nan"), "product_exposure": float("inf"),
                 "product_clicks": float("nan"), "product_ctr": float("nan"),
                 "click_to_pay_cvr": float("inf"), "exposure_to_pay_rate": float("nan"),
                 "direct_gmv": float("nan"), "drainage_gmv": float("inf")})
    assert funnel["views"] == 0.0  # NaN views 回退到罗盘合计（无作品=0），不得保留 NaN
    assert funnel["product_exposure"] is None
    assert funnel["product_clicks"] is None
    assert funnel["product_ctr"] is None
    assert funnel["click_to_pay_cvr"] is None
    assert funnel["exposure_to_pay_rate"] is None
    assert funnel["direct_gmv"] == 0.0
    assert funnel["drainage_gmv"] == 0.0
    assert funnel["net_gpm"] is None
    assert funnel["comprehensive_gpm"] is None

    summary = importer.build_account_summary(
        [{"date": "2026-12-15", "total_plays": float("nan"), "publish_count": float("inf"),
          "completion_5s_rate": float("nan")}],
        [{"date": "2026-12-15", "total_followers": float("nan"), "net_fans": float("inf")}],
        {"cover_ctr_7d": float("nan"), "avg_watch_sec_7d": 5.0},
    )
    assert summary["total_plays_7d"] == 0.0
    assert summary["net_fans_7d"] == 0.0
    assert summary["cover_ctr_7d"] is None  # 总览 NaN 不得覆盖为 NaN，趋势缺值保持 None
    assert summary["avg_watch_sec_7d"] == 5.0

    payload = {
        "ecommerce_funnel": {
            "views": float("nan"),
            "product_ctr": float("nan"),
            "click_to_pay_cvr": float("inf"),
            "net_gpm": float("nan"),
        },
        "account_summary": {"total_plays_7d": float("nan"), "net_fans_7d": float("inf")},
        "traffic_sources": [{"source": "推荐", "share": float("nan"), "views": float("inf")}],
        "audience_profile": {"female_ratio": float("nan"), "age_over_50_ratio": float("inf")},
        "daily_works_trend": [{"date": "2026-12-15", "completion_5s_rate": float("nan")}],
    }
    diag = diagnose_account_performance(payload, mode="ecommerce")
    strict = json.dumps(diag, ensure_ascii=False, allow_nan=False)
    assert "NaN" not in strict and "Infinity" not in strict
    assert diag["metrics"]["fan"]["dimensions_used"] == []
    assert diag["metrics"]["fan"]["fan_profile"]["female_ratio"] is None
    assert diag["metrics"]["traffic"]["items"][0]["share"] is None
    assert diag["metrics"]["account_summary"]["total_plays_7d"] is None


def test_scorer_blocks_lowercase_high_refund_sku_after_uppercase_merge():
    """大小写契约一致：guidance 大写化黑名单后，下游评分器对小写候选 SKU 仍强制拦截。"""
    from src.tools.jiuyifang_product_scorer import score_jiuyifang_candidates

    guidance = importer.merge_previous_guidance(
        {"high_refund_skus": ["YR26199"], "penalize_skus": ["YR26199"]},
        {"high_refund_skus": ["yr26193"], "penalize_skus": ["yr26193"]},
    )
    candidates = [{
        "sku": "yr26193",
        "title": "冬季修身显瘦女装鹅绒服实拍",
        "category": "羽绒服",
        "price": 199.0,
        "commission_rate": 0.15,
        "resolution": "1080p",
        "has_tryon": True,
    }]
    ranked = score_jiuyifang_candidates(candidates, guidance=guidance, cold_start=True)
    assert len(ranked) == 1
    assert ranked[0]["recommend"] is False
    assert any("高退款" in r for r in ranked[0]["block_reasons"])
    assert any("penalize_skus" in r for r in ranked[0]["breakdown"]["history_feedback"]["reasons"])



def test_duplicate_exports_do_not_inflate_totals(tmp_path):
    order = ["O1", "商品", "订单付款", 139.9]
    _write_xlsx(tmp_path / "buyin_orders_test.xlsx",
                ["订单号", "商品名称", "订单状态", "成交金额"],
                [order, order, ["合计", "", "订单付款", 279.8]])
    _write_xlsx(tmp_path / "creator_works_7d_test.xlsx", ["日期", "总播放量"],
                [["2026/12/02", 100], ["2026-12-02 00:00", 100], ["合计", 200]])
    data = importer.build_payload(export_dir=str(tmp_path))
    assert data["ecommerce_funnel"]["net_paid_gmv"] == pytest.approx(139.9)
    assert data["account_summary"]["total_plays_7d"] == 100
    assert len(data["daily_works_trend"]) == 1


def test_order_identity_and_ambiguous_exports():
    headers = ["订单号", "子订单号", "商品ID", "成交金额"]
    rows = [["A", "1", "P", 10], ["A", "2", "P", 10], ["B", "3", "P", 10]]
    assert len(importer.parse_buyin_orders(headers, rows + rows)) == 3
    with pytest.raises(ValueError, match="歧义"):
        importer.parse_buyin_orders(headers, rows + [["A", "1", "P", 20]])
    with pytest.raises(ValueError, match="歧义"):
        importer.parse_buyin_orders(["商品名称", "成交金额"], [["商品", 10]] * 2)
    with pytest.raises(ValueError, match="冲突"):
        importer.parse_works_7d(["日期", "总播放量"], [["2026-12-01", 1], ["2026-12-01", 2]])
