#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
build_plan.py - 泛化分镜编译器（B2 核心，消除硬编码）
=====================================================
替代 plan_compiler.py 中写死的 demo 视频时间戳，对任意直播素材生成合规 plan.json。

算法（确定性，无任何硬编码时间戳）：
  1. 黑名单过滤：价格（detect_price）、库存促销、换款离场（正则 + 可选 shot 边界佐证）
  2. 语义打标：漏斗四类 Hook / 面料 / 版型 / 穿搭（关键词命中）
  3. 连续块合并：间隔 <= merge_gap 的相邻合规段合并为 block（保口型同步）
  4. 配额贪心：按 constraints.video.funnel 配额选块，段边界修剪
  5. 叙事排序：Hook 置顶 → 面料 → 版型 → 穿搭；总时长收敛到 [45,65]
  6. 效果赋值：面料块自动 1.3x 推镜（zoom），其余 zoom=1.0

CLI:
  python src/tools/build_plan.py --video x.mp4 --segments whisper.json \
      --spec job_spec.json --constraints contracts/constraints.yaml \
      [--cuts cuts.json] --out-json plan.json
"""

import os
import sys
import json
import re
import statistics
import argparse
from typing import List, Dict, Any, Tuple, Optional, Union

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, PROJECT_ROOT)

from src.tools.detect_price import find_price_matches

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

def _load_constraints(path: str = None) -> Dict[str, Any]:
    """载入 constraints.yaml（阈值唯一来源）。"""
    path = path or os.path.join(PROJECT_ROOT, "contracts", "constraints.yaml")
    if not os.path.exists(path):
        return {}
    import yaml
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# ---------------------------------------------------------------- 关键词表

# 关键词表（2026-10-21 按 4 条新素材真实 ASR 语料扩充；2026-10-29 扩充针织/小香风/显瘦/做工语料）
HOOK_KEYWORDS = ["更漂亮", "独一无二", "绝了", "比下去", "最好看", "最显瘦", "天花板",
                 "爆炸", "超级", "巨好看", "闭眼入", "王炸", "封神", "实物还要",
                 "无敌", "太美", "巨美", "太好看", "好看到", "好好看", "惊艳", "心动",
                 "喜欢", "爱了", "种草", "试穿", "上身效果", "新款", "姐妹们", "真香",
                 "气质", "高级感", "好看", "美", "真好看", "绝了", "强烈推荐", "首选",
                 "小香风", "小香", "打样", "对比", "盘火", "省项链", "省一条项链", "出彩", "绝配", "立领"]
FABRIC_KEYWORDS = ["面料", "做工", "材质", "棉", "羊毛", "蚕丝", "绒", "针织", "纱",
                   "进口", "手感", "软糯", "亲肤", "透气", "钩花", "镂空", "走线", "细节",
                   "工艺", "纱线", "克重", "支数", "蓬松", "织法", "填充", "织纹", "肌理",
                   "双面", "拼接", "复合", "菠萝针", "针法", "织得很密", "双层", "一体成型",
                   "门襟", "领口", "领子", "口袋", "毛衣", "开衫", "小香", "纯山羊绒"]
FIT_KEYWORDS = ["显瘦", "瘦没了", "修身", "版型", "款型", "上身", "遮肉", "小肚子", "身材",
                "不挑人", "纸片人", "纸片", "搭裙子", "搭配裙", "显高", "比例", "收腰",
                "遮胯", "胖瘦", "显比例", "肩宽", "胯宽", "包裹", "骨架", "骨架小", "盖住", "缺点",
                "上半身", "下半身"]
STYLING_KEYWORDS = ["搭配", "穿搭", "裤子", "裤腿", "格子裤", "编织裤", "西裤", "卫裤",
                    "老钱", "松弛", "休闲", "裙子", "大衣", "外套", "叠穿", "风格",
                    "胃裤", "衬衫", "背心", "半裙", "长裙", "短裙", "皮衣", "长裤", "短裤",
                    "牛仔", "靴", "鞋子", "包", "帽子", "围巾", "配饰", "气质感", "百搭",
                    "搭白色", "黑色的"]
DECISION_CLOSING_KEYWORDS = ["纠结", "买哪个", "建议", "首选", "驼色", "白色", "买的人多",
                            "适合谁", "仙女", "推荐入", "闭眼入", "买它", "入哪个", "拍哪个",
                            "拍它", "哪款", "选哪个", "选色", "选哪个颜色", "显白", "百搭色"]
CRAFT_DETAIL_KEYWORDS = ["做工", "手搓", "包边", "固定", "松紧", "自系", "容易松", "容易歪",
                        "本布", "缝线", "走线", "细节", "工艺", "针法", "针脚", "拉链",
                        "扣子", "纽扣", "内衬", "里布", "压线", "拷边"]

# T7 品类漏斗预设字典（唯一事实源在 contracts/constraints.yaml，此处提供内置兜底）
FUNNEL_ORDERS = {
    "skirt_dress": ["hook", "fit", "craft_detail", "styling", "decision_closing"],
    "coat_outerwear": ["hook", "fabric", "fit", "styling", "decision_closing"],
    "default": ["hook", "fabric", "fit", "styling", "decision_closing"],
}

# 库存/促销/换款离场黑名单（正则，无时间窗；由旧 demo 黑名单泛化而来）
# 2026-10-21 泛化验收修正：删除/收紧会误杀"穿搭/面料/版型"内容词的模式——
#   删除 .*牛仔.*（牛仔裤是穿搭内容，反而挤掉 styling 类目）
#   删除 .*拍了.*（"我就没拍了"非库存话术；保留 .*拍下.*）
#   删除 .*自己.*买.*（"你就自己买吧"是口语；改为 .*自己.*拍.*）
#   删除 .*价格.*（纪要禁"具体价格"而非"价格"二字，具体数字由 detect_price 负责）
#   删除 .*偏薄.* / .*款型.*（面料/版型卖点表达，属可用内容）
#   删除 .*来看这个.* / .*我特意.*（泛词，误杀正常话术与 Hook 候选）
#   收紧 .*主播.* → .*主播.*(换|走|下播|下班).*    .*撤.* → .*撤下.*|.*撤掉.*
# 运行时可用 constraints.yaml 的 blacklist 段覆盖（便于不改正则代码即可调参）。
INVENTORY_PATTERNS = [
    r".*库存.*", r".*只剩.*", r".*剩.\d+.*", r".*最后.\d+.*", r".*抢完.*", r".*抢购.*",
    r".*上链接.*", r".*小黄车.*", r".*购物袋.*", r".*下单.*", r".*拍下.*",
    r".*卖了.\d+.*", r".*秒杀.*", r".*福利.*", r".*赠.*", r".*送.*条.*", r".*甩.*链接.*",
    r".*一盘链接.*", r".*归谁.*", r".*剪到了.*", r".*评价去买吧.*", r".*不用讲.*",
    r".*仓库.*", r".*买这个.*", r".*自己.*拍.*",
    r".*几块.*",
]
CHANGEOVER_PATTERNS = [
    r".*换.*款.*", r".*下一款.*", r".*下一个.*", r".*我来穿.*", r".*我来换.*", r".*我来上.*",
    r".*脱了.*", r".*换下来.*", r".*过掉.*", r".*先看.*款.*", r".*撤下.*", r".*撤掉.*", r".*下班.*",
    r".*欢迎.*进入.*直播间.*", r".*主播.*(换|走|下播|下班).*", r".*关注.*", r".*粉丝群.*", r".*点亮.*",
    r".*内裤.*", r".*拖了.*分钟.*", r".*拖了一下.*", r".*不好意思.*", r".*做事不行.*",
    r".*着急下班.*", r".*美颜.*", r".*待会.*穿.*", r".*昨天.*跟你说.*",
    r".*星星哦.*", r".*看到美女.*", r".*就是买什么.*", r".*给你们甩.*",
]

# 合并间隔（秒）：相邻段间隔小于该值才可合并为同一 block
MERGE_GAP_SEC = 0.6
# block 最短时长（秒）
MIN_BLOCK_SEC = 1.2


def _clean_oral_fillers(text: str) -> str:
    """清理口语赘词与幻觉残留（需求3：只保留商品介绍/卖点/使用演示相关内容）。

    直播 ASR 常见噪声：
      - 填充与口水词（嗯/啊/呃/这个这个/然后然后）→ 字幕冗余、语义噪声；
      - 幻觉音节（快速口播产生的无意义音串，含"说错了/我怎么跑到"等元话语）→ 整句无商品语义。
    仅做保守清理，不改写语义内容；不改时间戳。
    """
    text = re.sub(r"(这个这个|然后然后|就是就是|嗯嗯|啊啊|呃呃)+", lambda m: m.group(0)[:2], text)
    # 通用中文双音节叠词去重（"真的真的"→"真的"）：
    # 仅去重"程度副词+副词"与常见口语叠词，避开"件件/看看"等实义叠词。
    _DUP_OK = ("真的", "好好", "非常", "特别", "超级", "真的", "比較", "比較")
    for w in _DUP_OK:
        text = text.replace(w + w, w)
    for w in ("好看", "漂亮"):
        text = text.replace(w + w, w)
    text = re.sub(r"[嗯呃啊呀哦哎唉哈嘿]{1,3}(?=[，,。.、])", "", text)
    text = re.sub(r"\s+", "", text)
    return text.strip("，,。.、 ")


def _is_idle_chatter(text: str) -> bool:
    """判断是否为与商品无关的闲聊/ASR 幻觉（含元话语则直接判否）。

    判据：出现"我怎么跑到/说错了/姜桑达"这类脱离商品语境的元话语，
    或清洗后文本过短且不含任何商品语义词。
    """
    meta = re.search(r"(说错|口误|跑到了?那|我怎么跑|重复一遍|听不清|没听清|刚才说到)", text)
    if meta:
        return True
    return False


def _classify(text: str, prod_ctx: Dict[str, Any] = None) -> List[str]:
    """返回文本命中的漏斗类别列表（可多命中）。"""
    cats = []
    is_pure_pants = False
    if prod_ctx and prod_ctx.get("is_top") and not prod_ctx.get("is_bottom"):
        mentions_pants = len(re.findall(r"裤", text))
        has_top_kw = any(w in text for w in ("毛衣", "开衫", "针织", "衣服", "上衣", "大衣", "外套", "小香", "上身", "搭", "穿搭"))
        if mentions_pants >= 2 and not has_top_kw:
            is_pure_pants = True

    if not is_pure_pants and any(k in text for k in HOOK_KEYWORDS):
        cats.append("hook")
    if not is_pure_pants and any(k in text for k in FABRIC_KEYWORDS):
        cats.append("fabric")
    if not is_pure_pants and any(k in text for k in CRAFT_DETAIL_KEYWORDS):
        cats.append("craft_detail")
    if any(k in text for k in FIT_KEYWORDS):
        cats.append("fit")
    if any(k in text for k in STYLING_KEYWORDS):
        cats.append("styling")
    if any(k in text for k in DECISION_CLOSING_KEYWORDS):
        cats.append("decision_closing")
    return cats


_WELFARE_NOUN_ALLOW = re.compile(r"福利(?:款|感)|很福利")


def _promo_policy(constraints: Dict[str, Any] = None) -> str:
    """当前"福利"类措辞策略：allow_welfare（默认）| block_all。"""
    feats = (constraints or {}).get("features") or {}
    vals = feats.get("values") or {}
    return str(vals.get("promo_words") or "allow_welfare")


def is_blacklisted(text: str, use_price: bool = True,
                  constraints: Dict[str, Any] = None) -> Tuple[bool, str]:
    """黑名单判定（无时间窗，纯内容信号）。

    constraints.blacklist.inventory / .changover 可覆盖内置正则（不改正则代码即可调参）。

    2026-11-01 统一开关 promo_words：
      allow_welfare（默认）—— 先在文本中剥离"福利款/福利感/很福利"这类**名词性卖点**，
                            再跑原正则。因此「这个是福利款，价格特别优惠」放行，
                            而「你们今天福利来啦」「福利价九十九」「抢福利」「福利名额」
                            仍按 `.*福利.*` 被拦（原正则不动，零回归）。
      block_all          —— 不剥离，保持历史行为（任何"福利"整句删）。
    """
    if use_price and find_price_matches(text):
        return True, "命中价格表达"
    probe = text
    if _promo_policy(constraints) != "block_all":
        probe = _WELFARE_NOUN_ALLOW.sub("", text)
    bl = (constraints or {}).get("blacklist", {}) or {}
    inv_patterns = bl.get("inventory") or INVENTORY_PATTERNS
    chg_patterns = bl.get("changover") or CHANGEOVER_PATTERNS
    for pat in inv_patterns:
        if re.search(pat, probe):
            return True, f"命中库存/促销 ({pat})"
    for pat in chg_patterns:
        if re.search(pat, probe):
            return True, f"命中换款/离场 ({pat})"
    # 违规极限词排查（如 '扣1' 等平台禁止互动/诱导话术，统一防范）
    try:
        from src.tools.detect_violation import find_violation_matches
        v_matches = find_violation_matches(probe, constraints=constraints)
        block_hits = [m for m in v_matches if m.get("severity") == "BLOCK"]
        if block_hits:
            return True, f"命中违规极限词: {[m['word'] for m in block_hits]}"
    except Exception:
        pass
    return False, ""


# ---------------------------------------------------------------- 块构建

def _segment_score(seg: Dict[str, Any], category: str, prod_ctx: Dict[str, Any] = None) -> float:
    """段在指定类别下的得分：关键词命中数 × 时长权重 + 目标商品契合加权 + 手部动态动作性加权。"""
    kw_map = {
        "hook": HOOK_KEYWORDS, "fabric": FABRIC_KEYWORDS,
        "craft_detail": CRAFT_DETAIL_KEYWORDS,
        "fit": FIT_KEYWORDS, "styling": STYLING_KEYWORDS,
        "decision_closing": DECISION_CLOSING_KEYWORDS,
    }
    text = seg.get("text", "")
    hits = sum(1 for k in kw_map.get(category, []) if k in text)
    dur = seg.get("duration", 0.0)
    score = hits * 2.0 + min(dur, 8.0) * 0.5

    # T5: 做工与面料类目手部动态动作性加权（wrist_motion）
    if category in ("fabric", "craft_detail") and seg.get("wrist_motion") is not None:
        try:
            wm = float(seg["wrist_motion"])
            if wm >= 0.08:
                score *= 1.30
            elif wm < 0.03:
                score *= 0.85
        except Exception:
            pass

    # 选色决策类目尾部加权（2026-11-03，D1 改进 3/8，D5 借鉴 5）
    if category == "decision_closing":
        has_decision_directive = False
        if any(w in text for w in ("纠结", "买哪个", "建议", "驼色")):
            score += 40.0
            has_decision_directive = True
        if any(w in text for w in ("仙女", "白色", "适合谁", "首选")):
            score += 35.0
            has_decision_directive = True
        if hits > 0 and not has_decision_directive:
            score += 20.0

    if prod_ctx:
        core_words = prod_ctx.get("core_words") or []
        prod_hits = sum(1 for w in core_words if w in text)
        score += prod_hits * 3.5

        # 品类防错配惩罚：如果契约主推上衣/毛衣，而该块主要是卖裤子且不提上装
        if prod_ctx.get("is_top") and not prod_ctx.get("is_bottom"):
            mentions_pants = len(re.findall(r"裤", text))
            has_top_kw = any(w in text for w in ("毛衣", "开衫", "针织", "衣服", "上衣", "大衣", "外套", "小香", "上身", "搭", "穿搭"))
            if mentions_pants >= 2 and not has_top_kw:
                if category in ("hook", "fabric", "craft_detail"):
                    score -= 50.0
                else:
                    score -= 15.0

        # 跨品类他品负向词强惩罚（与 verify_clip_product_alignment 对齐，防止错选导致门禁拦截）
        from src.tools.verify_clip_product_alignment import CATEGORY_NEGATIVE_TERMS
        cat = "top" if (prod_ctx.get("is_top") and not prod_ctx.get("is_bottom")) else ("bottom" if prod_ctx.get("is_bottom") else "other")
        title = f"{prod_ctx.get('title_line1', '')} {prod_ctx.get('title_line2', '')}"
        neg_terms = [t for t in CATEGORY_NEGATIVE_TERMS.get(cat, []) if t not in title]
        for t in neg_terms:
            if t in text:
                score -= 100.0
    return max(0.0, score)


def build_blocks(segments: List[Dict[str, Any]],
                 constraints: Dict[str, Any] = None,
                 prod_ctx: Dict[str, Any] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """过滤 + 合并连续段为 block。返回 (blocks, rejected)。

    多源支持（2026-10-21）：segments 携带 source_file 时按源分组处理，
    绝不跨文件合并（不同视频的时间轴不相通，合并会产生无效拼接）。
    无 source_file 的单源 segments 走原有逻辑，行为完全不变。
    """
    neg_terms = []
    if prod_ctx:
        from src.tools.verify_clip_product_alignment import CATEGORY_NEGATIVE_TERMS
        cat = "top" if (prod_ctx.get("is_top") and not prod_ctx.get("is_bottom")) else ("bottom" if prod_ctx.get("is_bottom") else "other")
        title = f"{prod_ctx.get('title_line1', '')} {prod_ctx.get('title_line2', '')}"
        neg_terms = [t for t in CATEGORY_NEGATIVE_TERMS.get(cat, []) if t not in title]

    clean, rejected = [], []
    for s in segments:
        text = _clean_oral_fillers(s.get("text", "").strip())
        if not text:
            continue
        # 需求 3：闲聊/ASR 幻觉（如"我怎么跑到姜桑达马吉拉奥说错了"）直接淘汰
        if _is_idle_chatter(text):
            rejected.append({**s, "reason": "闲聊/ASR 幻觉元话语（与商品无关）"})
            continue
        bad, reason = is_blacklisted(text, constraints=constraints)
        if bad:
            rejected.append({**s, "reason": reason})
            continue

        hit_neg = next((t for t in neg_terms if t in text), None)
        if hit_neg:
            rejected.append({**s, "reason": f"命中非本品品类词 ({hit_neg})"})
            continue

        clean.append(dict(s, text=text))

    # 需求 3：无任何商品语义类目命中的句子（如「他们坐船跟我们坐船有什么区别」）
    # 与商品无关，不得借合并块夹带进入成片——逐句淘汰而不是只在块级判空。
    semantic_clean: List[Dict[str, Any]] = []
    for s in clean:
        seg_cats = _classify(s.get("text", ""), prod_ctx=prod_ctx)
        if not seg_cats:
            rejected.append({**s, "reason": "无商品语义闲聊（无任何漏斗类目命中）"})
            continue
        semantic_clean.append(s)
    clean = semantic_clean

    blocks: List[Dict[str, Any]] = []
    multi = any(s.get("source_file") for s in clean)
    if multi:
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for s in clean:
            groups.setdefault(s.get("source_file", ""), []).append(s)
        ordered_groups = list(groups.values())
    else:
        clean.sort(key=lambda x: x.get("start", 0.0))
        ordered_groups = [clean]

    for grp in ordered_groups:
        cur: Optional[Dict[str, Any]] = None
        for s in sorted(grp, key=lambda x: x.get("start", 0.0)):
            st = s.get("start", 0.0)
            en = s.get("end", st)
            wm_split = False
            if cur is not None:
                cur_wms = [x["wrist_motion"] for x in cur["segments"] if x.get("wrist_motion") is not None]
                s_wm = s.get("wrist_motion")
                if (s_wm is not None) != bool(cur_wms):
                    wm_split = True
                elif s_wm is not None and cur_wms:
                    if abs(s_wm - statistics.median(cur_wms)) >= 0.05:
                        wm_split = True
            if cur is not None and st - cur["end"] <= MERGE_GAP_SEC and not wm_split:
                cur["end"] = max(cur["end"], en)
                cur["segments"].append(s)
            else:
                if cur is not None and cur["end"] - cur["start"] >= MIN_BLOCK_SEC:
                    blocks.append(cur)
                cur = {"start": st, "end": en, "segments": [s],
                       "source_file": s.get("source_file", ""),
                       "source_tag": s.get("source_tag", "")}
        if cur is not None and cur["end"] - cur["start"] >= MIN_BLOCK_SEC:
            blocks.append(cur)

    # 汇总每个 block 的类别与得分（段间以逗号连接，防止跨段伪短语）
    for b in blocks:
        text_all = "，".join(s.get("text", "") for s in b["segments"])
        # 块级复查：合并文本可能产生跨段黑名单短语（如"甩"+"个链接"）
        bad, reason = is_blacklisted(text_all, constraints=constraints)
        if bad:
            b["_drop"] = reason
            continue
        b["text"] = text_all
        b["dur"] = round(b["end"] - b["start"], 2)
        cats = set()
        for s in b["segments"]:
            cats.update(_classify(s.get("text", ""), prod_ctx=prod_ctx))
        b["categories"] = sorted(cats)
        wm = b.get("wrist_motion")
        if wm is None:
            seg_wms = [s["wrist_motion"] for s in b["segments"] if s.get("wrist_motion") is not None]
            wm = float(statistics.median(seg_wms)) if seg_wms else None
        b["wrist_motion"] = wm
        b["scores"] = {c: round(_segment_score({"text": text_all, "duration": b["dur"], "wrist_motion": wm}, c, prod_ctx=prod_ctx), 2)
                       for c in ("hook", "fabric", "craft_detail", "fit", "styling", "decision_closing")}
    blocks = [b for b in blocks if not b.get("_drop")]
    return blocks, rejected



# ---------------------------------------------------------------- 句子边界对齐（2026-10-27 反馈驱动）

SENT_END_CHARS = "。！？!?；;…"
# R1（2026-11-01，参考成片 SSY410163 实测）：切点与 ASR 句末的偏移中位 **0.03s**、
# 最大 **0.37s**。旧值 2.0s 允许切点落到 2 秒外的另一句上（等于"切在别处"）。
# 收敛到 0.45s：既覆盖真实分布（最大 0.37s + 余量），又杜绝跨句误切。
SNAP_TOLERANCE_SEC = 0.45
# 语音气口吸附窗口：气口只在句末附近 ±该窗口内用于精调。
SNAP_PAUSE_WINDOW_SEC = 0.40
SNAP_PAUSE_MAX_OFFSET_SEC = 0.45


def _ends_with_sentence_punct(text: str) -> bool:
    t = (text or "").rstrip()
    return bool(t) and t[-1] in SENT_END_CHARS


def _hook_segment_sec(constraints: Dict[str, Any]) -> float:
    """R10：钩子区的单段目标时长（秒）——用于制造多个切点。

    参考片钩子区段长 1.78 / 4.72 / 6.73s，中位 ≈ 4.7s；
    取 4.0s 作为目标，短于普通段长，使钩子区能切出 2~3 个短段。
    """
    try:
        _rules = constraints.get("slicing_rules") or {}
        _pc = _rules.get("pacing_curve") or {}
        v = _pc.get("hook_segment_sec")
        if v:
            return float(v)
    except Exception:
        pass
    return 4.0


def _hook_target_sec(constraints: Dict[str, Any]) -> float:
    """R10：钩子区的累计目标时长（秒）——达到即停止继续切短段。

    参考片钩子区覆盖 0~10s；本仓库钩子配额上限 12s，取 10s 作为目标。
    """
    try:
        _rules = constraints.get("slicing_rules") or {}
        _pc = _rules.get("pacing_curve") or {}
        if not _pc.get("enabled", False):
            return 0.0
        v = _pc.get("hook_target_sec")
        if v:
            return float(v)
    except Exception:
        pass
    return 10.0


def _hook_punch_params(constraints: Dict[str, Any]) -> Tuple[float, float, int]:
    """R10 / T4：提神快切档参数（punch_min_sec, punch_max_sec, punch_min_count）。"""
    try:
        _rules = constraints.get("slicing_rules") or {}
        _pc = _rules.get("pacing_curve") or {}
        if not _pc.get("enabled", False):
            return 1.5, 2.8, 0
        p_min = float(_pc.get("punch_min_sec", 1.5))
        p_max = float(_pc.get("punch_max_sec", 2.8))
        p_cnt = int(_pc.get("punch_min_count", 1))
        return p_min, p_max, p_cnt
    except Exception:
        pass
    return 1.5, 2.8, 0


def _resolve_candidate_wrist_motion(b: Dict[str, Any], raw_video_path: Optional[str]) -> Optional[float]:
    """获取候选块的手部动态动作性指标（wrist_motion）。

    优先读取 block/segment 既有特征；若无且有真实源视频文件则提取采样帧；
    若 pose 数据缺失则返回 None，确保候选评分安全保留，绝不误清零。
    """
    if "wrist_motion" in b and b["wrist_motion"] is not None:
        return float(b["wrist_motion"])
    segs = b.get("segments") or []
    seg_wm = [s["wrist_motion"] for s in segs if "wrist_motion" in s and s["wrist_motion"] is not None]
    if seg_wm:
        return float(statistics.median(seg_wm))
    vid = b.get("source_file") or raw_video_path
    if vid and os.path.exists(vid):
        try:
            from src.tools.extract_shot_features import clip_features
            st = float(b.get("start", 0.0))
            en = float(b.get("end", st))
            if en > st:
                feats = clip_features(vid, st, en, samples=3)
                if feats.get("pose_ok") and feats.get("wrist_motion") is not None:
                    wm = feats.get("wrist_motion")
                    b["wrist_motion"] = wm
                    b["ankles_in_frame"] = feats.get("ankles_in_frame", False)
                    return wm
        except Exception:
            pass
    return None


def _snap_end_to_sentence(segs: List[Dict[str, Any]], hard_end: float,
                          tolerance: float = SNAP_TOLERANCE_SEC,
                          pauses: List[Tuple[float, float]] = None,
                          scene_cuts: List[float] = None) -> float:
    """把硬裁剪结束点吸附到最近的句子边界（段末标点），解决"对话从半句砍断"。

    只在 [hard_end - tolerance, hard_end + 0.2] 窗口内寻找候选（宁短勿长，
    保证成片总时长不低于 45s 下限）；找不到合格标点则保留原硬切点。

    R1（2026-11-01，参考成片 SSY410163 实测）：
      · **主判据 = ASR 句末**。9 个切点与最近句末偏移中位 0.03s / 最大 0.37s，
        故容差由 2.0s 收紧到 0.45s（旧的 2.0s 会把切点落到 2 秒外的另一句上）。
      · **辅助精调 = 语音气口**。pauses 传入该素材的相对凹陷列表
        [(时刻, 凹陷深度dB)] 时，在句末候选附近 ±0.40s 内选更深的凹陷，
        使切点落在"换气最充分"处；无可用凹陷则退回纯标点吸附（向后兼容）。
      · ⚠️ 实测修正：参考成片切点处的 −120dB 是**拼接产物**（剪辑软件切音轨留下的缝），
        不是选段信号——源侧凹陷在切点处与随机点无富集。故气口只作精调，
        不承担"选段"职责（承担它的是 ASR 句末）。
      · **镜头边界共振（V3 PR-01）**：若在吸附窗口内句末与 scene_cut 邻近（<=0.25s），
        吸附到镜头切换时刻，达成视听切点同步。
    """
    best = None
    for s in segs:
        if not _ends_with_sentence_punct(s.get("text", "")):
            continue
        t = float(s.get("end", 0.0))
        if hard_end - tolerance <= t <= hard_end + 0.2:
            if best is None or t > best:
                best = t
    punct_end = best if best is not None else hard_end

    # 若附近有镜头切换点且在句末之后的停顿微区间内（0 <= cut - punct_end <= 0.25），或极小时间抖动内（abs <= 0.05），
    # 吸附到镜头切换时刻，达成视听切点同步，且绝不向后倒切吞字
    if scene_cuts:
        safe_cuts = [c for c in scene_cuts if (0 <= (c - punct_end) <= 0.25) or (abs(c - punct_end) <= 0.05)]
        if safe_cuts:
            closest_cut = min(safe_cuts, key=lambda c: abs(c - punct_end))
            punct_end = closest_cut

    if pauses:
        try:
            from src.tools.slicing_rules import snap_cut_to_pause
            snapped = snap_cut_to_pause(punct_end, [], SNAP_PAUSE_WINDOW_SEC,
                                        SNAP_PAUSE_MAX_OFFSET_SEC, dips=pauses)
            if snapped is not None:
                return snapped
        except Exception:
            pass
    return punct_end


def _split_long_block(block: Dict[str, Any], max_sec: float,
                      min_sec: float = 1.7,
                      scene_cuts: List[float] = None) -> List[Dict[str, Any]]:
    """把超长块按 ASR 句末边界拆成多段（R2）。

    参考成品 SSY410163 实测：最长段 12.97s，主体 5~10s——
    人工剪辑不会让一个镜头/一个话题连续占 30s。
    本函数按句末标点切分（保证不从半句断开），切点优先落在句末。
    V3 PR-01：若存在 scene_cuts 且与句末共振，支持在镜头转换处切出自然 shot。
    """
    segs = sorted(block.get("segments", []) or [],
                 key=lambda s: s.get("start", 0.0))
    if not segs or block.get("dur", 0.0) <= max_sec:
        return [block]

    groups: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    for s in segs:
        # 先判断"加入本句后是否超限"，超限则**在上一句末**断开——
        # 若等超限才断，拆出的段仍会超限（实测 13.0s 上限切出 14.8s 的段）。
        if cur and (s.get("end", 0.0) - cur[0].get("start", 0.0)) > max_sec:
            groups.append(cur)
            cur = []
        cur.append(s)
        grp_dur = cur[-1].get("end", 0.0) - cur[0].get("start", 0.0)
        if grp_dur >= max_sec and _ends_with_sentence_punct(s.get("text", "")):
            groups.append(cur)
            cur = []
        elif scene_cuts and grp_dur >= min_sec * 1.5 and _ends_with_sentence_punct(s.get("text", "")):
            if any(abs(c - s.get("end", 0.0)) <= 0.25 for c in scene_cuts):
                groups.append(cur)
                cur = []
    if cur:
        groups.append(cur)

    out: List[Dict[str, Any]] = []
    for g in groups:
        st = g[0].get("start", block.get("start", 0.0))
        en = g[-1].get("end", st)
        dur = en - st
        if dur < min_sec and out:
            # 尾段过短：把**上一段的最后一句**挪过来，而不是整段并入。
            # 整段并入会让上一段重新超上限（实测 13.8s 的段因 1.5s 尾段被并回
            # 而重新超限）；而"留一个 1.0s 碎段"同样是坏片（实测 project-1
            # 切出 1.00s 的碎镜）。挪一句可让两段都落在区间内。
            prev = out[-1]
            if len(prev["segments"]) > 1:
                moved = prev["segments"].pop()
                g = [moved] + g
                st = moved.get("start", st)
                en = g[-1].get("end", en)
                dur = en - st
                prev["end"] = prev["segments"][-1].get("end", prev["end"])
                prev["dur"] = round(prev["end"] - prev["start"], 2)
                prev["text"] = "，".join(x.get("text", "")
                                        for x in prev["segments"])
            else:
                # 上一段只有一句，挪不动 → 并入（接受轻微超限）
                prev["end"] = en
                prev["dur"] = round(en - prev["start"], 2)
                prev["segments"] = prev["segments"] + g
                prev["text"] = "，".join(x.get("text", "")
                                         for x in prev["segments"])
                continue
        if dur < min_sec and not out:
            continue
        out.append({
            "start": st, "end": en, "dur": round(dur, 2),
            "segments": g,
            "text": "，".join(x.get("text", "") for x in g),
            "categories": block.get("categories", []),
            "scores": block.get("scores", {}),
            "source_file": block.get("source_file", ""),
            "source_tag": block.get("source_tag", ""),
            "_quota_cat": block.get("_quota_cat"),
        })
    return out or [block]


def _trim_block_to_duration(block: Dict[str, Any], target: float,
                            prefer_keywords: List[str] = None,
                            pauses: List[Tuple[float, float]] = None,
                            scene_cuts: List[float] = None) -> Dict[str, Any]:
    """将 block 修剪到 target 时长。优先段边界对齐；无法对齐时硬时间裁剪兜底。

    prefer_keywords: 给定时不取块首，而是滑动窗口选取"关键词命中最多"的连续段
    （Hook 黄金 3 秒的关键——大块（可达 80s+）的首句往往是尺码/寒暄话术，
      真正的钩子在中后段）。

    返回新 block（含 remainder 余料，供后续类别复用）。
    """
    if block["dur"] <= target:
        return dict(block)
    segs = sorted(block["segments"], key=lambda x: x.get("start", 0.0))

    # 策略 0：关键词最密窗口（仅当显式指定关键词时启用）
    if prefer_keywords:
        def _sdur(s):
            return s.get("duration", s.get("end", 0) - s.get("start", 0))
        best = None
        i = 0
        acc = 0.0
        for j in range(len(segs)):
            acc += _sdur(segs[j])
            while acc > target and i < j:
                acc -= _sdur(segs[i])
                i += 1
            window = segs[i:j + 1]
            if not window:
                continue
            wtext = "，".join(s.get("text", "") for s in window)
            hits = sum(1 for k in prefer_keywords if k in wtext)
            if best is None or hits > best[0]:
                best = (hits, i, j + 1)
        if best is not None and best[0] > 0:
            _, i, j = best
            kept = segs[i:j]
            rest = segs[j:]
            # 目标时长硬约束：窗口可能因单段过长而超出 target（如 32s 长句）→ 硬裁剪
            # （2026-10-27：裁剪点吸附句末标点，避免从半句砍断；V3 结合 scene_cuts 视听同步）
            win_st = kept[0].get("start", block["start"])
            win_en = kept[-1].get("end", win_st + target)
            is_hc = False
            if win_en - win_st > target + 0.05:
                win_en = _snap_end_to_sentence(kept, win_st + target, pauses=pauses, scene_cuts=scene_cuts)
                cut_segs = [s for s in kept if s.get("start", 0) < win_en < s.get("end", 0)]
                kept = [s for s in kept if s.get("start", 0) < win_en]
                if cut_segs:
                    s_cut = cut_segs[0]
                    rest_tail = dict(s_cut, start=win_en, duration=round(s_cut.get("end", 0) - win_en, 2))
                    rest = [rest_tail] + rest
                    is_hc = True
            trimmed = {
                "start": win_st,
                "end": win_en,
                "dur": round(win_en - win_st, 2),
                "segments": kept,
                "text": "，".join(s.get("text", "") for s in kept),
                "categories": block["categories"], "scores": block["scores"],
                "source_file": block.get("source_file", ""),
                "source_tag": block.get("source_tag", ""),
                "_quota_cat": block.get("_quota_cat"),
            }
            if is_hc:
                trimmed["_hard_cut"] = True
            if rest:
                remainder = {
                    "start": rest[0].get("start", block["start"]),
                    "end": rest[-1].get("end", block["start"] + target),
                    "dur": round(rest[-1].get("end", 0) - rest[0].get("start", 0), 2),
                    "segments": rest,
                    "text": "，".join(s.get("text", "") for s in rest),
                    "categories": block["categories"], "scores": block["scores"],
                    "source_file": block.get("source_file", ""),
                    "source_tag": block.get("source_tag", ""),
                    "_quota_cat": block.get("_quota_cat"),
                }
                if remainder["dur"] >= MIN_BLOCK_SEC:
                    trimmed["remainder"] = remainder
            return trimmed

    # 策略 1：段边界对齐（从头保留整段）
    kept: List[Dict[str, Any]] = []
    acc = 0.0
    for s in segs:
        sd = s.get("duration", s.get("end", 0) - s.get("start", 0))
        if acc + sd > target and kept:
            break
        kept.append(s)
        acc += sd

    use_hard_cut = False
    if acc <= target * 1.05:
        rest = segs[len(kept):]
    else:
        # 策略 2：段边界无法满足（单段超长）→ 硬时间裁剪到 target
        # （2026-10-27：裁剪点吸附句末标点，保持对话完整；V3 结合 scene_cuts）
        use_hard_cut = True
        hard_end = _snap_end_to_sentence(segs, block["start"] + target, pauses=pauses, scene_cuts=scene_cuts)
        kept = [s for s in segs if s.get("start", 0) < hard_end]
        cut_segs = [s for s in segs if s.get("start", 0) < hard_end < s.get("end", 0)]
        if cut_segs:
            s_cut = cut_segs[0]
            rest_tail = dict(s_cut, start=hard_end, duration=round(s_cut.get("end", 0) - hard_end, 2))
            rest = [rest_tail] + [s for s in segs if s.get("start", 0) >= hard_end and s != s_cut]
        else:
            rest = [s for s in segs if s.get("start", 0) >= hard_end]

    def _mk(segs_subset, force_end=None):
        st = segs_subset[0].get("start", block["start"]) if segs_subset else block["start"]
        en = force_end if force_end is not None else (
            segs_subset[-1].get("end", st) if segs_subset else st + target)
        return {"start": st, "end": en, "dur": round(en - st, 2),
                "segments": segs_subset,
                "text": "，".join(s.get("text", "") for s in segs_subset),
                "categories": block["categories"], "scores": block["scores"],
                "source_file": block.get("source_file", ""),
                "source_tag": block.get("source_tag", ""),
                "_quota_cat": block.get("_quota_cat")}

    if use_hard_cut:
        # 硬裁剪路径：结束于精确目标时刻（防呆：不得因 acc 被改写而误入段对齐路径）
        trimmed = _mk(kept, force_end=block["start"] + target)
        trimmed["_hard_cut"] = True
    else:
        # 段对齐路径：结束于最后一个整段的段界（与 remainder 无缝衔接，无重叠）
        trimmed = _mk(kept)
        # 兜底（2026-10-21）：单段略超目标时（如 12.5s 段裁到 12.02s）段对齐无法
        # 缩短，会导致"修剪无进展→整块被丢弃→总时长跌破下限"。此处改用硬时间裁剪。
        # （2026-10-27：同样吸附句末标点；V3 结合 scene_cuts）
        if trimmed["dur"] - target > 0.05:
            hard_end = _snap_end_to_sentence(segs, block["start"] + target, pauses=pauses, scene_cuts=scene_cuts)
            kept = [s for s in segs if s.get("start", 0) < hard_end]
            cut_segs = [s for s in segs if s.get("start", 0) < hard_end < s.get("end", 0)]
            if cut_segs:
                s_cut = cut_segs[0]
                rest_tail = dict(s_cut, start=hard_end, duration=round(s_cut.get("end", 0) - hard_end, 2))
                rest = [rest_tail] + [s for s in segs if s.get("start", 0) >= hard_end and s != s_cut]
            else:
                rest = [s for s in segs if s.get("start", 0) >= hard_end]
            trimmed = _mk(kept, force_end=hard_end)
            trimmed["_hard_cut"] = True
    if rest:
        remainder = _mk(rest)
        if remainder["dur"] >= MIN_BLOCK_SEC:
            trimmed["remainder"] = remainder  # 余料挂回，供后续类别复用
    return trimmed


# ---------------------------------------------------------------- 特效决策

# 挂角利益点贴纸的文案兜底（按分镜类目）
_CATEGORY_STICKER_TEXT = {
    "hook": "开场必看",
    "fabric": "面料细节",
    "craft_detail": "做工细节",
    "fit": "版型显瘦",
    "styling": "一衣多穿",
    "decision_closing": "闭眼选色",
}
# 面料/工艺类更具体的高频卖点短语（命中即优先用）
_STICKER_PHRASES = [
    "3M新雪丽", "半导棉", "半岛棉", "桑蚕丝", "羊绒", "羊毛", "针织",
    "显瘦", "遮肉", "不挑人", "透气", "亲肤", "软糯", "不起球", "不易变形",
]


def _build_sticker_texts(clips: List[Dict[str, Any]],
                         spec_data: Dict[str, Any],
                         sticker_c: Dict[str, Any]) -> Dict[str, str]:
    """为每个分镜生成挂角利益点贴纸文案（2026-10-24 新增）。

    优先级：spec.options.sticker_texts 显式指定
          → 分镜原文命中的具体卖点短语
          → 分镜类目兜底短语
    贴纸文案需短（正方形贴纸内换行显示），超长截断。
    """
    if not sticker_c.get("enabled", True):
        return {}
    explicit = ((spec_data.get("options", {}) or {}).get("sticker_texts") or {})
    out: Dict[str, str] = {}
    for clip in clips:
        cid = clip["id"]
        text = explicit.get(cid, "")
        if not text:
            desc = clip.get("desc", "") or ""
            for phrase in _STICKER_PHRASES:
                if phrase in desc:
                    text = phrase
                    break
        if not text:
            text = _CATEGORY_STICKER_TEXT.get(clip.get("category", ""), "")
        if text:
            out[cid] = text[:8]
    return out


# ---------------------------------------------------------------- 主入口

def _extract_product_context(spec_data: Dict[str, Any]) -> Dict[str, Any]:
    """从 spec 提取目标商品词汇与品类属性（用于跨源选段时精准锚定目标商品）。"""
    spec = spec_data or {}
    product = spec.get("product", {}) or {}
    options = spec.get("options", {}) or {}
    l1 = str(product.get("title_line1") or "").strip()
    l2 = str(product.get("title_line2") or "").strip()
    full_title = f"{l1} {l2}".strip()

    core_words = []
    for kw in ("毛衣", "开衫", "针织衫", "针织", "羊毛", "羊绒", "小香风", "小香",
               "羽绒服", "卫衣", "大衣", "外套", "风衣", "马甲", "衬衫", "T恤",
               "西裤", "裤子", "半裙", "长裙", "连衣裙"):
        if kw in full_title and kw not in core_words:
            core_words.append(kw)
    for kw in (options.get("highlight_keywords") or []):
        if kw and kw not in core_words:
            core_words.append(kw)
    if "黑色" in full_title and "黑色" not in core_words:
        core_words.append("黑色")

    is_top = any(w in full_title for w in ("毛衣", "开衫", "针织", "上衣", "大衣", "外套", "羽绒服", "马甲", "卫衣", "衬衫", "T恤"))
    is_bottom = any(w in full_title for w in ("裤", "裙"))

    return {
        "core_words": core_words,
        "is_top": is_top,
        "is_bottom": is_bottom,
        "title_line1": l1,
        "title_line2": l2,
    }


_SAFE_CTA_CATEGORIES = (
    "鹅绒服", "羽绒服", "雪地靴", "马丁靴", "针织衫", "打底衫", "阔腿裤",
    "半身裙", "连衣裙", "牛仔裤", "毛衣", "开衫", "大衣", "外套", "卫衣",
    "裤子", "半裙", "女鞋", "棉服",
)


def _clean_product_title_for_copy(text: str) -> str:
    """剔除 SKU 码、品牌前缀、克重规格碎片，避免派生 Hook/CTA 出现 `120g12` 残词。"""
    s = str(text or "").strip()
    s = re.sub(r"(?i)\b[A-Za-z]{1,4}\d{3,6}\b", " ", s)
    s = re.sub(r"CONCISETXM|【唐小木】|唐小木", " ", s)
    s = re.sub(r"充绒[\s\d.gG克/+~-]+", " ", s)
    s = re.sub(r"\b\d+(?:\.\d+)?\s*(?:g|G|克|cm|CM|mm)\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ·-_，,。")
    return s


def _extract_safe_category_noun(full_text: str) -> Optional[str]:
    for kw in _SAFE_CTA_CATEGORIES:
        if kw in full_text:
            return kw
    return None


def _derive_hook_text(spec_data: Dict[str, Any]) -> str:
    """Hook 标题卡文案派生（V4.5：防半词/规格截断 + 人群/痛点钩子兜底）。

    优先级：spec.options.hook_card_text 显式指定
          → 清洗规格噪声后的完整核心款名 + 卖点钩子（≤16 字，绝不截出 `充绒`/`120g12`）。
    """
    opts = spec_data.get("options", {}) or {}
    explicit = str(opts.get("hook_card_text") or "").strip()
    if explicit:
        return explicit[:16]
    product = spec_data.get("product", {}) or {}
    raw_name = str(product.get("name") or "").strip()
    l1 = _clean_product_title_for_copy(product.get("title_line1") or "")
    l2 = _clean_product_title_for_copy(product.get("title_line2") or "")
    full_clean = _clean_product_title_for_copy(raw_name or f"{l1} {l2}")
    cat = _extract_safe_category_noun(f"{raw_name} {l1} {l2}")

    if full_clean and len(full_clean.replace(" ", "")) <= 12:
        core = full_clean.replace(" ", "")
        if cat in ("鹅绒服", "羽绒服", "大衣", "外套"):
            cand = f"{core}·显瘦不臃肿"
            if len(cand) <= 16:
                return cand
        elif cat in ("雪地靴", "马丁靴", "女鞋"):
            cand = f"{core}·保暖显腿直"
            if len(cand) <= 16:
                return cand
        return core
    if l1 and l2:
        joined = f"{l1}{l2}".replace(" ", "")
        if len(joined) <= 16:
            return joined
    if cat:
        if cat in ("鹅绒服", "羽绒服"):
            return f"显瘦不臃肿·实穿{cat}"[:16]
        if cat in ("雪地靴", "马丁靴", "女鞋"):
            return f"保暖显腿直·冬季{cat}"[:16]
        return f"显瘦百搭·实穿{cat}"[:16]
    if l1:
        return l1.replace(" ", "")[:16]
    return "显瘦实穿·冬季穿搭推荐"


def _derive_cta_text(spec_data: Dict[str, Any]) -> str:
    """片尾 CTA 文案派生（V4.5：优先完整品类词，杜绝 `看120g12` / `看版羽绒服` 残词截断）。"""
    opts = spec_data.get("options", {}) or {}
    explicit = str(opts.get("cta_text") or "").strip()
    if explicit:
        return explicit[:14]
    product = spec_data.get("product", {}) or {}
    raw_all = " ".join(
        str(product.get(k) or "").strip()
        for k in ("name", "title", "title_line1", "title_line2")
        if str(product.get(k) or "").strip()
    )
    cat = _extract_safe_category_noun(raw_all)
    if cat:
        cand = f"点左下角小黄车看同款{cat}"
        if len(cand) <= 14:
            return cand
        return f"戳左下角小黄车看{cat}"[:14]
    clean = _clean_product_title_for_copy(product.get("title_line1") or product.get("name") or "")
    clean_compact = clean.replace(" ", "")
    if clean_compact and len(f"戳左下角小黄车看{clean_compact}") <= 14:
        return f"戳左下角小黄车看{clean_compact}"
    return "点左下角小黄车看同款穿搭"


def _split_text_by_ratio(text: str, ratio: float) -> Tuple[str, str]:
    t = str(text or "")
    if not t:
        return "", ""
    if len(t) == 1:
        return t, ""
    cut = int(round(len(t) * max(0.0, min(1.0, ratio))))
    cut = max(1, min(len(t) - 1, cut))
    return t[:cut], t[cut:]


def _clip_segments(clip: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = clip.get("segments") or clip.get("text_segments") or []
    segs: List[Dict[str, Any]] = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        try:
            st = float(s.get("start", s.get("st", 0.0)))
            ed = float(s.get("end", st))
        except (TypeError, ValueError):
            continue
        if ed > st:
            segs.append({"start": st, "end": ed, "text": str(s.get("text", "") or "")})
    segs.sort(key=lambda x: x["start"])
    return segs


def _text_for_range(segs: List[Dict[str, Any]], st: float, ed: float) -> str:
    parts = [
        s["text"] for s in segs
        if s["end"] > st + 0.02 and s["start"] < ed - 0.02 and s["text"]
    ]
    return "，".join(parts).strip("，")


def _clip_visual_signature(clip: Dict[str, Any]) -> Tuple[Any, ...]:
    return (
        round(float(clip.get("zoom", 1.0) or 1.0), 3),
        str(clip.get("effect", "none") or "none"),
        str(clip.get("source_file", "") or ""),
    )


def _has_visual_change(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    if _clip_visual_signature(a) != _clip_visual_signature(b):
        return True
    try:
        gap = float(b.get("st", 0.0)) - float(a.get("end", 0.0))
        if abs(gap) > 0.05:
            return True
    except (TypeError, ValueError):
        return True
    return False


def _pick_alt_zoom(prev_zoom: float, z_max: float) -> float:
    z_max = max(1.0, float(z_max or 1.35))
    prev = float(prev_zoom or 1.0)
    cands = sorted({round(min(z_max, max(1.0, c)), 3) for c in (1.0, 1.12, 1.3)})
    feasible = [c for c in cands if abs(c - prev) >= 0.08]
    if feasible:
        return min(feasible, key=lambda c: abs(c - prev))
    if prev >= (1.0 + z_max) / 2.0:
        return 1.0
    return round(min(z_max, prev + 0.12), 3)


def enforce_opening_pacing_cuts(
    clips: List[Dict[str, Any]],
    constraints: Optional[Dict[str, Any]] = None,
    *,
    min_subclip_sec: float = 1.8,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """V4.5 开场 0–10s 强制快切门禁：消除 `首镜 > 4.5s` 或 `0–10s < 2 切` 的催眠长镜。"""
    if not clips:
        return clips, []
    pc = (((constraints or {}).get("slicing_rules") or {}).get("pacing_curve") or {})
    max_first_sec = float(pc.get("opening_max_first_shot_sec", 4.5) or 4.5)
    min_cuts_10s = int(pc.get("opening_min_cuts_0_10s", 2) or 2)
    z_max = float(((constraints or {}).get("zoom_effect") or {}).get("max_zoom", 1.35) or 1.35)
    notes: List[str] = []
    out = [dict(c) for c in clips]

    def _cuts_in_10s(seq: List[Dict[str, Any]]) -> int:
        acc = 0.0
        cuts = 0
        for idx in range(len(seq) - 1):
            c = seq[idx]
            acc += float(c.get("dur") or (float(c["end"]) - float(c["st"])))
            if acc > 10.0 + 1e-6:
                break
            if _has_visual_change(c, seq[idx + 1]):
                cuts += 1
        return cuts

    def _split_clip_at(seq: List[Dict[str, Any]], idx: int, split_dur: float) -> bool:
        c = seq[idx]
        st = float(c["st"])
        ed = float(c["end"])
        dur = ed - st
        if dur < min_subclip_sec * 2.0:
            return False
        cut_dur = max(min_subclip_sec, min(split_dur, dur - min_subclip_sec))
        target_mid = st + cut_dur
        mid = round(target_mid, 3)
        segs = _clip_segments(c)
        if segs:
            bounds = sorted(
                {round(s["start"], 3) for s in segs} | {round(s["end"], 3) for s in segs}
            )
            feasible = [
                b for b in bounds
                if (b - st) >= min_subclip_sec - 1e-6 and (ed - b) >= min_subclip_sec - 1e-6
            ]
            if feasible:
                mid = round(min(feasible, key=lambda b: abs(b - target_mid)), 3)
        left = dict(c)
        left["end"] = mid
        left["dur"] = round(mid - st, 3)
        right = dict(c)
        right["st"] = mid
        right["dur"] = round(ed - mid, 3)

        full_text = str(c.get("full_text") or c.get("text") or "")
        if segs:
            l_text = _text_for_range(segs, st, mid)
            r_text = _text_for_range(segs, mid, ed)
            if not l_text and not r_text:
                ratio = (mid - st) / dur if dur > 0 else 0.5
                l_text, r_text = _split_text_by_ratio(full_text, ratio)
        else:
            ratio = (mid - st) / dur if dur > 0 else 0.5
            l_text, r_text = _split_text_by_ratio(full_text, ratio)

        for part, txt in ((left, l_text), (right, r_text)):
            part["full_text"] = txt
            part["text"] = txt
            part["desc"] = (txt[:24] + "…") if len(txt) > 24 else txt
            if segs:
                pst, ped = float(part["st"]), float(part["end"])
                part["text_segments"] = [
                    {"start": s["start"], "end": s["end"], "text": s["text"]}
                    for s in segs if s["end"] > pst + 0.02 and s["start"] < ped - 0.02
                ]
        left["is_hook"] = bool(c.get("is_hook", False))
        right["is_hook"] = False
        left_zoom = round(min(z_max, max(1.0, float(left.get("zoom", 1.0) or 1.0))), 3)
        left["zoom"] = left_zoom
        right_zoom = _pick_alt_zoom(left_zoom, z_max)
        right["zoom"] = right_zoom
        if abs(right_zoom - left_zoom) < 0.05:
            right["effect"] = "hflip" if str(left.get("effect", "none")) != "hflip" else "none"
        seq[idx:idx + 1] = [left, right]
        return True

    # 1) 首镜超长强制切分（确保首镜 <= max_first_sec）
    guard = 0
    while guard < 3 and out and float(out[0].get("dur") or (float(out[0]["end"]) - float(out[0]["st"]))) > max_first_sec:
        guard += 1
        target_d = min(3.2, max_first_sec - 0.5)
        if _split_clip_at(out, 0, target_d):
            notes.append(f"V4.5开场门禁：首镜超 {max_first_sec:.1f}s，已自动切分为 {out[0]['dur']:.2f}s + {out[1]['dur']:.2f}s")
        else:
            break

    # 2) 前 10 秒有效画面切点数不足时，切分落在前 10s 内最长的片段
    guard2 = 0
    while guard2 < 4 and _cuts_in_10s(out) < min_cuts_10s:
        guard2 += 1
        acc = 0.0
        best_idx = None
        best_dur = 0.0
        for idx, c in enumerate(out):
            dur = float(c.get("dur") or (float(c["end"]) - float(c["st"])))
            if acc >= 10.0:
                break
            if dur >= min_subclip_sec * 2.0 and dur > best_dur:
                best_dur = dur
                best_idx = idx
            acc += dur
        if best_idx is None:
            break
        if _split_clip_at(out, best_idx, best_dur / 2.0):
            notes.append(f"V4.5开场门禁：0–10s 有效画面切点不足 {min_cuts_10s}，已切分第 {best_idx + 1} 镜（原 {best_dur:.2f}s）")
        else:
            break

    if notes:
        for i, c in enumerate(out, 1):
            cat = str(c.get("category") or "clip")
            c["id"] = f"c{i:02d}_{cat}"
            c["is_hook"] = (i == 1) and bool(c.get("is_hook", False) or i == 1)
    return out, notes


def build_plan(
    raw_video_path: str,
    segments: List[Dict[str, Any]],
    spec_data: Dict[str, Any],
    constraints: Dict[str, Any] = None,
    scene_cuts: Optional[Union[List[float], Dict[str, List[float]]]] = None,
    cache_key: str = None,
    work_dir: str = None,
    pauses_by_source: Dict[str, List[Tuple[float, float]]] = None,
    scene_cuts_by_source: Optional[Dict[str, List[float]]] = None,
) -> Dict[str, Any]:
    """生成 plan.json（结构符合 contracts/plan.schema.json）。

    cache_key + work_dir 提供时启用阶段缓存（B13）。

    pauses_by_source（2026-11-01 R1）：{源文件绝对路径: [(气口时刻, dB), ...]}，
    用于把裁剪点吸附到语音气口（实测参考成片 78% 的切点落在近数字静音处）。

    scene_cuts / scene_cuts_by_source（V3 PR-01）：多源镜头切换边界字典或列表，
    严格按源区分，参与候选切点吸附与长块拆分，避免跨源时间轴串扰。
    """
    if cache_key and work_dir:
        from src.tools.stage_cache import load_stage
        cached = load_stage(work_dir, "plan", cache_key)
        if cached is not None:
            print(f"[BUILD-PLAN] 命中阶段缓存（{len(cached.get('clips', []))} 个分镜）")
            return cached
    constraints = constraints or {}
    # 统一开关（2026-11-01）：上游（agent_director）通常已注入；独立调用时自行派生
    if "features" not in constraints:
        try:
            from src.tools.feature_flags import apply as _apply_features
            constraints = _apply_features(constraints, spec_data)
        except Exception as e:  # 开关不可用不阻断主流程
            print(f"[BUILD-PLAN][WARN] 开关解析失败，使用默认配置: {e}")
    funnel_c = (constraints.get("video", {}) or {}).get("funnel", {})
    dur_range = ((constraints.get("video", {}) or {}).get("duration_range")) or [45, 65]
    dur_min, dur_max = float(dur_range[0]), float(dur_range[1])

    # 镜头边界多源归一化（PR-01）
    norm_scene_cuts: Dict[str, List[float]] = {}
    if scene_cuts_by_source:
        norm_scene_cuts.update(scene_cuts_by_source)
    if isinstance(scene_cuts, dict):
        norm_scene_cuts.update(scene_cuts)
    elif isinstance(scene_cuts, list) and raw_video_path and raw_video_path not in norm_scene_cuts:
        norm_scene_cuts[raw_video_path] = scene_cuts

    # V2 兼容开关：若显式设置 enable_scene_cuts: false 则不启用
    _slicing_c = (constraints.get("slicing_rules") or {}) if constraints else {}
    _enable_cuts = _slicing_c.get("enable_scene_cuts", True)
    if not _enable_cuts:
        norm_scene_cuts = {}

    def _cuts_for(block: Dict[str, Any]) -> Optional[List[float]]:
        if not _enable_cuts:
            return None
        if not norm_scene_cuts:
            if isinstance(scene_cuts, list):
                return scene_cuts
            return None
        sf = block.get("source_file") or ""
        if not sf:
            if len(norm_scene_cuts) == 1:
                return next(iter(norm_scene_cuts.values()))
            return None
        got = norm_scene_cuts.get(sf)
        if not got:
            key = os.path.normcase(os.path.abspath(sf))
            for k, v in norm_scene_cuts.items():
                if os.path.normcase(os.path.abspath(k)) == key:
                    got = v
                    break
        return got or None

    from src.core.editorial_templates import resolve_template
    template_id, template = resolve_template(spec_data)
    dur_min, dur_max = map(float, template["duration_range"])
    default_range = "28-40" if template_id == "decision_28_40" else "15-25" if template_id == "b0807_original_segmented_15_25" else "45-55"
    spec_range = (spec_data.get("options", {}) or {}).get("duration_range", default_range)
    try:
        s_min, s_max = [float(x) for x in str(spec_range).split("-")]
        if s_min < dur_min or s_max > template["duration_range"][1] or s_min > s_max:
            raise ValueError(f"duration_range 超出模板 {template_id} 白名单边界")
        dur_min, dur_max = s_min, s_max
    except (ValueError, AttributeError):
        pass

    # 切片安全余量（2026-10-21）：ffmpeg 逐段 -ss/-t 切片后每段物理时长会略大于计划值
    #（实测 4 段合计 +0.09s），若计划刚好卡上限（如 65.0s）成片会溢出被 QC 拦截。
    # 故上限收紧 0.5s 作为安全边界；下限不动（避免无谓丢段）。
    DURATION_SAFETY_MARGIN_SEC = 0.5
    dur_max = max(dur_min + 1.0, dur_max - DURATION_SAFETY_MARGIN_SEC)

    prod_ctx = _extract_product_context(spec_data)

    # —— 商品锚点契约（project-4 v2 规范 P0，可选接入）——
    # spec.options.product_anchor 存在时，改用「句级三分类 → 3~12s 窗口白名单」
    # 取代原 build_blocks（后者把 729 句合并成 27 个 30~100s 巨型块，粒度
    # 过粗，既无法判定关键片段，也会因夹带他品词整块丢弃可用素材）。
    anchor = None
    anchor_windows: List[Dict[str, Any]] = []
    anchor_meta: Dict[str, Any] = {}
    try:
        from src.tools.product_anchor import load_anchor, build_eligible_windows
        anchor = load_anchor(spec_data)
    except Exception as e:  # noqa: BLE001
        print(f"[BUILD-PLAN][WARN] 商品锚点加载失败，退回原选段逻辑: {e}")
    if anchor:
        # CTA/现货 类必备卖点此前被 INVENTORY_PATTERNS 整体拉黑（G-02）。
        # 锚点模式只保留换款/离场过滤；价格检测仍由 find_price_matches 承担。
        constraints = dict(constraints or {})
        _bl = dict(constraints.get("blacklist") or {})
        _bl["inventory"] = []
        if not _bl.get("changover"):
            _bl["changover"] = list(CHANGEOVER_PATTERNS)
        constraints["blacklist"] = _bl
        anchor_windows, anchor_meta = build_eligible_windows(
            segments, anchor, work_dir=work_dir)
        for w in anchor_windows:
            cats = set()
            for s in w["segments"]:
                cats.update(_classify(str(s.get("text", "")), prod_ctx=prod_ctx))
            w["categories"] = sorted(cats)
            w["scores"] = {
                c: round(_segment_score(
                    {"text": w["text"], "duration": w["dur"],
                     "wrist_motion": w.get("wrist_motion")}, c,
                    prod_ctx=prod_ctx), 2)
                for c in ("hook", "fabric", "craft_detail", "fit",
                          "styling", "decision_closing")
            }
        blocks, rejected = list(anchor_windows), []
    else:
        blocks, rejected = build_blocks(segments, constraints, prod_ctx=prod_ctx)

    meta = {"funnel": {}, "rejected_count": len(rejected),
            "candidate_blocks": len(blocks), "notes": []}
    if norm_scene_cuts:
        meta["scene_cuts"] = {os.path.basename(k): len(v) for k, v in norm_scene_cuts.items()}
        meta["scene_cuts_count"] = sum(len(v) for v in norm_scene_cuts.values())
    if anchor:
        meta["notes"].append(
            f"商品锚点白名单 {len(blocks)} 窗 / "
            f"{anchor_meta.get('eligible_total_sec', 0):.1f}s"
            f"（句级三分类 + 换款区间硬排除）")

    # R1：句末吸附容差改为**约束驱动**（唯一事实源 = constraints.slicing_rules）。
    # 参考成片实测偏移中位 0.03s / 最大 0.37s → 0.45s；旧的硬编码 2.0s 会跨句误切。
    global SNAP_TOLERANCE_SEC, SNAP_PAUSE_WINDOW_SEC, SNAP_PAUSE_MAX_OFFSET_SEC
    try:
        from src.tools.slicing_rules import load_slicing_rules, resolve_cut_params
        _cp = resolve_cut_params(load_slicing_rules(constraints))
        SNAP_TOLERANCE_SEC = float(_cp["snap_tolerance_sec"])
        SNAP_PAUSE_WINDOW_SEC = float(_cp["search_window_sec"])
        SNAP_PAUSE_MAX_OFFSET_SEC = float(_cp["max_offset_from_sentence"])
        meta["notes"].append(
            f"句末吸附容差 {SNAP_TOLERANCE_SEC}s / 气口窗口 {SNAP_PAUSE_WINDOW_SEC}s"
            f"（约束驱动）")
    except Exception:
        pass

    def _pauses_for(block: Dict[str, Any]) -> Optional[List[Tuple[float, float]]]:
        """取该块所属源素材的语音气口列表（R1）。"""
        if not pauses_by_source:
            return None
        sf = block.get("source_file") or ""
        if not sf:
            return None
        got = pauses_by_source.get(sf)
        if not got:
            # 归一化路径后再试一次（Windows 大小写/分隔符差异）
            key = os.path.normcase(os.path.abspath(sf))
            for k, v in (pauses_by_source or {}).items():
                if os.path.normcase(os.path.abspath(k)) == key:
                    got = v
                    break
        return got or None

    def quota(cat: str) -> Tuple[float, float]:
        lookup_cat = "fabric" if (cat == "craft_detail" and "craft_detail" not in funnel_c) else cat
        q = funnel_c.get(lookup_cat, {})
        return float(q.get("min", 0)), float(q.get("max", 0))

    order = ["hook", "fabric", "fit", "styling"]
    if "decision_closing" in funnel_c:
        order.append("decision_closing")
    # R6（2026-11-01）与 T7（2026-11-03）：品类漏斗预设字典与 spec 覆写机制。
    try:
        from src.tools.slicing_rules import load_slicing_rules, resolve_funnel_order
        _sr = load_slicing_rules(constraints)
        if _sr:
            _order = resolve_funnel_order(spec_data, constraints)
            if _order and _order != order:
                meta["notes"].append(f"漏斗顺序按品类预设/覆写: {' → '.join(order)} "
                                     f"→ {' → '.join(_order)}")
                order = list(_order)
                if "decision_closing" in funnel_c and "decision_closing" not in order:
                    order.append("decision_closing")
    except Exception as e:
        print(f"[BUILD-PLAN][WARN] 切片规则解析失败，用内置漏斗字典: {e}")
        cat_key = (spec_data.get("category") or
                   (spec_data.get("options") or {}).get("category") or
                   (spec_data.get("product") or {}).get("category"))
        if not cat_key and prod_ctx:
            full_title = f"{prod_ctx.get('title_line1', '')} {prod_ctx.get('title_line2', '')}"
            if any(w in full_title for w in ("裙", "半裙", "半身裙", "连衣裙")):
                cat_key = "skirt_dress"
            elif any(w in full_title for w in ("大衣", "外套", "羽绒服", "风衣", "皮衣", "棉服", "西装")):
                cat_key = "coat_outerwear"
        order = list(FUNNEL_ORDERS.get(cat_key) or FUNNEL_ORDERS["default"])
        if "decision_closing" in funnel_c and "decision_closing" not in order:
            order.append("decision_closing")

    # 按漏斗类别依次贪心选块（配额内取最高分；配额未满时按段边界修剪）
    chosen_by_cat: Dict[str, List[Dict[str, Any]]] = {}
    used_ids = set()
    for cat in order:
        q_min, q_max = quota(cat)
        if q_min <= 0:
            continue
        cands = [b for b in blocks
                 if (cat in b["categories"] or (cat == "craft_detail" and "fabric" in b["categories"]))
                 and id(b) not in used_ids]
        # T5: 对做工与面料类目候选块执行手部动作性（wrist_motion）动态加权打分
        # 仅当候选块此前未获得 wrist_motion（为 None）且能从源视频提取时，才基于实际特征重新计分，杜绝双重倍率叠加
        if cat in ("fabric", "craft_detail"):
            for b in cands:
                if b.get("wrist_motion") is None:
                    wm = _resolve_candidate_wrist_motion(b, raw_video_path)
                    if wm is not None:
                        b["wrist_motion"] = wm
                        b["scores"][cat] = round(_segment_score(
                            {"text": b.get("text", ""), "duration": b.get("dur", 0.0), "wrist_motion": wm},
                            cat, prod_ctx=prod_ctx), 2)
        cands.sort(key=lambda b: b["scores"].get(cat, 0), reverse=True)
        picked: List[Dict[str, Any]] = []
        acc = 0.0
        p_min, p_max, p_cnt = _hook_punch_params(constraints)
        target_limit = min(_hook_target_sec(constraints), q_max) if (cat == "hook" and p_cnt > 0) else q_min
        for b in cands:
            if acc >= target_limit and picked:
                break
            # R10 / T4: 钩子区提神快切档（punch_sec 1.5~2.8s 与常规段交替）
            if cat == "hook" and p_cnt > 0 and acc < _hook_target_sec(constraints):
                _cur = b
                _guard = 0
                punch_target = round((p_min + p_max) / 2.0, 2)    # 约 2.15s
                standard_target = _hook_segment_sec(constraints)  # 默认 4.0s
                while (_cur is not None and acc < _hook_target_sec(constraints)
                       and _guard < 6):
                    _guard += 1
                    # T4: 交替产出常规段（3.0~5.0s）与 punch 段（1.5~2.8s）
                    # 确保开场至少有一段提神快切与一段常规呼吸段
                    has_punch = any(p_min - 0.05 <= x["dur"] <= p_max + 0.05 for x in picked)
                    has_std = any(x["dur"] >= 3.0 for x in picked)
                    if not has_punch and len(picked) >= 1:
                        _want = min(_cur["dur"], punch_target)
                    elif not has_std and len(picked) >= 1:
                        _want = min(_cur["dur"], standard_target)
                    elif len(picked) % 2 == 1:
                        _want = min(_cur["dur"], punch_target)
                    else:
                        if len(cands) == 1 and not has_punch and p_min + 1.2 <= _cur["dur"] < standard_target + 1.2:
                            _want = punch_target
                        else:
                            _want = min(_cur["dur"], standard_target)

                    _pk = HOOK_KEYWORDS if len(picked) == 0 else None
                    tb = _trim_block_to_duration(
                        _cur, _want, prefer_keywords=_pk,
                        pauses=_pauses_for(_cur),
                        scene_cuts=_cuts_for(_cur))
                    if tb["dur"] < 1.0 or acc + tb["dur"] > q_max:
                        break
                    tb["_quota_cat"] = cat
                    picked.append(tb)
                    used_ids.add(id(_cur))
                    acc += tb["dur"]
                    _rem = tb.pop("remainder", None)
                    if _rem is not None and _rem["dur"] >= 1.0:
                        blocks.append(_rem)      # 余料也挂回池，供后续类别复用
                    if tb.get("_hard_cut"):
                        _cur = None
                        break
                    if _rem is None or _rem["dur"] < 1.0:
                        _cur = None
                        break
                    _cur = _rem
                if picked and picked[-1].get("_quota_cat") == cat:
                    continue
            if acc + b["dur"] <= q_max:
                picked.append(dict(b, _quota_cat=cat))
                used_ids.add(id(b))
                acc += b["dur"]
            elif acc < q_min:
                # 配额未满：从头部按段边界修剪；余料挂回池供后续类别复用
                tb = _trim_block_to_duration(
                    b, q_max - acc,
                    prefer_keywords=(HOOK_KEYWORDS if cat == "hook" else None),
                    pauses=_pauses_for(b),
                    scene_cuts=_cuts_for(b))
                if tb["dur"] >= 1.0:
                    tb["_quota_cat"] = cat
                    picked.append(tb)
                    used_ids.add(id(b))
                    acc += tb["dur"]
                    rem = tb.pop("remainder", None)
                    if rem is not None:
                        blocks.append(rem)
        if picked:
            meta["funnel"][cat] = round(acc, 2)
        else:
            meta["notes"].append(f"类别 {cat} 无合规候选（配额 {q_min}~{q_max}s）")
        chosen_by_cat[cat] = picked

    # 叙事排序：Hook 置顶 → 面料 → 版型 → 穿搭
    ordered_blocks: List[Dict[str, Any]] = []
    for cat in order:
        ordered_blocks.extend(chosen_by_cat.get(cat, []))

    total = round(sum(b["dur"] for b in ordered_blocks), 2)

    # 时长不足：用剩余高分层级块补齐（可重复调用：修剪后若跌破下限再补一次）
    def _top_up(ordered: List[Dict[str, Any]], total: float) -> float:
        if total >= dur_min:
            return total
        rest = [b for b in blocks if id(b) not in used_ids]
        rest.sort(key=lambda b: b["scores"].get("styling", 0) + b["scores"].get("fabric", 0)
                               + b["scores"].get("craft_detail", 0)
                               + b["scores"].get("decision_closing", 0),
                  reverse=True)
        # 需求 3：补齐时长也不得引入与商品无关的闲聊块——
        # 块文本若不含任何漏斗类目关键词（categories 为空）则跳过；
        # 否则会出现"他们坐船跟我们坐船有什么区别"这类无商品语义内容被拉进成片。
        semantic_rest = [b for b in rest if b.get("categories")]
        skipped = len(rest) - len(semantic_rest)
        if skipped:
            meta["notes"].append(f"补齐阶段跳过 {skipped} 个无商品语义闲聊块")
        for b in semantic_rest:
            if total >= dur_min:
                break
            need = dur_min - total
            tb = _trim_block_to_duration(b, min(b["dur"], need + 2.0),
                                        pauses=_pauses_for(b),
                                        scene_cuts=_cuts_for(b))
            if tb["dur"] >= 1.0:
                # 保持 decision_closing 在尾端
                closing_indices = [idx for idx, blk in enumerate(ordered)
                                   if blk.get("_quota_cat") == "decision_closing"
                                   or blk.get("categories") == ["decision_closing"]]
                if closing_indices:
                    ordered.insert(closing_indices[0], tb)
                else:
                    ordered.append(tb)
                used_ids.add(id(b))
                total = round(total + tb["dur"], 2)
        return total

    total = _top_up(ordered_blocks, total)
    if total < dur_min:
        meta["notes"].append(f"配额不足，已用补充块补齐至 {total}s（仍低于下限 {dur_min}s）")
    else:
        meta["notes"].append(f"配额补齐后总时长 {total}s")

    # 时长超出：从尾部逐块修剪/丢弃（优先保住 decision_closing，带无进展保护）
    guard = 0
    while total > dur_max and ordered_blocks and guard < 50:
        guard += 1
        excess = total - dur_max
        target_idx = -1
        # 若尾部为 decision_closing 且削减后会低于其配额，优先修剪之前的穿搭块
        closing_min = float(funnel_c.get("decision_closing", {}).get("min", 6.0) or 6.0)
        if (len(ordered_blocks) > 1 and
            ordered_blocks[-1].get("_quota_cat") == "decision_closing" and
            ordered_blocks[-1]["dur"] - excess < closing_min):
            non_closing = [k for k, blk in enumerate(ordered_blocks)
                           if blk.get("_quota_cat") != "decision_closing"]
            if non_closing:
                target_idx = non_closing[-1]
        target_block = ordered_blocks[target_idx]
        if target_block["dur"] - excess >= 1.0:
            tb = _trim_block_to_duration(target_block, target_block["dur"] - excess,
                                        pauses=_pauses_for(target_block),
                                        scene_cuts=_cuts_for(target_block))
            new_total = round(total - target_block["dur"] + tb["dur"], 2)
            if new_total < total - 0.05:  # 有实质进展才接受
                ordered_blocks[target_idx] = tb
                total = new_total
                continue
        # 无进展 → 丢弃该块
        ordered_blocks.pop(target_idx)
        total = round(sum(b["dur"] for b in ordered_blocks), 2)

    # 修剪后若跌破时长下限 → 再补一次（修剪与补齐存在先后依赖）
    if total < dur_min:
        total = _top_up(ordered_blocks, total)
        meta["notes"].append(f"修剪后补齐至 {total}s")

    meta["total_duration"] = total
    meta["target_range"] = [dur_min, dur_max]

    # R2（2026-11-01）：片段时长区间约束。
    # 参考成片 SSY410163 实测：5~10s 占 60%，中位 6.29s，最长 12.97s。
    # 此处只做"标记 + 修剪提示"，不改变总时长（总时长由 duration_range 主导）——
    # 过短片段（碎切）与过长片段（拖沓）记入 meta，交由 Agent 决策与 QC 复核。
    _sr_rules = {}
    try:
        from src.tools.slicing_rules import load_slicing_rules
        _sr_rules = load_slicing_rules(constraints)
    except Exception:
        _sr_rules = {}
    _cd = (_sr_rules.get("clip_duration") or {}) if _sr_rules else {}
    _cd_min = float(_cd.get("min_sec", 0) or 0)
    _cd_max = float(_cd.get("max_sec", 1e9))
    _cd_target = float(_cd.get("target_sec", 0) or 0)

    # R2（2026-11-01）：超长块按句末边界拆分，避免单段拖沓（参考片最长 12.97s）。
    if _cd_max < 1e9:
        _split_blocks: List[Dict[str, Any]] = []
        for _b in ordered_blocks:
            _split_blocks.extend(_split_long_block(_b, _cd_max, _cd_min, scene_cuts=_cuts_for(_b)))
        if len(_split_blocks) != len(ordered_blocks):
            meta["notes"].append(
                f"R2 超长块拆分：{len(ordered_blocks)} → {len(_split_blocks)} 段"
                f"（上限 {_cd_max}s）")
            ordered_blocks = _split_blocks
            total = round(sum(b["dur"] for b in ordered_blocks), 2)

    # —— 商品锚点守卫（K-05 卖点清单 / K-06 Hook 主体 / M05 单源上限 / C5）——
    # 修剪（_trim_block_to_duration / R2 拆分）会重建 dict 并丢失窗口字段，
    # 故按**修剪后的真实文本**重新打标，保证标签反映成片实际内容。
    anchor_stats: Dict[str, Any] = {}
    if anchor:
        from src.tools.product_anchor import enforce_selection, label_text

        def _find_window_id(b: Dict[str, Any]) -> str:
            sf = str(b.get("source_file") or "")
            bs, be = float(b.get("start", 0)), float(b.get("end", 0))
            best, best_ov = "", 0.0
            for w in anchor_windows:
                if str(w.get("source_file") or "") != sf:
                    continue
                ov = min(be, float(w["end"])) - max(bs, float(w["start"]))
                if ov > best_ov:
                    best, best_ov = str(w["window_id"]), ov
            return best

        def _relabel(b: Dict[str, Any]) -> None:
            lab = label_text(b.get("text", ""), anchor)
            a = dict(b.get("_anchor") or {})
            a.update({
                "product_tag": lab["product_tag"],
                "selling_points": lab["selling_points"],
                "hero_hits": lab["hero_hits"],
                "other_hits": lab["other_hits"],
                "subject_clear": lab["subject_clear"],
            })
            a["window_id"] = (a.get("window_id") or b.get("window_id")
                              or _find_window_id(b))
            a["reason"] = a.get("reason") or "商品锚点白名单窗口"
            b["_anchor"] = a

        for _b in list(blocks) + list(ordered_blocks):
            _relabel(_b)
        ordered_blocks, anchor_stats = enforce_selection(
            ordered_blocks, blocks, anchor, log=lambda m: print(m))
        total = round(sum(b["dur"] for b in ordered_blocks), 2)
        meta["total_duration"] = total
        meta["product_anchor"] = anchor_meta
        meta["anchor_selection"] = anchor_stats

    # 生成 clips
    clips = []
    for i, b in enumerate(ordered_blocks):
        # 类别标注优先级：① 该块由哪个漏斗配额选出（hook/fabric/fit/styling 语义准确）
        # ② ② 补齐块无配额来源 → 取块内得分最高的类别（避免按位置强制标注，
        #    否则补齐块会被误标为 hook，掩盖真实类目缺口）
        if b.get("_quota_cat"):
            cat = b["_quota_cat"]
        elif b["categories"]:
            # 补齐块不占用 hook 名额（hook 语义=开场黄金 3~8s）：取非 hook 的最高分类别
            non_hook = [c for c in b["categories"] if c != "hook"]
            pool = non_hook or b["categories"]
            cat = max(pool, key=lambda c: b["scores"].get(c, 0))
        else:
            cat = "styling"
        has_fabric_kw = any(k in b.get("text", "") for k in FABRIC_KEYWORDS)
        # 面料块推镜倍率：读约束（zoom_effect.zoom），并受 zoom_effect.max_zoom 钳制。
        # 2026-10-25：此前硬编码 1.3，改为约束驱动，改 yaml 即改行为。
        zoom_c = (constraints.get("zoom_effect", {}) or {})
        z_target = float(zoom_c.get("zoom", 1.3) or 1.3)
        z_max = float(zoom_c.get("max_zoom", 1.35) or 1.35)
        if z_target > z_max:
            z_target = z_max
        clip = {
            "id": f"c{i+1:02d}_{cat}",
            "st": round(b["start"], 3),
            "end": round(b["end"], 3),
            "dur": round(b["dur"], 3),
            "is_hook": (i == 0),
            "zoom": z_target if has_fabric_kw else 1.0,
            "y_anchor": float(zoom_c.get("y_anchor", 0.35) or 0.35),
            # 默认值，随后由下方「特效决策」按规则改写（hflip / split）。
            # 2026-10-24 修复：此前这里写死 "none" 且无任何决策逻辑，
            # 导致装配器里已完整实现的镜像/分屏成为永不触发的死代码。
            "effect": "none",
            "category": cat,
            "desc": (b.get("text", "")[:24] + "…") if len(b.get("text", "")) > 24 else b.get("text", ""),
            "full_text": b.get("text", ""),
        }
        _b_segs = [
            {"start": round(float(s.get("start", 0.0) or 0.0), 3),
             "end": round(float(s.get("end", 0.0) or 0.0), 3),
             "text": str(s.get("text", "") or "")}
            for s in (b.get("segments") or [])
            if isinstance(s, dict)
        ]
        if _b_segs:
            clip["text_segments"] = _b_segs

        if b.get("source_file"):
            clip["source_file"] = b["source_file"]
            clip["source_tag"] = b.get("source_tag", "")
        for feat_k in ("wrist_motion", "ankles_in_frame", "span", "body_h", "framing"):
            if b.get(feat_k) is not None:
                clip[feat_k] = b[feat_k]
        # R2：时长区间标记（供 Agent 决策与 QC 复核；不改时长本身）
        if _cd_min or _cd_max < 1e9:
            clip["duration_in_range"] = bool(
                _cd_min <= clip["dur"] <= _cd_max)
        # clip_schema（v2 规范 §2.4）：每个分镜 MUST 可回溯到白名单窗口
        if anchor:
            a = b.get("_anchor") or {}
            clip.update({
                "source_block_id": a.get("window_id", ""),
                "product_tag": a.get("product_tag", "本品"),
                "selling_point": a.get("selling_points", []),
                "selection_reason": a.get("reason", ""),
                "text_hero": a.get("hero_hits", []),
                "text_other": a.get("other_hits", []),
                "visual_hero": None, "visual_other": None,
                "ocr_hero": None, "ocr_other": None,
            })
        clips.append(clip)

    if not clips:
        raise ValueError("未能在素材中选出任何合规分镜块（可能全部命中黑名单）")

    # V4.5 开场 0–10s 强制快切门禁：消除 12s 零切点催眠开场
    clips, _opening_notes = enforce_opening_pacing_cuts(clips, constraints)
    if _opening_notes:
        meta["notes"].extend(_opening_notes)
        total = round(sum(float(c.get("dur") or (float(c["end"]) - float(c["st"]))) for c in clips), 2)

    # ————————————————————————————————————————————————————————————
    # 特效决策（2026-10-24）：effect 从"写死常量"改为**决策变量**
    # ————————————————————————————————————————————————————————————
    # 此前 clip["effect"] 恒为 "none"，导致装配器里已完整实现的
    # hflip（镜像）与 split（分屏对比）成为**永不触发的死代码**。
    # 现按下列规则决策：
    #   1) 挂角利益点贴纸：每个分镜一条，文字取该分镜的核心卖点
    #      （面料/工艺关键词优先，否则用类目短语）；
    #   2) 镜像 hflip：用于**非首镜**的 styling/fit 分镜，且素材里确实
    #      检测到背景文字（无文字则镜像没有违和点，无需遮挡）——
    #      实际遮挡由装配器用 OCR 定位后贴纸覆盖（SKILL 2.1）；
    #   3) 分屏 split：仅当 spec 显式提供 split_pairs（同商品两个不同色/款
    #      的时间点）时启用，避免凭空捏造"另一款"。
    mirror_c = (constraints.get("mirror_effect", {}) or {})
    split_c = (constraints.get("split_effect", {}) or {})
    sticker_c = (constraints.get("video_sticker", {}) or {})

    # —— 挂角贴纸：卖点短句 ——
    sticker_texts = _build_sticker_texts(clips, spec_data, sticker_c)
    for clip in clips:
        clip["sticker_text"] = sticker_texts.get(clip["id"], "")

    # —— 分屏决策：仅在 spec 显式给出配对时启用 ——
    # 优先于镜像（分屏是更强的表达形式，同一分镜不同时用两种）。
    # 分屏走独立的 hstack 渲染路径，**不经过 build_clip_filter**，
    # 因此不叠加推镜（zoom 置 1.0），避免 plan 里的 zoom 与实际渲染不一致。
    split_pairs = (spec_data.get("options", {}) or {}).get("split_pairs") or []
    if split_c.get("enabled", True) and split_pairs:
        pair = split_pairs[0]
        try:
            target = clips[1] if len(clips) > 1 else clips[0]
            target["effect"] = "split"
            target["zoom"] = 1.0
            target["split_pair_st"] = float(pair.get("st", target["st"]))
            target["split_label_left"] = pair.get("label_left", "")
            target["split_label_right"] = pair.get("label_right", "")
            target["effect_reason"] = "同商品双色/双款对比（SKILL 2.3）"
        except (TypeError, ValueError):
            pass

    # —— 镜像决策 ——
    if mirror_c.get("enabled", True) and len(clips) >= 3:
        # 只对第 2 个及以后的分镜启用（首镜是黄金 3 秒 Hook，不宜镜像）；
        # 已被分屏占用的分镜跳过（分屏优先）。
        for clip in clips[1:]:
            if clip.get("effect") != "none":
                continue
            if clip.get("category") in ("styling", "fit") and clip.get("zoom", 1.0) <= 1.0:
                clip["effect"] = "hflip"
                clip["effect_reason"] = "打破连续分镜的站位单一感（SKILL 2.1）"
                break   # 每条成片最多镜像 1 处，避免观感割裂

    effect_count = {}
    for c in clips:
        effect_count[c.get("effect", "none")] = effect_count.get(c.get("effect", "none"), 0) + 1
    print(f"[BUILD-PLAN] 特效决策: {effect_count}（挂角贴纸 "
          f"{sum(1 for c in clips if c.get('sticker_text'))} 个）")

    options = spec_data.get("options", {}) or {}
    sources_in_plan = sorted({c["source_file"] for c in clips if c.get("source_file")})

    # 切片规则自检报告（R1~R6）——写入 plan 供 Agent 复核与 QC 断言消费
    # 注：此处为**初值**。画面特征（R3/R4）由 agent_director 在 plan 落盘前补齐，
    # 故完整判定由 director 侧重算并覆盖（见 AgentDirector.run_director_workflow）。
    _slicing_report = {}
    try:
        from src.tools.slicing_rules import evaluate_plan_slicing
        _slicing_report = evaluate_plan_slicing(
            clips, spec_data, constraints)
        for _c in _slicing_report.get("checks", []):
            if not _c.get("passed"):
                meta["notes"].append(
                    f"切片规则 {_c['id']} 未通过（WARN）：{_c.get('detail')}")
    except Exception as e:
        print(f"[BUILD-PLAN][WARN] 切片规则评估失败（不阻断）: {e}")
    plan = {
        "project_id": spec_data.get("project_id", "demo"),
        "editorial_template": template_id,
        "opening_question": options.get("opening_question", ""),
        "segment_observations": options.get("segment_observations", []),
        "raw_video_path": os.path.abspath(raw_video_path),
        "multi_source": len(sources_in_plan) > 1,
        "sources_used": sources_in_plan,
        "total_expected_duration": total,
        "clips": clips,
        "brand": spec_data.get("brand", {}) or {},
        # Hook 卡 / CTA 文案一律由任务契约派生（2026-10-26：修复此前硬编码
        # 为卫衣款文案的问题，保证任意商品的成片文案准确对应其 job_spec）
        "hook_card": {"text": _derive_hook_text(spec_data), "dur": 2.5, "y": 280},
        "cta": {"text": _derive_cta_text(spec_data), "dur": 2.5},
        "boom": {"volume": 0.45, "file": "boom.wav"},
        "subtitles": {"keywords": options.get("highlight_keywords", [])},
        "slicing_rules": _slicing_report,
        "selection_meta": meta,
        "meta": meta,
        "product_anchor": {
            "enabled": bool(anchor),
            "anchor_path": anchor_meta.get("anchor_path", ""),
            "eligible_windows": anchor_meta.get("eligible_windows", 0),
            "eligible_total_sec": anchor_meta.get("eligible_total_sec", 0),
            "windows_by_selling_point": anchor_meta.get("windows_by_selling_point", {}),
            "negative_terms": ((anchor or {}).get("product", {})
                               .get("negative_terms", [])),
            # 视觉通道复核结论（V-01）：整段硬排除的源，QC C10 按此复检
            "forbidden_windows": ((anchor or {}).get("product", {})
                                  .get("forbidden_windows", []) or []),
            "visual_excluded_sources": anchor_meta.get(
                "visual_excluded_sources", []),
            "selling_point_levels": {
                k: (v or {}).get("level", "")
                for k, v in ((anchor or {}).get("selling_points") or {}).items()
            },
            "gates": (anchor or {}).get("gates", {}),
            "selection": anchor_stats,
        },
    }
    if cache_key and work_dir:
        from src.tools.stage_cache import save_stage
        save_stage(work_dir, "plan", cache_key, plan)
    return plan


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="泛化分镜编译器")
    parser.add_argument("--video", required=True)
    parser.add_argument("--segments", required=True, help="ASR 片段 JSON（[{start,end,text}]）")
    parser.add_argument("--spec", default="job_spec.json")
    parser.add_argument("--constraints", default="contracts/constraints.yaml")
    parser.add_argument("--cuts", default=None, help="场景检测 JSON（可选）")
    parser.add_argument("--out-json", required=True)
    args = parser.parse_args(argv)

    import yaml
    with open(args.segments, "r", encoding="utf-8") as f:
        segments = json.load(f)
    with open(args.spec, "r", encoding="utf-8") as f:
        spec = json.load(f)
    constraints = {}
    if os.path.exists(args.constraints):
        with open(args.constraints, "r", encoding="utf-8") as f:
            constraints = yaml.safe_load(f)

    cuts = None
    if args.cuts and os.path.exists(args.cuts):
        with open(args.cuts, "r", encoding="utf-8") as f:
            cuts = json.load(f).get("cuts")

    plan = build_plan(args.video, segments, spec, constraints, scene_cuts=cuts)

    print(f"[PLAN] 总时长 {plan['total_expected_duration']}s | {len(plan['clips'])} 个分镜")
    for c in plan["clips"]:
        print(f"       {c['id']}: {c['st']:.2f}~{c['end']:.2f}s ({c['dur']:.2f}s) "
              f"zoom={c['zoom']} | {c['desc']}")
    print(f"[PLAN] 选段审计: {plan['selection_meta']}")

    os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    print(f"[PLAN] plan.json 已生成: {args.out_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
