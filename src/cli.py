# -*- coding: utf-8 -*-
"""
src.cli - dy-video V3.3 统一视觉导演阶段 CLI 契约入口
====================================================
支持外部多模态 Agent (AGY / Codex / Claude Code) 独立调度的标准化工具：
  python -m src.cli prepare --spec <path_to_job_spec.json>
  python -m src.cli analyze --run <work_dir_or_run_context>
  python -m src.cli inspect-candidate --run <work_dir> [--ids ...] [--role ...] [--gray-zone]
  python -m src.cli validate-plan --run <work_dir> --proposal <proposal.json>
  python -m src.cli render --run <work_dir>
  python -m src.cli inspect-render --run <work_dir>
  python -m src.cli qc --run <work_dir>
  python -m src.cli deliver --run <work_dir>
  python -m src.cli status --run <work_dir>

契约规范：
  - 标准输出 (stdout) 唯一定向输出可直接被 Agent 解析的纯结构化 JSON；
  - 过程文本、进度与详细日志重定向至对应的 run/stage 日志与 stderr；
  - 发生任何错误、校验失败或硬门禁阻断时，返回非零退出码 (1 / 2)。
"""

import os
import sys
import json
import argparse
from typing import Dict, Any

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

from src.runtime.stage_services import (
    stage_fetch_product,
    stage_prepare,
    stage_analyze,
    stage_inspect_candidate,
    stage_validate_plan,
    stage_render,
    stage_inspect_render,
    stage_qc,
    stage_deliver,
    stage_status,
)


def _output_json(payload: Dict[str, Any], exit_code: int = 0) -> None:
    try:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception as e:
        print(f'{{"error": "JSON 序列化异常: {str(e)}"}}')
    sys.exit(exit_code)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.cli",
        description="dy-video V3.3 Agent-First 视觉导演媒体处理与质量门禁 CLI",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="子命令列表")

    # 0. fetch-product (V3.4)
    p_fetch = subparsers.add_parser("fetch-product", help="从抖音商品链接抓取商品名称、属性、卖点与主图，并可选写入 job_spec.json")
    p_fetch.add_argument("--url", required=True, help="抖音/抖店商品详情链接（支持粘贴含链接的分享文本）")
    p_fetch.add_argument("--project", default=None, help="项目根目录或素材目录（可选，用于下载参考图到 product_ref/ 并扫描源视频）")
    p_fetch.add_argument("--spec-out", default=None, help="将抓取结果合并输出到指定的 job_spec.json 路径（可选）")
    p_fetch.add_argument("--max-images", type=int, default=4, help="最多下载商品参考图数量（默认 4）")
    p_fetch.add_argument("--timeout-ms", type=int, default=30000, help="页面加载超时毫秒数（默认 30000）")

    # 1. prepare
    p_prepare = subparsers.add_parser("prepare", help="初始化任务运行环境、素材白名单与快照")
    p_prepare.add_argument("--spec", required=True, help="job_spec.json 任务契约路径")
    p_prepare.add_argument("--run-id", default=None, help="显式指定运行编号（可选）")
    p_prepare.add_argument("--resume", action="store_true", default=False, help="恢复已有运行编号的工作区，校验任务指纹而不重置历史文件")

    # 2. analyze
    p_analyze = subparsers.add_parser("analyze", help="执行 ASR、顺序3点抽帧、混合视觉打分、候选冻结与联系表生成")
    p_analyze.add_argument("--run", required=True, help="work/<run_id> 目录或 run_context.json 路径")

    # 2.5 inspect-candidate (V3.3)
    p_insp_c = subparsers.add_parser("inspect-candidate", help="按 ID 或条件钻取候选详情、相邻上下文与 3 点原帧")
    p_insp_c.add_argument("--run", required=True, help="work/<run_id> 目录路径")
    p_insp_c.add_argument("--ids", default="", help="逗号分隔的 candidate_id 列表")
    p_insp_c.add_argument("--role", default="", help="按叙事角色筛选（HOOK/FABRIC/FIT/STYLING/COLOR/CLOSING）")
    p_insp_c.add_argument("--keyword", default="", help="按口播关键词筛选")
    p_insp_c.add_argument("--gray-zone", action="store_true", default=False, help="仅筛选视觉灰区/UNCERTAIN 候选")
    p_insp_c.add_argument("--top", type=int, default=10, help="返回上限条数（默认 10）")

    # 2.6 audit-subtitles (V3.6)
    p_audit_sub = subparsers.add_parser("audit-subtitles", help="审计候选池/提案/成片计划中的 ASR 错字、直播过场废话与断句完整性")
    p_audit_sub.add_argument("--run", required=True, help="work/<run_id> 目录路径")
    p_audit_sub.add_argument("--proposal", default=None, help="可选：待审计的 sequence_proposal.json 路径")
    p_audit_sub.add_argument("--strict", action="store_true", default=False, help="将句末悬空连词与未闭合断句提升为阻断项")

    # 3. validate-plan
    p_validate = subparsers.add_parser("validate-plan", help="审计外部 Agent 提交的分镜提案（支持 v3.2/v3.3 契约）")
    p_validate.add_argument("--run", required=True, help="work/<run_id> 目录路径")
    p_validate.add_argument("--proposal", required=True, help="Agent 生成的 sequence_proposal.json 路径")

    # 4. render
    p_render = subparsers.add_parser("render", help="基于通过审计的计划渲染成片与封面")
    p_render.add_argument("--run", required=True, help="work/<run_id> 目录路径")

    # 4.5 inspect-render (V3.3)
    p_insp_r = subparsers.add_parser("inspect-render", help="生成成片全部接缝 3 帧对照拼图与局部修复建议（只读）")
    p_insp_r.add_argument("--run", required=True, help="work/<run_id> 目录路径")

    # 5. qc
    p_qc = subparsers.add_parser("qc", help="执行工程技术 QC、接缝连续性审计与内容 Editorial QC 门禁")
    p_qc.add_argument("--run", required=True, help="work/<run_id> 目录路径")

    # 6. deliver
    p_deliver = subparsers.add_parser("deliver", help="核验双质检通过与文件指纹，签发正式交付清单")
    p_deliver.add_argument("--run", required=True, help="work/<run_id> 目录路径")

    # 6.5 log-excel (V3.6)
    p_excel = subparsers.add_parser("log-excel", help="将已交付视频的商品与质检信息追加写入每日 Excel 台账，或查询历史已做 SKU")
    p_excel.add_argument("--run", default=None, help="已完成 deliver 的 work/<run_id> 目录路径")
    p_excel.add_argument("--excel", default=None, help="Excel 文件路径（默认 workspace/daily_production_ledger.xlsx）")
    p_excel.add_argument("--publish-video", default=None, help="可选：最终归档发布视频路径")
    p_excel.add_argument("--publish-cover", default=None, help="可选：最终归档 3:4 封面路径")
    p_excel.add_argument("--source-account", default=None, help="可选：素材来源账号标签（如 主号 / 矩阵号）")
    p_excel.add_argument("--phone-cleaned", default=None, help="可选：手机临时素材清理状态")
    p_excel.add_argument("--notes", default=None, help="可选：导演审片与字幕校对备注")
    p_excel.add_argument("--date", default=None, help="可选：记录日期 YYYY-MM-DD")
    p_excel.add_argument("--list", action="store_true", default=False, help="查询历史台账记录与已做 SKU 列表")
    p_excel.add_argument("--check-sku", default=None, help="按 SKU 查询历史产出记录")

    # 7. status
    p_status = subparsers.add_parser("status", help="查询任务阶段进度与状态信息")
    p_status.add_argument("--run", required=True, help="work/<run_id> 目录路径")

    args = parser.parse_args()

    if not args.subcommand:
        parser.print_help(sys.stderr)
        return 2

    real_stdout = sys.stdout
    sys.stdout = sys.stderr

    try:
        res = None
        exit_code = 0

        if args.subcommand == "fetch-product":
            res = stage_fetch_product(
                url=args.url,
                project_arg=args.project,
                spec_out=args.spec_out,
                max_images=int(args.max_images),
                timeout_ms=int(args.timeout_ms),
            )
            exit_code = 0 if res.get("status") == "FETCHED" else 1

        elif args.subcommand == "prepare":
            res = stage_prepare(spec_path=args.spec, run_id=args.run_id, resume=args.resume)
            exit_code = 0 if res.get("status") in ("PREPARED", "RESUMED") else 1

        elif args.subcommand == "analyze":
            res = stage_analyze(run_arg=args.run)
            exit_code = 0 if res.get("status") == "ANALYZED" else 1

        elif args.subcommand == "inspect-candidate":
            id_list = [x.strip() for x in args.ids.split(",") if x.strip()] if args.ids else None
            res = stage_inspect_candidate(
                run_arg=args.run,
                ids=id_list,
                role=args.role or None,
                keyword=args.keyword or None,
                gray_zone_only=bool(args.gray_zone),
                top=int(args.top),
            )
            exit_code = 0 if res.get("status") == "OK" else 1

        elif args.subcommand == "audit-subtitles":
            from src.tools.asr_subtitle_auditor import audit_run_subtitles
            from src.runtime.stages.common import resolve_run_dir

            res = audit_run_subtitles(
                work_dir=resolve_run_dir(args.run),
                proposal_path=args.proposal,
                strict_completeness=bool(args.strict),
            )
            exit_code = 0 if res.get("passed") else 1

        elif args.subcommand == "validate-plan":
            res = stage_validate_plan(run_arg=args.run, proposal_path=args.proposal)
            exit_code = 0 if res.get("status") == "PLAN_VALIDATED" else 1

        elif args.subcommand == "render":
            res = stage_render(run_arg=args.run)
            exit_code = 0 if res.get("status") == "RENDERED" else 1

        elif args.subcommand == "inspect-render":
            res = stage_inspect_render(run_arg=args.run)
            exit_code = 0 if res.get("status") == "INSPECTED" else 1

        elif args.subcommand == "qc":
            res = stage_qc(run_arg=args.run)
            exit_code = 0 if res.get("dual_qc_passed") else 1

        elif args.subcommand == "deliver":
            res = stage_deliver(run_arg=args.run)
            exit_code = 0 if res.get("status") == "DELIVERED" else 1

        elif args.subcommand == "log-excel":
            from src.tools.daily_excel_ledger import (
                DEFAULT_EXCEL_PATH,
                append_from_delivered_run,
                query_ledger_records,
            )
            from src.runtime.stages.common import resolve_run_dir

            excel_target = args.excel or DEFAULT_EXCEL_PATH
            if args.list or args.check_sku:
                res = query_ledger_records(
                    excel_path=excel_target,
                    sku_filter=args.check_sku,
                    date_filter=args.date,
                )
                exit_code = 0
            else:
                if not args.run:
                    raise ValueError("log-excel 追加模式必须提供 --run <work_dir>（查询请用 --list 或 --check-sku）")
                res = append_from_delivered_run(
                    work_dir=resolve_run_dir(args.run),
                    excel_path=excel_target,
                    publish_video_path=args.publish_video,
                    publish_cover_path=args.publish_cover,
                    source_account=args.source_account,
                    phone_cleaned=args.phone_cleaned,
                    review_notes=args.notes,
                    date_str=args.date,
                )
                exit_code = 0

        elif args.subcommand == "status":
            res = stage_status(run_arg=args.run)
            exit_code = 0

        sys.stdout = real_stdout
        _output_json(res, exit_code=exit_code)

    except Exception as e:
        sys.stdout = real_stdout
        err_res = {
            "schema_version": "3.3",
            "status": "ERROR",
            "subcommand": args.subcommand,
            "error_type": type(e).__name__,
            "error_message": str(e),
        }
        _output_json(err_res, exit_code=1)

    return 0


if __name__ == "__main__":
    sys.exit(main())
