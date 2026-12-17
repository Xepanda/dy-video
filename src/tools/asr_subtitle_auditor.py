# -*- coding: utf-8 -*-
"""
asr_subtitle_auditor.py - ASR 字幕校对与口播完整性原子化审计工具 (V3.6)
==========================================================================
面向 AI Agent 视觉导演的诊断与门禁工具：
  1. 在 `subtitle_replacements` 生效后，逐镜检查是否存在未校对的高置信度 ASR 同音错字；
  2. 拦截非商品介绍的直播过场废话（如「我们就过了」「把那个外套拿下」），确保成片紧扣「清晰介绍商品」；
  3. 识别暴露在拼接边界的未说完断句（候选 `INCOMPLETE_SENTENCE` / `TRUNCATED_WORD` 风险，
     或句末悬空连词如「但是」「因为」「并且」「所以说」）；
  4. 为 AI Agent 自动汇总 `suggested_subtitle_replacements`（供 Agent 结合原声/台词复核确认，
     绝不未经 Agent 确认擅自杜撰改写事实）。
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

DEFAULT_TYPO_RULES_PATH = os.path.join(PROJECT_ROOT, "contracts", "asr_typo_rules.yaml")

_TRAILING_PUNCT_RE = re.compile(r"[\s，,。\.！!？\?；;：:、…~～\"'”’）\)]+$")
_ZH_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def load_asr_typo_rules(rules_path: Optional[str] = None) -> Dict[str, Any]:
    path = rules_path or DEFAULT_TYPO_RULES_PATH
    if not path or not os.path.isfile(path):
        return {
            "high_confidence_typos": {},
            "off_product_fillers": [],
            "dangling_tail_tokens": [],
        }
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return {
        "high_confidence_typos": data.get("high_confidence_typos") or {},
        "off_product_fillers": data.get("off_product_fillers") or [],
        "dangling_tail_tokens": data.get("dangling_tail_tokens") or [],
    }


def apply_subtitle_replacements(text: str, replacements: Optional[Dict[str, str]] = None) -> str:
    """按长词优先顺序应用经 Agent 审核的同音错字替换表。"""
    out = str(text or "")
    if not replacements or not isinstance(replacements, dict):
        return out
    for wrong, fixed in sorted(replacements.items(), key=lambda kv: len(str(kv[0])), reverse=True):
        w_s = str(wrong or "")
        f_s = str(fixed or "")
        if w_s and f_s and w_s in out:
            out = out.replace(w_s, f_s)
    return out


def audit_clips_speech_and_subtitles(
    clips: Sequence[Dict[str, Any]],
    *,
    subtitle_replacements: Optional[Dict[str, str]] = None,
    rules_path: Optional[str] = None,
    strict_completeness: bool = False,
) -> Dict[str, Any]:
    """对一组候选或已编译分镜执行字幕校对、过场废话与口播完整性审查。"""
    rules = load_asr_typo_rules(rules_path)
    typos_map: Dict[str, Any] = rules["high_confidence_typos"]
    fillers: List[str] = [str(x) for x in rules["off_product_fillers"] if str(x).strip()]
    dangling_tails: List[str] = [str(x) for x in rules["dangling_tail_tokens"] if str(x).strip()]

    block_issues: List[Dict[str, Any]] = []
    warn_issues: List[Dict[str, Any]] = []
    suggested_replacements: Dict[str, str] = {}
    clip_reports: List[Dict[str, Any]] = []

    for idx, c in enumerate(clips, 1):
        cid = str(c.get("id") or c.get("candidate_id") or f"clip_{idx:02d}")
        raw_text = str(c.get("full_text") or c.get("text") or c.get("desc") or "").strip()
        effective_text = apply_subtitle_replacements(raw_text, subtitle_replacements)
        stripped_end = _TRAILING_PUNCT_RE.sub("", effective_text)
        zh_chars = _ZH_CHAR_RE.findall(effective_text)

        clip_typos: List[Dict[str, str]] = []
        clip_fillers: List[str] = []
        clip_completeness: List[str] = []

        # 1. 高置信度 ASR 同音错字检查
        for wrong_tok, meta in typos_map.items():
            w_tok = str(wrong_tok or "").strip()
            if not w_tok or w_tok not in effective_text:
                continue
            fix_val = str((meta or {}).get("fix") or "").strip() if isinstance(meta, dict) else str(meta or "").strip()
            reason = str((meta or {}).get("reason") or "疑似 ASR 同音错别字") if isinstance(meta, dict) else "疑似 ASR 同音错别字"
            clip_typos.append({"wrong": w_tok, "suggested_fix": fix_val, "reason": reason})
            manual_review = ("人工核对" in reason) or ("需人工" in reason)
            if fix_val and not manual_review:
                suggested_replacements[w_tok] = fix_val
            block_issues.append(
                {
                    "type": "ASR_TYPO_UNPROOFREAD",
                    "clip_id": cid,
                    "token": w_tok,
                    "suggested_fix": fix_val,
                    "text": effective_text[:60],
                    "detail": (
                        f"分镜 {cid} 存在未校对 ASR 错字「{w_tok}」（{reason}）"
                        + (
                            "，请人工核对原声后修正"
                            if manual_review
                            else (f"，建议在 subtitle_replacements 中校对为「{fix_val}」" if fix_val else "，建议核对原声或替换为清晰片段")
                        )
                    ),
                }
            )

        # 2. 非商品介绍直播过场废话检查
        for fl in fillers:
            if fl in effective_text:
                clip_fillers.append(fl)
                block_issues.append(
                    {
                        "type": "OFF_PRODUCT_FILLER",
                        "clip_id": cid,
                        "token": fl,
                        "text": effective_text[:60],
                        "detail": f"分镜 {cid} 含非商品介绍的直播过场/切品废话「{fl}」: '{effective_text[:45]}'",
                    }
                )

        # 3. 口播完整性检查（候选风险 + 句末悬空连词 + 极短孤立碎片）
        risks = [str(r) for r in (c.get("risks") or [])]
        if "INCOMPLETE_SENTENCE" in risks or "TRUNCATED_WORD" in risks:
            msg = f"分镜 {cid} 存在未闭合断句/吞字风险 ({[r for r in risks if r in ('INCOMPLETE_SENTENCE', 'TRUNCATED_WORD')]})"
            clip_completeness.append(msg)
            issue_obj = {
                "type": "INCOMPLETE_SPEECH_BOUNDARY",
                "clip_id": cid,
                "text": effective_text[:60],
                "detail": msg,
            }
            if strict_completeness:
                block_issues.append(issue_obj)
            else:
                warn_issues.append(issue_obj)

        for tail in dangling_tails:
            if stripped_end.endswith(tail):
                msg = f"分镜 {cid} 句末停在悬空连词/未完短语「{tail}」: '{effective_text[-24:]}'"
                clip_completeness.append(msg)
                issue_obj = {
                    "type": "DANGLING_SENTENCE_TAIL",
                    "clip_id": cid,
                    "token": tail,
                    "text": effective_text[:60],
                    "detail": msg,
                }
                if strict_completeness:
                    block_issues.append(issue_obj)
                else:
                    warn_issues.append(issue_obj)
                break

        if 0 < len(zh_chars) < 4 and not c.get("is_hook"):
            msg = f"分镜 {cid} 口播极短碎片化（仅 {len(zh_chars)} 字: '{effective_text}'），建议合并相邻语段或剔除"
            clip_completeness.append(msg)
            warn_issues.append(
                {
                    "type": "FRAGMENTED_SHORT_SPEECH",
                    "clip_id": cid,
                    "text": effective_text,
                    "detail": msg,
                }
            )

        clip_reports.append(
            {
                "clip_id": cid,
                "candidate_id": c.get("candidate_id") or cid,
                "raw_text": raw_text,
                "effective_text": effective_text,
                "typos": clip_typos,
                "fillers": clip_fillers,
                "completeness_issues": clip_completeness,
                "clean": not (clip_typos or clip_fillers or clip_completeness),
            }
        )

    return {
        "schema_version": "1.0",
        "passed": len(block_issues) == 0,
        "clip_count": len(clips),
        "block_count": len(block_issues),
        "warn_count": len(warn_issues),
        "block_issues": block_issues,
        "warn_issues": warn_issues,
        "suggested_subtitle_replacements": suggested_replacements,
        "clips": clip_reports,
    }


def audit_run_subtitles(
    work_dir: str,
    *,
    proposal_path: Optional[str] = None,
    strict_completeness: bool = False,
) -> Dict[str, Any]:
    """针对指定运行目录（提案草稿、已编译计划或冻结候选池）执行字幕校对与口播完整性审计。"""
    sub_repls: Dict[str, str] = {}
    target_clips: List[Dict[str, Any]] = []
    source_mode = "candidates"

    cands_path = os.path.join(work_dir, "analysis", "candidates.json")
    cand_by_id: Dict[str, Dict[str, Any]] = {}
    if os.path.isfile(cands_path):
        with open(cands_path, "r", encoding="utf-8") as f:
            all_cands = json.load(f)
        cand_by_id = {str(c.get("candidate_id") or ""): c for c in all_cands if isinstance(c, dict)}

    missing_candidate_ids: List[str] = []
    if proposal_path:
        abs_prop = os.path.abspath(proposal_path)
        if not os.path.isfile(abs_prop):
            raise FileNotFoundError(f"提案文件不存在: {abs_prop}")
        source_mode = "proposal"
        with open(abs_prop, "r", encoding="utf-8") as f:
            prop = json.load(f)
        if "proposals" in prop and isinstance(prop["proposals"], list) and prop["proposals"]:
            prop = prop["proposals"][0]
        sub_repls = dict(prop.get("subtitle_replacements") or {})
        for cid in prop.get("ordered_candidate_ids") or []:
            if str(cid) in cand_by_id:
                target_clips.append(cand_by_id[str(cid)])
            else:
                missing_candidate_ids.append(str(cid))
    else:
        val_plan = os.path.join(work_dir, "validated_plan.json")
        if os.path.isfile(val_plan):
            source_mode = "validated_plan"
            with open(val_plan, "r", encoding="utf-8") as f:
                plan = json.load(f)
            sub_repls = dict((plan.get("subtitles") or {}).get("replacements") or {})
            target_clips = list(plan.get("clips") or [])
        else:
            # 尚未提交提案时，审计全部合格候选池，提前暴露候选池里的同音错字供导演选片与校对参考
            target_clips = [c for c in cand_by_id.values() if c.get("eligible") is True]

    res = audit_clips_speech_and_subtitles(
        target_clips,
        subtitle_replacements=sub_repls,
        strict_completeness=strict_completeness,
    )
    res["work_dir"] = os.path.abspath(work_dir)
    res["source_mode"] = source_mode
    if missing_candidate_ids:
        res["missing_candidate_ids"] = missing_candidate_ids
    return res
