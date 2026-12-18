import json
import subprocess
import sys
import datetime as dt
from pathlib import Path

from src.tools.jiuyifang_product_scorer import select_daily_price_pair, validate_eligibility_evidence


def _item(sku, price, score=80, recommend=True, in_stock=True):
    return {"sku": sku, "price": price, "total_score": score,
            "recommend": recommend, "in_stock": in_stock, "authorized_material": True}


def test_three_prices_choose_distinct_high_score_pair_and_rotate_by_day():
    scored = [_item("139", 139.9), _item("149", 149.9, 90), _item("199", 199.9, 85)]
    d1 = select_daily_price_pair(scored, "2026-12-18")
    d2 = select_daily_price_pair(scored, "2026-12-19")
    assert {x["sku"] for x in d1["pair"]} == {"149", "199"}
    assert {x["sku"] for x in d2["pair"]} == {"149", "199"}
    assert [x["tier"] for x in d1["pair"]] != [x["tier"] for x in d2["pair"]]


def test_single_occupied_tier_only_fills_other_tier_and_same_price_refuses():
    scored = [_item("139", 139.9), _item("149", 149.9, 90), _item("199", 199.9)]
    result = select_daily_price_pair(scored, "2026-12-18", [{"sku_id": "139", "price": 139.9}])
    assert len(result["pair"]) == 1
    assert result["pair"][0]["tier"] == "high"
    assert select_daily_price_pair([_item("a", 149.9), _item("b", 149.9)], "2026-12-18")["pair"] == []


def test_unqualified_or_unknown_price_candidates_are_never_forced():
    result = select_daily_price_pair([_item("oos", 100, in_stock=False), _item("bad", 200, recommend=False),
                                      _item("unknown", None)], "2026-12-18")
    assert result["pair"] == []


def test_real_queue_plan_cli_assigns_pair_and_leaves_unfillable_slots(tmp_path):
    root = Path(__file__).resolve().parents[1]
    candidates = [
        {"sku_id": sku, "title": "唐小木白鸭绒短款羽绒服", "category": "女装", "price": price,
         "commission_rate": 20, "traffic_boost": True, "has_tryon": True,
         "resolution": "1080p", "status": "READY_TO_SCHEDULE", "in_stock": True,
         "authorized_material": True}
        for sku, price in (("SKU139", 139.9), ("SKU149", 149.9), ("SKU199", 199.9))
    ]
    qpath = tmp_path / "queue.json"
    qpath.write_text(json.dumps({"items": candidates}), encoding="utf-8")
    pool = tmp_path / "scored_pool.json"
    ranked = [{"sku": x["sku_id"], "title": x["title"], "category": x["category"],
               "price": x["price"], "total_score": 90, "recommend": True,
               "cold_start_blocked": False, "block_reasons": [], "in_stock": True,
               "authorized_material": True, "stock_evidence_ref": "stock:" + x["sku_id"], "authorization_evidence_ref": "auth:" + x["sku_id"], "reviewer": "reviewer", "verified_at": "2026-12-18T10:00:00+08:00"} for x in candidates]
    pool.write_text(json.dumps({"recommended": ranked, "ranked": ranked}, ensure_ascii=False), encoding="utf-8")
    child_env = dict(__import__("os").environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "scripts/douyin_scheduled_publisher.py", "--action", "queue-plan",
                           "--queue-path", str(qpath), "--scored-pool", str(pool),
                           "--target-date", "2026-12-19", "--daily-quota", "2"], cwd=root,
                          capture_output=True, text=True, encoding="utf-8", check=True)
    result = json.loads(proc.stdout)
    assigned = result["new_production_slots"]
    assert len(assigned) == 2
    assert {x["candidate"]["sku"] for x in assigned} == {"SKU139", "SKU199"}
    assert {x["price_tier"] for x in assigned} == {"low", "high"}


def _candidate(sku, price, status="READY_TO_SCHEDULE", **extra):
    return {"sku_id": sku, "title": "唐小木白鸭绒短款羽绒服", "category": "女装",
            "price": price, "commission_rate": 20, "traffic_boost": True,
            "has_tryon": True, "resolution": "1080p", "in_stock": True,
            "authorized_material": True, "status": status, **extra}


def _cli_plan(tmp_path, items, quota=2, slots="11:45,20:20", target_date="2026-12-19", scored_pool=True):
    root = Path(__file__).resolve().parents[1]
    qpath = tmp_path / "queue.json"
    qpath.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    args = []
    if scored_pool:
        eligible = [_candidate(i["sku_id"], i.get("price"), in_stock=i.get("in_stock", True),
                               authorized_material=i.get("authorized_material", True))
                    for i in items if i.get("sku_id") and i.get("status") not in ("SCHEDULED", "PUBLISHED")]
        ranked = [{"sku": i["sku_id"], "title": i["title"], "category": i["category"], "price": i["price"],
                   "total_score": 90, "recommend": i.get("recommend", True), "cold_start_blocked": i.get("cold_start_blocked", False), "block_reasons": i.get("block_reasons", []),
                   "in_stock": i["in_stock"], "authorized_material": i["authorized_material"], "stock_evidence_ref": "stock:" + i["sku_id"], "authorization_evidence_ref": "auth:" + i["sku_id"], "reviewer": "reviewer", "verified_at": "2026-12-18T10:00:00+08:00"} for i in eligible]
        pool = tmp_path / "scored_pool.json"
        pool.write_text(json.dumps({"recommended": [x for x in ranked if x["recommend"]], "ranked": ranked}, ensure_ascii=False), encoding="utf-8")
        args = ["--scored-pool", str(pool)]
    child_env = dict(__import__("os").environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "scripts/douyin_scheduled_publisher.py", "--action", "queue-plan",
                           "--queue-path", str(qpath), "--daily-quota", str(quota), "--slots", slots,
                           "--target-date", target_date, *args],
                          cwd=root, capture_output=True, text=True, encoding="utf-8", errors="strict",
                          env=child_env, check=True)
    return json.loads(proc.stdout)


def test_queue_plan_cli_mixes_carryover_low_and_new_high_without_duplicate(tmp_path):
    video, cover = tmp_path / "carry.mp4", tmp_path / "cover.jpg"
    video.write_bytes(b"v")
    cover.write_bytes(b"c")
    items = [_candidate("LOW", 139.9, "QUOTA_DEFERRED", video_path=str(video), cover_path=str(cover)),
             _candidate("MID", 149.9), _candidate("HIGH", 199.9)]
    plan = _cli_plan(tmp_path, items)
    assigned = [(x["price_tier"], x["item"]["sku_id"], x["time_hm"]) for x in plan["carryover_assigned"]]
    assigned += [(x["price_tier"], x["candidate"]["sku"], x["time_hm"]) for x in plan["new_production_slots"]]
    assert sorted(assigned, key=lambda x: x[2]) == [("high", "HIGH", "11:45"), ("low", "LOW", "20:20")]
    assert plan["pair_plan"]["unfilled_slots"] == 0


def test_queue_plan_cli_scheduled_unknown_price_recovered_by_normalized_sku(tmp_path):
    tomorrow = "2026-12-19"
    items = [{"sku_id": "low-139", "status": "SCHEDULED", "scheduled_datetime": f"{tomorrow} 11:45"},
             _candidate("LOW139", 139.9), _candidate("HIGH199", 199.9)]
    plan = _cli_plan(tmp_path, items)
    assert plan["already_scheduled_count"] == 1
    assert plan["pair_plan"]["pair"], plan["pair_plan"]
    assert [(x["price_tier"], x["candidate"]["sku"], x["time_hm"]) for x in plan["new_production_slots"]] == [("high", "HIGH199", "20:20")]


def test_queue_plan_cli_scheduled_unknown_price_unresolved_never_blindly_fills(tmp_path):
    tomorrow = "2026-12-19"
    items = [{"sku_id": "MYSTERY", "status": "SCHEDULED", "scheduled_datetime": f"{tomorrow} 11:45"},
             _candidate("LOW", 139.9), _candidate("HIGH", 199.9)]
    plan = _cli_plan(tmp_path, items)
    assert plan["already_scheduled_count"] == 1
    assert plan["new_production_slots"] == []
    assert plan["pair_plan"]["unfilled_slots"] == 1
    assert plan["pair_plan"]["reason"]


def test_queue_plan_cli_published_and_scheduled_fill_quota(tmp_path):
    tomorrow = "2026-12-19"
    items = [{"sku_id": "P", "status": "PUBLISHED", "published_datetime": f"{tomorrow} 09:00"},
             {"sku_id": "S", "status": "SCHEDULED", "scheduled_datetime": f"{tomorrow} 11:45"},
             _candidate("LOW", 139.9), _candidate("HIGH", 199.9)]
    plan = _cli_plan(tmp_path, items)
    assert plan["new_production_slots"] == []
    assert plan["carryover_assigned"] == []


def test_queue_plan_cli_same_day_is_idempotent_and_next_day_rotates(tmp_path):
    items = [_candidate("LOW", 139.9), _candidate("MID", 149.9), _candidate("HIGH", 199.9)]
    first = _cli_plan(tmp_path, items, target_date="2026-12-18")["new_production_slots"]
    repeated = _cli_plan(tmp_path, items, target_date="2026-12-18")["new_production_slots"]
    next_day = _cli_plan(tmp_path, items, target_date="2026-12-19")["new_production_slots"]
    signature = lambda rows: [(r["candidate"]["sku"], r["price_tier"], r["time_hm"]) for r in rows]
    assert signature(first) == signature(repeated)
    assert [(r["price_tier"], r["time_hm"]) for r in first] != [(r["price_tier"], r["time_hm"]) for r in next_day]


def test_queue_plan_cli_empty_queue_needs_separate_scored_pool(tmp_path):
    plan = _cli_plan(tmp_path, [], scored_pool=False)
    assert plan["new_production_slots"] == []
    assert plan["pair_plan"]["unfilled_slots"] == 2


def test_queue_plan_cli_rejects_out_of_stock_or_blocked_pool_rows(tmp_path):
    items = [_candidate("OOS", 139.9, in_stock=False),
             _candidate("BLOCKED", 199.9, recommend=False, cold_start_blocked=True,
                        block_reasons=["测试拦截"])]
    plan = _cli_plan(tmp_path, items)
    assert plan["new_production_slots"] == []
    assert plan["pair_plan"]["pair"] == []


def test_scorer_cli_requires_explicit_stock_and_authorization_evidence(tmp_path):
    root = Path(__file__).resolve().parents[1]
    candidates = tmp_path / "candidates.json"
    evidence = tmp_path / "eligibility.json"
    output = tmp_path / "scored.json"
    candidates.write_text(json.dumps({"items": [_candidate("A", 139.9), _candidate("B", 199.9)]}, ensure_ascii=False), encoding="utf-8")
    evidence.write_text(json.dumps({"items": {
        "A": {"in_stock": True, "stock_evidence_ref": "inventory:checked-1",
              "authorized_material": True, "authorization_evidence_ref": "consent:clip-1",
              "reviewer": "operator", "verified_at": "2026-12-18T10:00:00+08:00"},
        "B": {"in_stock": True, "stock_evidence_ref": "inventory:checked-2",
              "authorized_material": True, "authorization_evidence_ref": "consent:clip-2",
              "reviewer": "operator", "verified_at": "2026-12-18T10:00:00+08:00"},
    }}, ensure_ascii=False), encoding="utf-8")
    import os
    proc = subprocess.run([sys.executable, "-m", "src.tools.jiuyifang_product_scorer",
                           "--candidates", str(candidates), "--eligibility-evidence", str(evidence), "--out", str(output)],
                          cwd=root, capture_output=True, text=True, encoding="utf-8", errors="strict",
                          env=dict(os.environ, PYTHONIOENCODING="utf-8"), check=True)
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert all(x["in_stock"] is True and x["authorized_material"] is True for x in payload["ranked"])
    assert len(payload["ranked"]) == 2
    assert all(validate_eligibility_evidence(row) == (True, []) for row in payload["ranked"])
    assert all(x["authorization_evidence_ref"].startswith("consent:") for x in payload["ranked"])


def test_scorer_cli_explains_missing_and_blank_evidence(tmp_path):
    root = Path(__file__).resolve().parents[1]
    candidates = tmp_path / "candidates.json"
    evidence = tmp_path / "evidence.json"
    output = tmp_path / "scored.json"
    candidates.write_text(json.dumps({"items": [_candidate("BOOL", 139.9), _candidate("BLANK", 199.9)]}), encoding="utf-8")
    valid = {"in_stock": True, "stock_evidence_ref": "stock:ok", "authorized_material": True,
             "authorization_evidence_ref": "auth:ok", "reviewer": "R", "verified_at": "2026-12-18"}
    evidence.write_text(json.dumps({"items": {"BOOL": {"in_stock": True, "authorized_material": True},
        "BLANK": {**valid, "stock_evidence_ref": "  ", "authorization_evidence_ref": ""}}}), encoding="utf-8")
    import os
    subprocess.run([sys.executable, "-m", "src.tools.jiuyifang_product_scorer", "--candidates", str(candidates),
                    "--eligibility-evidence", str(evidence), "--out", str(output)], cwd=root,
                   env=dict(os.environ, PYTHONIOENCODING="utf-8"), check=True, capture_output=True)
    rows = {x["sku"]: x for x in json.loads(output.read_text(encoding="utf-8"))["ranked"]}
    assert not rows["BOOL"]["recommend"]
    assert "缺少有效库存证据引用" in rows["BOOL"]["block_reasons"]
    assert "缺少有效授权证据引用" in rows["BOOL"]["block_reasons"]
    assert not rows["BLANK"]["recommend"]
    assert rows["BLANK"]["eligibility_evidence_reasons"]


def test_real_queue_plan_excludes_bool_only_evidence_and_reports_reason(tmp_path):
    plan = _cli_plan(tmp_path, [_candidate("LOW", 139.9), _candidate("HIGH", 199.9)])
    # Re-run queue-plan with evidence stripped from otherwise recommended pool rows.
    pool_path = tmp_path / "scored_pool.json"
    payload = json.loads(pool_path.read_text(encoding="utf-8"))
    for row in payload["ranked"]:
        row.pop("stock_evidence_ref", None)
        row.pop("authorization_evidence_ref", None)
        row.pop("reviewer", None)
        row.pop("verified_at", None)
    payload["recommended"] = payload["ranked"]
    pool_path.write_text(json.dumps(payload), encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run([sys.executable, "scripts/douyin_scheduled_publisher.py", "--action", "queue-plan",
        "--queue-path", str(tmp_path / "queue.json"), "--scored-pool", str(pool_path), "--daily-quota", "2",
        "--target-date", "2026-12-19"], cwd=root, capture_output=True, text=True, encoding="utf-8", check=True)
    result = json.loads(proc.stdout)
    assert result["new_production_slots"] == []
    assert "缺少有效库存证据引用" in result["pair_plan"]["reason"]
    assert result["pair_plan"]["pair"] == []
