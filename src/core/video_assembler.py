#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
video_assembler.py - FFmpeg 音画物理强锁组装引擎与动态图层合成
===============================================================
1. 物理强锁：视频与音频共享相同 PTS 时间戳，杜绝口型偏差；
2. 零缓存污染：每次组装自动清空旧切片缓存，杜绝历史片段串音串画；
3. 动态时间轴实测：ffprobe 回测实际切片时长，杜绝时钟漂移；
4. 滤镜复合混流：
   - 毫秒精准 ASS 发光变色字幕烧录；
   - 0.0s~2.5s 极简黄金 Hook 悬浮卡片贴片；
   - 片尾 2.5s 行动召唤 (CTA) 搭配推荐贴片；
   - 0.0s Boom 45-90Hz 重音冲击波混音。
"""

import os
import sys
import json
import math
import time
import threading
import subprocess
from typing import Dict, Any, List, Tuple, Optional
from PIL import Image, ImageDraw, ImageFont
from src.graphics.sfx_generator import generate_sub_bass_boom
from src.graphics.ass_subtitles import generate_ass_subtitles
from src.graphics.video_overlays import (
    generate_platform_bar, generate_stage_sticker,
    generate_occlusion_patch, generate_split_labels,
    generate_magnifier_mask, generate_magnifier_ring,
    generate_model_size_badge,
)


def _hex_to_rgb(hex_color: str, default=(255, 255, 255)) -> Tuple[int, int, int]:
    """#RRGGBB → (r,g,b)。"""
    h = (hex_color or "").strip().lstrip("#")
    if len(h) == 6:
        try:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except ValueError:
            return default
    return default

OUT_W, OUT_H, FPS = 1080, 1920, 60
FONT_BOLD = "C:/Windows/Fonts/msyhbd.ttc" if os.name == "nt" else "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def run_cmd(
    cmd: List[str],
    cwd: str = None,
    desc: str = "",
    cancel_token: Any = None,
    timeout: Optional[float] = None,
    return_stderr: bool = False,
) -> str:
    """运行子进程并实时排空输出，支持取消令牌中断与进程树终止，杜绝管道缓冲死锁"""
    if cancel_token:
        is_c = getattr(cancel_token, "is_canceled", False)
        if callable(is_c):
            is_c = is_c()
        if is_c:
            from src.runtime.job_runner import JobCanceledError
            raise JobCanceledError(f"FFmpeg 执行已被取消 ({desc})")

    print(f"[FFMPEG] {desc or cmd[0]} ...", flush=True)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd
    )
    if cancel_token and hasattr(cancel_token, "register_process"):
        cancel_token.register_process(proc)

    stdout_chunks: List[str] = []
    stderr_chunks: List[str] = []

    def _drain(stream, chunks):
        try:
            for line in iter(stream.readline, ""):
                chunks.append(line)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    start_t = time.time()
    ret = None
    try:
        while True:
            if cancel_token:
                is_c = getattr(cancel_token, "is_canceled", False)
                if callable(is_c):
                    is_c = is_c()
                if is_c:
                    try:
                        from src.runtime.job_runner import terminate_process_tree
                        terminate_process_tree(proc)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    from src.runtime.job_runner import JobCanceledError
                    raise JobCanceledError(f"FFmpeg 执行已被用户取消 ({desc})")

            if timeout and (time.time() - start_t) > timeout:
                try:
                    from src.runtime.job_runner import terminate_process_tree
                    terminate_process_tree(proc)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                raise TimeoutError(f"FFmpeg 执行超时 ({timeout}s) ({desc})")

            ret = proc.poll()
            if ret is not None:
                break
            time.sleep(0.05)
    finally:
        if cancel_token and hasattr(cancel_token, "unregister_process"):
            cancel_token.unregister_process(proc)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    stdout = "".join(stdout_chunks)
    stderr = "".join(stderr_chunks)

    if ret != 0:
        err_msg = stderr[-1500:] if stderr else "未知错误"
        raise RuntimeError(f"FFmpeg 执行失败 ({desc}):\n{err_msg}")
    return stderr if return_stderr else stdout


def ffprobe_get_duration(path: str) -> float:
    """使用 ffprobe 测定文件精确物理时长"""
    out = run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        path
    ], desc=f"测定时长 {os.path.basename(path)}")
    return float(out.strip())


def build_clip_filter(
    clip: Dict[str, Any],
    zoom_c: Dict[str, Any] = None,
    playback_speed: float = 1.0,
) -> str:
    """构建单切片滤镜链：可选镜像 → 居中裁切 1080x1920 → 定时缓动推镜 → 帧率锁定 + PTS归零。

    支持的 clip 效果参数（plan.schema.json）：
      effect=hflip : 水平镜像（打破站位单一感）
      zoom>1.0     : 局部推镜特写（1.25~1.35x，锚点 y_anchor）
      effect=split : 由 render_clips 特殊处理（双输入 hstack），不经过本函数

    放大特效（2026-10-24 升级）：原先是一次性静态裁切（推镜立刻到位、无过渡），
    现改为**分镜内定时缓动推镜**——到达触发点后按 smoothstep 曲线推到目标倍率：
      触发点 = zoom_effect.trigger_sec（从分镜起点算）
      过渡   = zoom_effect.transition_sec（smoothstep 缓入缓出）
      锚点   = y_anchor（0.35h~0.65h，保证推镜时画面主体不跑位）
    触发点之前的画面保持原速静止构图，避免"一开始就动"抢注意力。
    """
    zoom_c = zoom_c or {}
    z = float(clip.get("zoom", 1.0) or 1.0)
    # 上限钳制：zoom_effect.max_zoom 是渲染与 QC 的共同硬上限。
    # 2026-10-25 接线：此前 max_zoom 只写在 constraints.yaml 里没有任何代码消费
    # （死键），改 yaml 不会改变行为；现在渲染端真实读取并钳制。
    z_max = float(zoom_c.get("max_zoom", 1.35) or 1.35)
    if z > z_max:
        z = z_max
    ya = float(clip.get("y_anchor", zoom_c.get("y_anchor", 0.35)) or 0.35)
    effect = clip.get("effect", "none")

    speed = float(playback_speed or clip.get("playback_speed") or 1.0)
    parts = []
    if effect == "hflip":
        parts.append("hflip")
    parts.append(f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=lanczos")
    parts.append(f"crop={OUT_W}:{OUT_H}:(iw-{OUT_W})/2:0")
    if abs(speed - 1.0) > 1e-4:
        parts.append(f"setpts=(PTS-STARTPTS)/{speed:.4f}")
    parts.append(f"fps={FPS}")

    zoom_on = bool(zoom_c.get("enabled", True))
    if z > 1.0 and zoom_on:
        trig_f = int(round(float(zoom_c.get("trigger_sec", 0.8)) * FPS))
        trans_f = max(1, int(round(float(zoom_c.get("transition_sec", 1.2)) * FPS)))
        easing = str(zoom_c.get("easing", "smoothstep"))
        k = f"min(1,max(0,(on-{trig_f})/{trans_f}))"
        ease = f"pow({k},2)*(3-2*{k})" if easing == "smoothstep" else k
        # zoompan：d=1 保证 1 输入帧 = 1 输出帧，on 为本分镜内的输出帧号
        # x/y 公式保证 y_anchor 处的点在推镜过程中保持不动（主体不跑位）
        parts.append(
            f"zoompan=z='1+({z}-1)*{ease}'"
            f":x='iw/2-(iw/2/zoom)'"
            f":y='ih*{ya}-(ih*{ya}/zoom)'"
            f":d=1:s={OUT_W}x{OUT_H}:fps={FPS}"
        )
    elif z > 1.0:
        # 关闭放大特效时回退到静态裁切（保持旧行为）
        parts.append(
            f"crop=w=iw/{z}:h=ih/{z}:x=(iw-iw/{z})/2:y=(ih-ih/{z})*{ya},"
            f"scale={OUT_W}:{OUT_H}"
        )

    parts.append("setsar=1,setpts=PTS-STARTPTS")
    return ",".join(parts)


def generate_hook_card(text: str, out_path: str,
                       width: int = 720, height: int = 168) -> str:
    """生成前 2.5 秒黄金 Hook 悬浮卡片 (香槟金细边框 + 半透明深褐底)

    尺寸说明（2026-10-25 全局统一 720）：
      SKILL.md §1.2 原写"超大视觉标题卡"宽 940~980px、高 160~180px。
      2026-10-25 决策**全局统一为 720px 宽**（不再保留 940~980 口径）：
      1080 画幅上 940~980 只剩左右各 50px 边距，且与顶部平台标识条（高 88px）
      争抢顶部空间。高度沿用 168px，仍落在 SKILL 的 160~180 区间内，
      宽度足以承载 10~12 字卖点且不压边；纵向位置由 plan.hook_card.y 动态
      给出，装配前已自动避让人物头顶（实测 y=310 → 占据 310~478）。

      尺寸来源：contracts/constraints.yaml 的 `hook_card.width/height`
      （由 VideoAssembler 注入，改 yaml 即改画面）。
    """
    w, h = int(width), int(height)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 半透明深褐胶囊底色
    d.rounded_rectangle([0, 0, w, h], radius=26, fill=(35, 20, 15, 220), outline=(226, 200, 142, 255), width=3)
    f_card = ImageFont.truetype(FONT_BOLD, 40)
    bbox = f_card.getbbox(text)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    d.text(((w - tw) // 2, (h - th) // 2 - 4), text, font=f_card, fill=(255, 235, 170, 255))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


def generate_cta_badge(text: str, out_path: str) -> str:
    """生成片尾 2.5 秒行动召唤 (CTA) 搭配推荐胶囊贴片"""
    w, h = 480, 100
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 高转化活力暖红底色
    d.rounded_rectangle([0, 0, w, h], radius=20, fill=(230, 45, 40, 235), outline=(255, 240, 200, 255), width=3)
    f_cta = ImageFont.truetype(FONT_BOLD, 28)
    bbox = f_cta.getbbox(text)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    d.text(((w - tw) // 2, (h - th) // 2 - 2), text, font=f_cta, fill=(255, 255, 255, 255))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


def build_transition_chain(n_clips: int, trans_on: bool, trans_d: float,
                           audio_xfade: bool,
                           timeline: Dict[str, Any] = None,
                           clip_ids: List[str] = None,
                           micro_afade_sec: float = 0.0,
                           sync_short: bool = False,
                           ) -> Tuple[List[str], str, str]:
    """构建切片间的转场/拼接滤镜链，返回 (滤镜片段, 视频末标签, 音频末标签)。

    两种模式（2026-11-02，R7 转场风格）：
      · **转场模式**（trans_on=True）：xfade 视频叠化 + acrossfade 音频交叉淡化。
        audio_xfade=False 时音频侧改用 concat（保持语音连续但不做淡化）。
      · **硬切模式**（trans_on=False）：用 concat 串接**全部**分镜。
        当 micro_afade_sec > 0 时，在切片拼接点注入 10ms 微淡化（afade），
        消除非零交叉截断引起的高频爆音（Click/Pop）。

    ⚠️ 硬切分支的两个历史陷阱（都已修复，勿回退）：
      1. 只接 `[0:v]`/`[0:a]` 而不串接第 2..N 段 → 成片只剩第 1 段。
         此前 transition_effect 恒 enabled，该分支从未被执行，缺陷一直潜伏。
      2. 音频链路误用 `null`（**视频**滤镜）→ ffmpeg 报
         "Media type mismatch between Parsed_null_1(video) and Parsed_anull(audio)"。
         音频侧只能用 `anull`，或干脆从 `0:a` 直接进 concat。

    本函数是纯逻辑的（不碰文件系统），故可被单元测试直接覆盖——
    滤镜链错误应在秒级暴露，而不是等 15 分钟的端到端流水线。
    """
    fc: List[str] = []
    if n_clips <= 0:
        return fc, "0:v", "0:a"
    if n_clips == 1:
        fc.append("[0:v]null[vbase]")
        fc.append("[0:a]anull[abase]")
        return fc, "vbase", "abase"

    if trans_on and n_clips >= 2:
        tl = timeline or {}
        ids = clip_ids or []
        c1 = ids[1] if len(ids) > 1 else None
        off1 = float(tl.get(c1, {}).get("start", 0.0)) if c1 else 0.0
        fc.append(f"[0:v][1:v]xfade=transition=fade:duration={trans_d:.3f}"
                  f":offset={off1:.3f}[vx1]")
        if audio_xfade:
            fc.append(f"[0:a][1:a]acrossfade=d={trans_d:.3f}:c1=tri:c2=tri[ax1]")
        else:
            fc.append("[0:a][1:a]concat=n=2:v=0:a=1[ax1]")
        for i in range(2, n_clips):
            cid = ids[i] if len(ids) > i else None
            off = float(tl.get(cid, {}).get("start", 0.0)) if cid else 0.0
            fc.append(f"[vx{i - 1}][{i}:v]xfade=transition=fade:duration={trans_d:.3f}"
                      f":offset={off:.3f}[vx{i}]")
            if audio_xfade:
                fc.append(f"[ax{i - 1}][{i}:a]acrossfade=d={trans_d:.3f}:c1=tri:c2=tri[ax{i}]")
            else:
                fc.append(f"[ax{i - 1}][{i}:a]concat=n=2:v=0:a=1[ax{i}]")
        return fc, f"vx{n_clips - 1}", f"ax{n_clips - 1}"

    # 硬切：concat 串接全部分镜（视频与音频各一条链）
    # 若配置了 micro_afade_sec（如 10ms），对音频段注入微淡入淡出防爆音
    tl = timeline or {}
    ids = clip_ids or []
    if micro_afade_sec > 0.0:
        for i in range(n_clips):
            cid = ids[i] if len(ids) > i else None
            clip_info = tl.get(cid, {}) if cid else (tl.get(str(i), {}) or tl.get(i, {}))
            if not clip_info and len(tl) == n_clips and not ids:
                try:
                    clip_info = list(tl.values())[i]
                except Exception:
                    clip_info = {}
            dur = float(clip_info.get("dur", 0.0) or 0.0)
            if dur <= 0.0 and clip_info.get("end") and clip_info.get("start"):
                dur = float(clip_info["end"]) - float(clip_info["start"])
            fade_d = min(micro_afade_sec, round(dur / 2.0, 3)) if dur > 0.0 else micro_afade_sec
            fades = [f"afade=t=in:st=0:d={fade_d:.3f}"]
            if sync_short and dur > 0.0:
                fades.insert(0, f"atrim=end_sample={round(dur * FPS) * 48000 // FPS}")
            if dur > 0.0:
                st_out = max(0.0, round(dur - fade_d, 3))
                fades.append(f"afade=t=out:st={st_out:.3f}:d={fade_d:.3f}")
            fc.append(f"[{i}:a]{','.join(fades)}[af{i}]")

    cur_v = "0:v"
    cur_a = "af0" if micro_afade_sec > 0.0 else "0:a"
    for i in range(1, n_clips):
        next_a = f"af{i}" if micro_afade_sec > 0.0 else f"{i}:a"
        fc.append(f"[{cur_v}][{i}:v]concat=n=2:v=1:a=0[vx{i}]")
        fc.append(f"[{cur_a}][{next_a}]concat=n=2:v=0:a=1[ax{i}]")
        cur_v, cur_a = f"vx{i}", f"ax{i}"
    return fc, cur_v, cur_a


#: 微缩放倍率安全下限。`crop` 只能从 >= 目标画幅的输入裁切，倍率 < 1.0
#: 会先把画面缩小再裁 1080x1920 → ffmpeg 直接报错，故强制钳位。
DEDUP_MIN_ZOOM = 1.0


def measure_ebur128_loudness(video_path: str) -> Dict[str, Optional[float]]:
    """实测成片 EBU R128 综合响度与真峰值（Issue #34 Item 3 闭环校验依据）。"""
    import re as _re
    out: Dict[str, Optional[float]] = {"integrated_lufs": None, "true_peak_dbtp": None}
    try:
        res = subprocess.run(
            ["ffmpeg", "-nostats", "-i", video_path,
             "-filter_complex", "ebur128=peak=true", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
    except Exception:
        return out
    for line in (res.stderr or "").splitlines():
        s = line.strip()
        if s.startswith("I:") and "LUFS" in s:
            m = _re.search(r"I:\s*(-?[0-9.]+)\s*LUFS", s)
            if m:
                out["integrated_lufs"] = float(m.group(1))
        if s.startswith("Peak:") and "dBFS" in s:
            m = _re.search(r"Peak:\s*(-?[0-9.]+)\s*dBFS", s)
            if m:
                out["true_peak_dbtp"] = float(m.group(1))
    return out


def build_loudness_correction_filter(
    delta_db: float,
    tp_max: float,
) -> str:
    """导出后闭环修正滤镜：按实测偏差做增益并用真峰值限幅兜底。"""
    limiter = round(10 ** ((float(tp_max) - 3.0) / 20.0), 3)
    return f"volume={float(delta_db):.2f}dB,alimiter=limit={limiter}:level=false"


def build_loudnorm_audio_spec(
    measured: Optional[Dict[str, Any]],
    target_lufs: float,
    tp_max: float,
) -> Dict[str, Any]:
    """构建两遍 loudnorm 滤镜参数（Issue #34 Item 3：高瞬态峰值 dynamic 欠补修复）。

    当素材进入 dynamic 模式（linear=false）且实测真峰值 input_tp > -1.0 dBTP 时，
    FFmpeg loudnorm 易因瞬态尖峰保守压缩导致实测响度偏低 0.5~1.5 LU（如 -12.3 LUFS 被 QC 拦截）。
    此时前置轻量 alimiter（-2.0 dBFS 削尖峰）并对 dynamic 目标 I 做 +0.5 LU 保守补偿，
    配合末端安全 alimiter 确保稳定落入目标容差内且不破峰值上限。
    """
    limiter_limit = round(10 ** ((tp_max - 3.0) / 20.0), 3)
    pre_filter = ""
    effective_target = float(target_lufs)
    linear_safe = False
    gain_needed = 0.0
    tp_after_gain = 0.0
    measured_valid = False

    if measured:
        try:
            in_i = float(measured["input_i"])
            in_tp = float(measured["input_tp"])
            if not (math.isfinite(in_i) and math.isfinite(in_tp)):
                raise ValueError("非有限测量值")
            gain_needed = target_lufs - in_i
            tp_after_gain = in_tp + gain_needed
            linear_safe = tp_after_gain <= tp_max
            measured_valid = True
            if not linear_safe and in_tp > -1.0:
                pre_filter = "alimiter=limit=0.794:level=false,"
                effective_target = min(-9.5, round(target_lufs + 0.5, 2))
        except (KeyError, ValueError, TypeError):
            measured_valid = False

    loudnorm_params = f"I={effective_target}:TP={tp_max}:LRA=11"
    if measured_valid:
        if pre_filter:
            # 前置削峰会改变输入瞬态峰值，dynamic 模式下不锁死原未削峰 measured_TP 以免欠补
            loudnorm_params += ":linear=false"
        else:
            loudnorm_params += (
                f":measured_I={measured['input_i']}"
                f":measured_TP={measured['input_tp']}"
                f":measured_LRA={measured['input_lra']}"
                f":measured_thresh={measured['input_thresh']}"
                f":offset={measured['target_offset']}"
            )
            loudnorm_params += ":linear=true" if linear_safe else ":linear=false"

    return {
        "pre_filter": pre_filter,
        "loudnorm_params": loudnorm_params,
        "limiter_limit": limiter_limit,
        "linear_safe": linear_safe,
        "measured_valid": measured_valid,
        "effective_target_lufs": effective_target,
        "gain_needed": gain_needed,
        "tp_after_gain": tp_after_gain,
    }


def resolve_dedup_profile(constraints: Dict[str, Any]) -> Dict[str, Any]:
    """解析 dedup_profile 配置（V4.2 低损视听轻去重滤镜链）。

    缺省即启用（默认开启），只需 `enabled: false` 即可一键关闭做对比测试。
    关闭时 `strip_metadata` 一并关闭——一键关闭必须彻底关闭，不再擦容器指纹。
    """
    c = constraints.get("dedup_profile", {}) or {}
    rng = c.get("micro_zoom_range") or [1.03, 1.05]
    try:
        z_min = float(rng[0])
        z_max = float(rng[1])
    except (TypeError, ValueError, IndexError):
        z_min, z_max = 1.03, 1.05
    if z_min > z_max:
        z_min, z_max = z_max, z_min
    # 倍率 < 1.0 会让 scale→crop 因输入不足而失败，安全钳位到 >= 1.0
    z_min = max(DEDUP_MIN_ZOOM, z_min)
    z_max = max(z_min, z_max)
    enabled = bool(c.get("enabled", True))
    return {
        "enabled": enabled,
        "strip_metadata": bool(c.get("strip_metadata", True)) and enabled,
        "micro_zoom_min": z_min,
        "micro_zoom_max": z_max,
        "eq_perturb": bool(c.get("eq_perturb", True)),
        "eq_brightness": float(c.get("eq_brightness", 0.01) or 0.01),
        "eq_contrast": float(c.get("eq_contrast", 1.02) or 1.02),
        "eq_saturation": float(c.get("eq_saturation", 1.03) or 1.03),
    }


def pick_micro_zoom(profile: Dict[str, Any], seed: str = "") -> float:
    """按稳定种子在 [min, max] 区间内取确定性微缩放倍率（同输入 → 同倍率）。"""
    import hashlib
    z_min = max(DEDUP_MIN_ZOOM, float(profile.get("micro_zoom_min", 1.03) or 1.03))
    z_max = max(z_min, float(profile.get("micro_zoom_max", 1.05) or 1.05))
    if z_max <= z_min:
        return round(z_min, 4)
    digest = hashlib.sha256(str(seed or "").encode("utf-8")).hexdigest()
    frac = int(digest[:8], 16) / 0xFFFFFFFF
    return round(z_min + (z_max - z_min) * frac, 4)


def build_dedup_filter(profile: Dict[str, Any], seed: str = "") -> str:
    """构建轻去重视频滤镜链（微缩放居中裁切回精确画幅 + 极轻 eq 微扰）。

    输出恒定回到 OUT_W×OUT_H，因此画幅安全区与 QC 几何断言不受影响。
    `setsar=1` 保证缩放后像素宽高比归一，避免非方形像素导致后续 overlay 偏移。
    """
    zoom = max(DEDUP_MIN_ZOOM, pick_micro_zoom(profile, seed))
    chain = [
        f"scale=trunc(iw*{zoom}/2)*2:trunc(ih*{zoom}/2)*2",
        "setsar=1",
        f"crop={OUT_W}:{OUT_H}",
    ]
    if profile.get("eq_perturb", True):
        chain.append(
            f"eq=brightness={profile.get('eq_brightness', 0.01)}"
            f":contrast={profile.get('eq_contrast', 1.02)}"
            f":saturation={profile.get('eq_saturation', 1.03)}"
        )
    return ",".join(chain)


class VideoAssembler:
    def __init__(self, work_dir: str, constraints: Dict[str, Any] = None, cancel_token: Any = None):
        self.work_dir = os.path.abspath(work_dir)
        self.clips_dir = os.path.join(self.work_dir, "clips")
        self.constraints = constraints or {}
        self.cancel_token = cancel_token
        self.occlusion_log: Dict[str, Any] = {}
        self.mirror_abandoned: set = set()
        os.makedirs(self.clips_dir, exist_ok=True)
        # 违规词三通道处理参数（apply_violation_handling 产出；缺失则直通）
        self.violation_handling = self._load_violation_handling()
        self.violation_report: Dict[str, Any] = {"applied": {}}
        # 放大镜素材缓存（clip_id -> (mask_png, ring_png, ring_size)）
        self._magnifier_assets: Dict[str, Any] = {}

    def _run_cmd(self, cmd: List[str], cwd: str = None, desc: str = "", return_stderr: bool = False) -> str:
        return run_cmd(cmd, cwd=cwd or self.work_dir, desc=desc, cancel_token=self.cancel_token, return_stderr=return_stderr)

    def _load_violation_handling(self) -> Dict[str, Any]:
        hp = os.path.join(self.work_dir, "violation_handling.json")
        if os.path.exists(hp):
            try:
                with open(hp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                s = data.get("summary", {})
                print(f"[VIOLATION] 已加载三通道处理参数: ASR命中 {s.get('n_asr_hits', 0)} 处 | "
                      f"消音分镜 {s.get('n_clips_with_mute', 0)} | "
                      f"打码分镜 {s.get('n_clips_with_mosaic', 0)}")
                return data
            except Exception as e:
                print(f"[WARN] violation_handling.json 加载失败（跳过违规处理）: {e}")
        return {"clips": {}, "summary": {}}

    # ------------------------------------------------ 2026-10-27 新增：违规处理辅助

    @staticmethod
    def _mute_filter(a: float, b: float, fade: float = 0.08) -> str:
        """生成单区间语音消音 volume 表达式（默认 80ms 淡入淡出防爆音）。"""
        a, b, f = float(a), float(b), float(fade)
        if b <= a:
            return "volume=1"
        if b - a < 2 * f:
            f = (b - a) / 2.0
        if f <= 0.001:
            expr = f"if(between(t,{a:.3f},{b:.3f}),0,1)"
        else:
            expr = (
                f"if(between(t,{a:.3f},{a + f:.3f}),({a + f:.3f}-t)/{f:.3f},"
                f"if(between(t,{b - f:.3f},{b:.3f}),(t-{b - f:.3f})/{f:.3f},"
                f"if(between(t,{a + f:.3f},{b - f:.3f}),0,1)))"
            )
        return f"volume=volume='{expr}':eval=frame"

    def _get_magnifier_assets(self, clip: Dict[str, Any],
                              magn_c: Dict[str, Any]) -> Optional[Tuple[str, str, int]]:
        """生成（或复用）放大镜掩码 + 金属环 PNG。"""
        cid = clip["id"]
        if cid in self._magnifier_assets:
            return self._magnifier_assets[cid]
        m = clip.get("magnifier") or {}
        if not m.get("enabled"):
            return None
        r = int(m.get("r", magn_c.get("radius", 130)) or 130)
        cx = int(m.get("cx", OUT_W - int(magn_c.get("margin_x", 60)) - r))
        cy = int(m.get("cy", int(OUT_H * float(magn_c.get("anchor_y_ratio", 0.42)))))
        cx = max(r + 8, min(OUT_W - r - 8, cx))
        cy = max(r + 100, min(OUT_H - r - 260, cy))   # 避让顶部标识条与底部字幕区
        mask_png = os.path.join(self.work_dir, f"{cid}_magnifier_mask.png")
        ring_png = os.path.join(self.work_dir, f"{cid}_magnifier_ring.png")
        try:
            generate_magnifier_mask(mask_png, OUT_W, OUT_H, cx, cy, r)
            ring_png, ring_size = generate_magnifier_ring(
                ring_png, r,
                ring_width=int(magn_c.get("ring_width", 8) or 8),
                ring_color=str(magn_c.get("ring_color", "#E8A91E")))
        except Exception as e:
            print(f"[WARN] 放大镜素材生成失败 {cid}（跳过放大镜）: {e}")
            return None
        assets = (mask_png, ring_png, ring_size)
        self._magnifier_assets[cid] = assets
        return assets

    # ------------------------------------------------ 2026-10-24 新增：特效辅助

    def _make_split_labels(self, clip: Dict[str, Any],
                           split_c: Dict[str, Any]) -> str:
        """生成分屏左右两侧的独立胶囊标签 PNG（SKILL 2.3）。"""
        left = clip.get("split_label_left") or ""
        right = clip.get("split_label_right") or ""
        if not (left or right):
            return ""
        out = os.path.join(self.work_dir, f"{clip['id']}_split_labels.png")
        try:
            generate_split_labels(out, left, right, split_c,
                                  half_w=OUT_W // 2, height=OUT_H)
            return out
        except Exception as e:
            print(f"[WARN] 分屏标签生成失败（不阻断）: {e}")
            return ""

    def _apply_mirror_occlusion(self, clip: Dict[str, Any], clip_path: str) -> None:
        """镜像分镜：遮挡反向的背景文字（SKILL 2.1）。

        流程：抽一帧 → OCR 检测文字框 → 生成深色遮挡贴纸 → overlay 回该分镜。
        检测不到足够文字时不遮挡（保持画面干净），但会在日志里提示——
        决策层据此可在下一轮放弃该分镜的镜像。

        min_occlusion_ratio（2026-10-25 接线，此前是死键）：
          口径 = 镜像分镜**上半屏**可遮挡文字面积 / 上半屏画面面积。
          占比 **≥ 阈值** 判定为"背景文字密集"——镜像后大量店招/LOGO 反向，
          违规观感强，此时**放弃该分镜的镜像**（把画面翻转回原方向，不做遮挡贴纸）；
          占比 < 阈值说明背景文字零散，镜像后反向文字面积小，保留镜像并用贴纸精确遮挡。
        """
        mirror_c = self.constraints.get("mirror_effect", {}) or {}
        if not mirror_c.get("enabled", True):
            return
        try:
            import cv2
            from src.tools.detect_ocr import detect_text_boxes
        except Exception as e:
            print(f"[WARN] 镜像遮挡：OCR 模块不可用（跳过遮挡）: {e}")
            self.occlusion_log[clip["id"]] = {
                "applied": False, "error": "OCR 模块不可用"}
            return

        # 多帧采样（最多 3 帧，均匀分布）：单帧可能错过片中后段才出现的店招
        try:
            cap = cv2.VideoCapture(clip_path)
            n_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
            sample_idx = ([0, n_frames // 2, n_frames - 1] if n_frames > 10 else [0])
            frames = []
            for idx in sample_idx:
                cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, idx))
                ok, fr = cap.read()
                if ok and fr is not None:
                    frames.append(fr)
            cap.release()
        except Exception as e:
            print(f"[WARN] 镜像遮挡：读帧失败（跳过）: {e}")
            self.occlusion_log[clip["id"]] = {
                "applied": False, "error": f"读帧失败: {str(e)[:80]}"}
            return

        if not frames:
            self.occlusion_log[clip["id"]] = {
                "applied": False, "error": "未能读取任何帧"}
            return

        ocr_c = self.constraints.get("ocr", {}) or {}
        boxes_raw = []
        try:
            for fr in frames:
                boxes_raw.extend(detect_text_boxes(
                    fr, engine=ocr_c.get("engine", "rapidocr"),
                    min_conf=float(ocr_c.get("min_confidence", 0.5))) or [])
        except Exception as e:
            print(f"[WARN] 镜像遮挡：文字检测失败（跳过）: {e}")
            self.occlusion_log[clip["id"]] = {
                "applied": False, "error": f"文字检测失败: {str(e)[:80]}"}
            return

        if not boxes_raw:
            print(f"[ASSEMBLER] 镜像分镜 {clip['id']}：未检出背景文字，无需遮挡贴纸")
            self.occlusion_log[clip["id"]] = {
                "applied": True, "regions": 0, "reason": "未检出背景文字（镜像无违和点）"}
            return

        # detect_text_boxes 返回 {"box": [[x,y]x4], "text", "score"}
        # 先算出外接矩形，再筛上半屏 + 面积门槛
        rects = []
        for b in boxes_raw:
            poly = b.get("box") or []
            if len(poly) < 2:
                continue
            xs = [float(p[0]) for p in poly]
            ys = [float(p[1]) for p in poly]
            rects.append({
                "x0": min(xs), "y0": min(ys),
                "x1": max(xs), "y1": max(ys),
                "text": b.get("text", ""),
            })
        if not rects:
            print(f"[ASSEMBLER] 镜像分镜 {clip['id']}：未检出背景文字，无需遮挡贴纸")
            self.occlusion_log[clip["id"]] = {
                "applied": True, "regions": 0, "reason": "未检出背景文字（镜像无违和点）"}
            return

        min_area = float(ocr_c.get("min_box_area_px", 400))
        # 只遮挡画面上半部分（背景店招/LOGO 区域），人物身上的印花不遮挡
        eligible = [r for r in rects
                    if (r["x1"] - r["x0"]) * (r["y1"] - r["y0"]) >= min_area]
        upper = [r for r in eligible if r["y0"] < OUT_H * 0.42]
        if not upper:
            print(f"[ASSEMBLER] 镜像分镜 {clip['id']}：上半屏无背景文字，无需遮挡")
            self.occlusion_log[clip["id"]] = {
                "applied": True, "regions": 0, "reason": "上半屏无背景文字（镜像无违和点）"}
            return

        # —— min_occlusion_ratio 门禁（2026-10-25 接线，此前是死键）——
        # 口径：**可遮挡文字面积 / 全部有效文字面积**（遮挡覆盖率）。
        # 覆盖率过低说明镜面后的大部分反向文字位于可遮挡范围之外（如下半身服饰印花、
        # 字幕带），贴纸遮不全 → 保留镜像必然露出反向文字，此时**放弃该分镜的镜像**
        # （把画面翻转回原方向），而不是贴一个遮不全的补丁。
        min_ratio = float(mirror_c.get("min_occlusion_ratio", 0.25) or 0.25)
        total_area = sum((r["x1"] - r["x0"]) * (r["y1"] - r["y0"]) for r in eligible)
        upper_area = sum((r["x1"] - r["x0"]) * (r["y1"] - r["y0"]) for r in upper)
        coverage = (upper_area / total_area) if total_area > 0 else 1.0
        if coverage < min_ratio:
            reason = (f"遮挡覆盖率 {coverage:.2f} < 阈值 {min_ratio:.2f}"
                      f"（反向文字遮不全，放弃镜像）")
            print(f"[ASSEMBLER] 镜像分镜 {clip['id']}：{reason}")
            self._undo_mirror(clip, clip_path)
            self.occlusion_log[clip["id"]] = {
                "applied": False, "regions": 0,
                "occlusion_coverage": round(coverage, 4),
                "min_occlusion_ratio": min_ratio,
                "reason": reason}
            self.mirror_abandoned.add(clip["id"])
            return

        # 归一化为 (x0,y0,x1,y1) 并适度外扩，覆盖文字描边
        boxes = []
        for r in upper:
            pad = 10
            boxes.append((max(0, r["x0"] - pad), max(0, r["y0"] - pad),
                          min(OUT_W, r["x1"] + pad), min(OUT_H, r["y1"] + pad)))

        patch = os.path.join(self.work_dir, f"{clip['id']}_occlusion.png")
        try:
            generate_occlusion_patch(patch, OUT_W, OUT_H, boxes, mirror_c)
        except Exception as e:
            print(f"[WARN] 镜像遮挡：贴纸生成失败（跳过）: {e}")
            return

        tmp_out = clip_path + ".occ.mp4"
        try:
            self._run_cmd([
                "ffmpeg", "-y",
                "-i", clip_path,
                "-i", patch,
                "-filter_complex", "[0:v][1:v]overlay=0:0:alpha=premultiplied[v]",
                "-map", "[v]", "-map", "0:a",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "copy",
                tmp_out,
            ], desc=f"镜像文字遮挡 {clip['id']}（{len(boxes)} 处）")
            os.replace(tmp_out, clip_path)
            print(f"[ASSEMBLER] 镜像分镜 {clip['id']}：已遮挡 {len(boxes)} 处背景文字")
            self.occlusion_log[clip["id"]] = {
                "applied": True, "regions": len(boxes),
                "boxes": [list(b) for b in boxes],
            }
        except Exception as e:
            print(f"[WARN] 镜像遮挡：叠加失败（保留原片）: {e}")
            if os.path.exists(tmp_out):
                try:
                    os.remove(tmp_out)
                except OSError:
                    pass
            self.occlusion_log[clip["id"]] = {"applied": False, "error": str(e)[:120]}

    def _undo_mirror(self, clip: Dict[str, Any], clip_path: str) -> None:
        """把已渲染的镜像分镜翻转回原方向（放弃镜像）。

        原理：滤镜链 hflip → crop(居中) → zoompan(x 居中) 在水平方向对称，
        而 hflip 是对合变换（做两次等于没做），因此对成片再补一次 hflip
        即可得到与"从未镜像"完全一致的画面，无需回源重切。
        """
        tmp_out = clip_path + ".unflip.mp4"
        try:
            self._run_cmd([
                "ffmpeg", "-y",
                "-i", clip_path,
                "-vf", "hflip",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "copy",
                tmp_out,
            ], desc=f"放弃镜像 {clip['id']}（翻转回原方向）")
            os.replace(tmp_out, clip_path)
            print(f"[ASSEMBLER] 镜像分镜 {clip['id']}：已放弃镜像，翻转回原方向")
        except Exception as e:
            print(f"[WARN] 放弃镜像失败（保留镜像画面）: {e}")
            if os.path.exists(tmp_out):
                try:
                    os.remove(tmp_out)
                except OSError:
                    pass

    def _measure_loudness(self, concat_txt: str, boom_wav: str,
                          total_dur: float) -> dict:
        """两遍 loudnorm 的第一遍：测量混合音频的 EBU R128 参数。

        返回 loudnorm print_format=json 的测量字典；失败返回 {}（调用方降级单遍）。
        响度目标与真峰值一律取自 constraints.audio（V4.2 起不再硬编码 -14）。
        """
        import json as _json
        import re as _re
        audio_c = self.constraints.get("audio", {}) or {}
        target_i = float(audio_c.get("loudness_lufs", -10.5) or -10.5)
        tp_max = float(audio_c.get("true_peak_max_dbtp", -0.5) or -0.5)
        fc_m = (
            "[0:a][1:a]amix=inputs=2:duration=first:weights='1.0 1.0'[amix];"
            f"[amix]loudnorm=I={target_i}:TP={tp_max}:LRA=11:print_format=json[aout]"
        )
        try:
            cmd = [
                "ffmpeg", "-hide_banner", "-nostats",
                "-f", "concat", "-safe", "0", "-i", concat_txt,
                "-i", boom_wav,
                "-filter_complex", fc_m,
                "-map", "[aout]", "-f", "null", "-"
            ]
            res_stderr = self._run_cmd(cmd, desc="两遍响度分析", return_stderr=True)
            m = _re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", res_stderr, _re.DOTALL)
            if not m:
                print("[LOUDNORM] 测量输出解析失败，降级单遍动态模式")
                return {}
            measured = _json.loads(m.group(0))
            print(f"[LOUDNORM] 两遍归一化测量: I={measured.get('input_i')} LUFS, "
                  f"TP={measured.get('input_tp')} dBTP, LRA={measured.get('input_lra')}")
            return measured
        except Exception as e:
            print(f"[LOUDNORM] 测量异常（{e}），降级单遍动态模式")
            return {}

    def _extract_clip(self, c: Dict[str, Any], src: str,
                      out_clip: str, playback_speed: float = 1.0, *, sync_short: bool = False) -> None:
        """抽取单个分镜：主滤镜链 + 放大镜 + 违规消音 + 违规打码 + 可选倍速。

        简单路径（无放大镜/打码）：-vf 主链 + -af 消音/倍速链（原速时与旧行为完全一致）。
        复合路径：-filter_complex（掩码 alphamerge + 像素化 overlay）。
        """
        dur = float(c.get("dur", 0))
        speed = float(playback_speed or c.get("playback_speed") or 1.0)
        out_dur = round(dur / speed, 3) if speed > 0 else dur
        magn_c = self.constraints.get("magnifier_effect", {}) or {}
        handling = ((self.violation_handling.get("clips", {}) or {})
                    .get(c["id"], {}) or {})
        mute_ranges = handling.get("audio_mute", []) or []
        mosaic_regions = handling.get("video_mosaic", []) or []

        magnifier_on = bool(magn_c.get("enabled", True)) and bool(
            (c.get("magnifier") or {}).get("enabled"))
        assets = self._get_magnifier_assets(c, magn_c) if magnifier_on else None
        if magnifier_on and assets is None:
            magnifier_on = False

        # —— 音频链：消音表达式（相对原速分镜本地时间）→ 可选 atempo 变速 ——
        vw_h = (self.constraints.get("violation_words", {}) or {}).get(
            "handling", {}) or {}
        mute_fade = float(vw_h.get("mute_fade_ms", 80) or 80) / 1000.0
        af_chain = ["asetpts=PTS-STARTPTS"]
        for (a, b) in mute_ranges:
            af_chain.append(self._mute_filter(a, b, fade=mute_fade))
        if abs(speed - 1.0) > 1e-4:
            af_chain.append(f"atempo={speed:.4f}")
            af_chain.append("asetpts=PTS-STARTPTS")

        # —— 简单路径 -—
        if not magnifier_on and not mosaic_regions:
            vf = build_clip_filter(
                c, self.constraints.get("zoom_effect", {}) or {}, playback_speed=speed
            )
            if sync_short:
                frames = round(out_dur * FPS)
                vf = vf.replace(f"fps={FPS}", f"fps={FPS}:start_time=0", 1)
                vf += f",tpad=stop_mode=clone:stop_duration=0.1,trim=end_frame={frames},setpts=N/({FPS}*TB)"
                af_chain.insert(0, "aresample=48000:async=1:first_pts=0")
                af_chain.extend(["apad", f"atrim=end_sample={frames * 48000 // FPS}"])
            self._run_cmd([
                "ffmpeg", "-y",
                "-ss", f"{c['st']:.3f}",
                "-t", f"{dur:.3f}",
                "-i", src,
                *([] if sync_short else ["-avoid_negative_ts", "make_zero"]),
                "-vf", vf,
                "-af", ",".join(af_chain),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                out_clip
            ], desc=f"切片抽取 {c['id']} ({dur}s->{out_dur}s @{speed:.2f}x, st={c['st']:.2f}s)")
            self.violation_report["applied"][c["id"]] = {
                "audio_mute_ranges": mute_ranges, "mosaic_regions": 0,
                "magnifier": False,
            }
            return

        # —— 复合路径：filter_complex -—
        main_vf = build_clip_filter(
            c, self.constraints.get("zoom_effect", {}) or {}, playback_speed=speed
        )
        fc: List[str] = [f"[0:v]{main_vf}[base]"]
        cur = "base"
        idx = 0

        # 违规打码（像素化）：时间戳按倍速折算
        for reg in mosaic_regions:
            idx += 1
            x0, y0, x1, y1 = [int(v) for v in reg["box"][:4]]
            w, h = max(8, x1 - x0), max(8, y1 - y0)
            t0, t1 = float(reg["t0"]) / speed, float(reg["t1"]) / speed
            fc.append(f"[{cur}]split=2[mo{idx}a][mo{idx}b]")
            fc.append(
                f"[mo{idx}b]crop=w={w}:h={h}:x={x0}:y={y0},"
                f"scale=18:18,scale={w}:{h}:flags=neighbor[mbl{idx}]")
            fc.append(
                f"[mo{idx}a][mbl{idx}]overlay={x0}:{y0}"
                f":enable='between(t,{t0:.3f},{t1:.3f})'[mo{idx}o]")
            cur = f"mo{idx}o"

        # 放大镜圆圈（时间戳按倍速折算）
        magnifier_applied = False
        if magnifier_on and assets:
            mask_png, ring_png, ring_size = assets
            m = c["magnifier"]
            r = int(m.get("r", magn_c.get("radius", 130)) or 130)
            cx = int(m.get("cx", 0))
            cy = int(m.get("cy", 0))
            cx = max(r + 8, min(OUT_W - r - 8, cx))
            cy = max(r + 100, min(OUT_H - r - 260, cy))
            z = float(m.get("zoom", magn_c.get("zoom", 1.8)) or 1.8)
            t_in = float(m.get("t_in", 0.3)) / speed
            t_out = float(m.get("t_out", max(float(m.get("t_in", 0.3)) + 0.5, dur - 0.3))) / speed
            fade = float(magn_c.get("fade_in_sec", 0.35) or 0.35)
            ax = cx / float(OUT_W)
            ay = cy / float(OUT_H)
            in_mask, in_ring = 1, 2
            fc.append(f"[{cur}]split=2[mgA][mgB]")
            fc.append(
                f"[mgB]crop=w='iw/{z:.3f}':h='ih/{z:.3f}'"
                f":x='(iw-iw/{z:.3f})*{ax:.5f}':y='(ih-ih/{z:.3f})*{ay:.5f}',"
                f"scale={OUT_W}:{OUT_H}:flags=lanczos[mgz]")
            fc.append("[mgz]format=rgba[mgzr]")
            fc.append(
                f"[{in_mask}:v]format=rgba,"
                f"fade=t=in:st={t_in:.3f}:d={fade:.3f}:alpha=1,"
                f"fade=t=out:st={max(t_in, t_out - fade):.3f}:d={fade:.3f}:alpha=1[mgmask]")
            fc.append("[mgzr][mgmask]alphamerge[mgm]")
            fc.append(
                f"[mgA][mgm]overlay=0:0"
                f":enable='between(t,{t_in:.3f},{t_out:.3f})'[mgA2]")
            fc.append(
                f"[{in_ring}:v]format=rgba,"
                f"fade=t=in:st={t_in:.3f}:d={fade:.3f}:alpha=1,"
                f"fade=t=out:st={max(t_in, t_out - fade):.3f}:d={fade:.3f}:alpha=1[mgring]")
            ring_x = max(0, cx - ring_size // 2)
            ring_y = max(0, cy - ring_size // 2)
            fc.append(
                f"[mgA2][mgring]overlay={ring_x}:{ring_y}"
                f":enable='between(t,{t_in:.3f},{t_out:.3f})'[mgout]")
            cur = "mgout"
            magnifier_applied = True

        fc.append(f"[0:a]{','.join(af_chain)}[aout]")
        cmd = ["ffmpeg", "-y",
               "-ss", f"{c['st']:.3f}", "-t", f"{dur:.3f}",
               "-i", src,
               "-avoid_negative_ts", "make_zero"]
        if magnifier_applied:
            cmd += ["-loop", "1", "-framerate", str(FPS),
                    "-t", f"{out_dur:.3f}", "-i", mask_png,
                    "-loop", "1", "-framerate", str(FPS),
                    "-t", f"{out_dur:.3f}", "-i", ring_png]
        cmd += ["-filter_complex", ";".join(fc),
                "-map", "[mgout]" if magnifier_applied else f"[{cur}]",
                "-map", "[aout]",
                "-t", f"{out_dur:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                out_clip]
        self._run_cmd(cmd, desc=f"复合特效抽取 {c['id']} "
                          f"(放大镜={magnifier_applied}, 打码={len(mosaic_regions)})")
        self.violation_report["applied"][c["id"]] = {
            "audio_mute_ranges": mute_ranges,
            "mosaic_regions": len(mosaic_regions),
            "magnifier": magnifier_applied,
        }

    def render_clips(self, plan: Dict[str, Any],
                     transition_sec: float = 0.0) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """批量提取并切片视频镜头（物理音画强锁，杜绝历史缓存串音串画）

        多源支持（2026-10-21）：clip.source_file 存在时按该素材文件切片，
        缺省回退 plan.raw_video_path（单源行为不变）。
        字幕映射同样按源过滤，避免跨源时间轴错位。

        transition_sec（2026-10-27）：切片间转场时长。时间轴与字幕事件按
        「每个后续分镜提前 transition_sec」折算，与 xfade/acrossfade 链对齐。
        """
        default_src = os.path.abspath(plan["raw_video_path"])
        trans = max(0.0, float(transition_sec or 0.0))
        plan_speed = float(
            plan.get("playback_speed")
            or (self.constraints.get("video") or {}).get("playback_speed")
            or 1.0
        )
        if abs(plan_speed - 1.0) > 1e-4:
            print(f"[ASSEMBLER] 启用播放倍速: {plan_speed:.2f}x（视频 setpts + 音频 atempo + 字幕时间轴同步折算）")

        # 1. 彻底清空切片目录，杜绝缓存 ID 碰撞导致的内容错位
        for f in os.listdir(self.clips_dir):
            try:
                os.remove(os.path.join(self.clips_dir, f))
            except Exception:
                pass

        # 优先加载经过智能体验证校正后的字幕，杜绝错别字
        asr_cache = os.path.join(self.work_dir, "whisper_segments_verified.json")
        if not os.path.exists(asr_cache):
            asr_cache = os.path.join(self.work_dir, "whisper_segments.json")
        all_segs = []
        if os.path.exists(asr_cache):
            with open(asr_cache, "r", encoding="utf-8") as f:
                all_segs = json.load(f)

        timeline = {}
        sub_events = []
        accumulated_start = 0.0

        for ci, c in enumerate(plan["clips"]):
            # —— 多源：每个分镜按其来源文件切片 -—
            src = os.path.abspath(c.get("source_file") or default_src)
            if not os.path.exists(src):
                raise FileNotFoundError(f"分镜 {c['id']} 的源素材不存在: {src}")
            out_clip = os.path.join(self.clips_dir, f"{c['id']}.mp4")

            clip_speed = float(c.get("playback_speed") or plan_speed or 1.0)
            clip_out_dur = round(float(c["dur"]) / clip_speed, 3)

            if c.get("effect") == "split":
                # 双色对比分屏：左半屏用本 clip，右半屏用 split_pair_st 指定的片段
                pair_st = c.get("split_pair_st", c["st"])
                half_w, half_h = OUT_W // 2, OUT_H
                left_raw = os.path.join(self.clips_dir, f"{c['id']}_L.mp4")
                right_raw = os.path.join(self.clips_dir, f"{c['id']}_R.mp4")
                split_vf = (
                    f"crop={half_w}:{half_h}:(iw-{half_w})/2:0,"
                    + (f"setpts=(PTS-STARTPTS)/{clip_speed:.4f}," if abs(clip_speed - 1.0) > 1e-4 else "")
                    + f"fps={FPS},setsar=1,setpts=PTS-STARTPTS"
                )
                split_af = (
                    f"asetpts=PTS-STARTPTS,atempo={clip_speed:.4f},asetpts=PTS-STARTPTS"
                    if abs(clip_speed - 1.0) > 1e-4
                    else "asetpts=PTS-STARTPTS"
                )
                for raw_path, st in ((left_raw, c["st"]), (right_raw, pair_st)):
                    self._run_cmd([
                        "ffmpeg", "-y",
                        "-ss", f"{st:.3f}", "-t", f"{c['dur']:.3f}", "-i", src,
                        "-avoid_negative_ts", "make_zero",
                        "-vf", split_vf,
                        "-af", split_af,
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                        raw_path
                    ], desc=f"分屏半场抽取 {os.path.basename(raw_path)} (st={st:.2f}s @{clip_speed:.2f}x)")
                # hstack 合成（音频取左半场）
                split_c = self.constraints.get("split_effect", {}) or {}
                div_w = int(split_c.get("divider_width", 8) or 8)
                div_rgb = _hex_to_rgb(split_c.get("divider_color", "#E8A91E"))
                div_hex = "0x%02X%02X%02X" % div_rgb
                label_png = None
                if split_c.get("enabled", True):
                    label_png = self._make_split_labels(c, split_c)
                vc = (f"[0:v]scale={half_w}:{half_h}[v0];"
                      f"[1:v]scale={half_w}:{half_h}[v1];"
                      f"[v0][v1]hstack=inputs=2[vs];"
                      f"[vs]drawbox=x={half_w - div_w // 2}:y=0:w={div_w}:h={half_h}"
                      f":color={div_hex}:t=fill[vdiv]")
                maps = ["-map", "[vdiv]"]
                if label_png:
                    vc += (f";[vdiv][2:v]overlay=0:0:alpha=premultiplied[vout2]")
                    maps = ["-map", "[vout2]"]
                    label_in = ["-i", label_png]
                else:
                    vc += "[vdiv]"
                    label_in = []
                self._run_cmd([
                    "ffmpeg", "-y",
                    "-i", left_raw, "-i", right_raw,
                ] + label_in + [
                    "-filter_complex", vc,
                ] + maps + ["-map", "0:a",
                    "-t", f"{clip_out_dur:.3f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    out_clip
                ], desc=f"分屏合成 {c['id']}")
                for tmp in (left_raw, right_raw):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            else:
                sync_short = plan.get("editorial_template") in ("b0807_original_segmented_15_25", "decision_28_40")
                self._extract_clip(c, src, out_clip, playback_speed=clip_speed, sync_short=sync_short)

                if c.get("effect") == "hflip":
                    self._apply_mirror_occlusion(c, out_clip)

            # 回测实际物理时长（已包含倍速后的精确时长）
            actual_dur = ffprobe_get_duration(out_clip)
            # 转场折算：第 i 个分镜（i>=1）在成片中提前 i*trans 秒
            eff_start = max(0.0, accumulated_start - ci * trans)
            timeline[c["id"]] = {
                "start": round(eff_start, 3),
                "dur": round(actual_dur, 3),
                "playback_speed": clip_speed,
                "desc": c.get("desc", "")
            }

            # 精准映射当前镜头内的每一句原声语音字幕（按倍速同步折算，保证口型与字幕毫秒级咬合）
            b_end = c.get("end", c["st"] + c["dur"])
            for s in all_segs:
                s_src = os.path.abspath(s["source_file"]) if s.get("source_file") else default_src
                if s_src != src:
                    continue
                if s["start"] >= c["st"] - 0.2 and s["end"] <= b_end + 0.2:
                    rel_st = max(0.0, s["start"] - c["st"]) / clip_speed
                    rel_end = min(actual_dur, min(c["dur"], s["end"] - c["st"]) / clip_speed)
                    if rel_end > rel_st:
                        sub_events.append({
                            "t_start": round(eff_start + rel_st, 3),
                            "t_end": round(eff_start + rel_end, 3),
                            "text": s["text"]
                        })

            accumulated_start += actual_dur

        # 保存精确时间轴
        tl_path = os.path.join(self.work_dir, "timeline.json")
        with open(tl_path, "w", encoding="utf-8") as f:
            json.dump(timeline, f, ensure_ascii=False, indent=2)

        print(f"[ASSEMBLER] 切片抽取完毕，硬拼接总长 {accumulated_start:.2f}s"
              + (f"（转场折算后约 {accumulated_start - (len(plan['clips']) - 1) * trans:.2f}s）"
                 if trans and len(plan["clips"]) > 1 else "")
              + f", 映射字幕事件: {len(sub_events)}条")
        return timeline, sub_events

    def assemble_final_video(
        self,
        plan: Dict[str, Any],
        output_mp4_path: str
    ) -> Tuple[str, float]:
        """总装：切片转场拼接 + 毫秒级发光字幕 + 黄金Hook卡片 + 片尾CTA贴片 + Boom 重音混流

        2026-10-27 重构（反馈驱动）：
          - 转场：切片间 xfade 视频叠化 + acrossfade 音频交叉淡化（transition_effect）；
          - 违规字幕屏蔽：ASS 生成前对命中词替换为 ***（violation_words 通道 1）；
          - 头尾淡入淡出（fade_effect）；
          - 放大镜/消音/打码在 render_clips 阶段按分镜执行（通道 2/3）。
        """
        # —— 转场配置 -—
        trans_c = self.constraints.get("transition_effect", {}) or {}
        trans_on = (bool(trans_c.get("enabled", True))
                    and str(trans_c.get("type", "fade")) != "none")
        trans_d = float(trans_c.get("duration_sec", 0.25) or 0.25) if trans_on else 0.0
        audio_xfade = bool(trans_c.get("audio_crossfade", True)) if trans_on else False
        # R7（2026-11-02）：转场风格由 slicing_rules.transition_style 决定，
        # 优先级高于旧的 transition_effect 段（后者仅作兼容回退）。
        # 参考成片实测 9/9 全硬切（单帧 Δα 0.41~0.90，零叠化），
        # 音频侧亦不同步 acrossfade（硬切处为数字静音）。
        try:
            from src.tools.cut_style_rules import (resolve_transition_style,
                                                   resolve_audio_style)
            _tstyle = resolve_transition_style(self.constraints)
            _astyle = resolve_audio_style(self.constraints)
        except Exception:
            _tstyle = {}
            _astyle = {}
        if _tstyle.get("enabled"):
            trans_d = float(_tstyle.get("video_transition_sec", 0.0) or 0.0)
            audio_xfade = bool(_tstyle.get("audio_crossfade", False))
            trans_on = trans_d > 0.0
            print(f"[ASSEMBLER] 转场风格(R7): mode={_tstyle.get('mode')} "
                  f"时长={trans_d:.2f}s 音频交叉淡化={audio_xfade}")
        micro_afade_sec = float(_tstyle.get("micro_afade_sec", 0.0) or 0.0)
        if not micro_afade_sec:
            _sr_t = (self.constraints.get("slicing_rules", {}) or {}).get("transition_style", {}) or {}
            micro_afade_sec = float(_sr_t.get("micro_afade_sec", 0.0) or 0.0)
        if any(c.get("_audio_gain_match") for c in plan.get("clips", [])):
            micro_afade_sec = max(micro_afade_sec, 0.015)
            print("[ASSEMBLER] 检测到跨源接缝 _audio_gain_match，已激活音频微淡变电平匹配")
        # R8：Boom 音效开关（参考成片实测无音效）
        boom_enabled = bool(_astyle.get("boom_sfx_enabled", True)) if _astyle else True
        if _astyle:
            print(f"[ASSEMBLER] 音频风格(R8): boom={boom_enabled} "
                  f"bgm={bool(_astyle.get('bgm_enabled', False))} "
                  f"目标响度={_astyle.get('target_lufs')} LUFS")
        fade_c = self.constraints.get("fade_effect", {}) or {}
        fade_in = float(fade_c.get("fade_in_sec", 0.3) or 0.0) if fade_c.get("enabled", True) else 0.0
        fade_out = float(fade_c.get("fade_out_sec", 0.3) or 0.0) if fade_c.get("enabled", True) else 0.0
        if plan.get("editorial_template") in ("b0807_original_segmented_15_25", "decision_28_40"):
            fade_out = 0.0

        # —— 统一开关：成片形态（2026-11-01）——
        # plain = 全片无字幕/无文字/无贴纸（Hook 卡、CTA、品牌条、挂角贴纸一并旁路）。
        # 注意：QC 侧会把 7 项字幕类断言记为 SKIP（不是 PASS），报告会披露覆盖率。
        try:
            from src.tools.feature_flags import features_of
            _feat = features_of(self.constraints)
        except Exception:
            _feat = {"render_profile": "branded", "values": {}}
        render_profile = str(_feat.get("render_profile", "branded"))
        text_on = (render_profile != "plain")
        if not text_on:
            print("[ASSEMBLER] 成片形态=plain：字幕/Hook卡/CTA/品牌条/贴纸 全部旁路")

        n_clips = len(plan["clips"])
        timeline, sub_events = self.render_clips(plan, transition_sec=trans_d)
        if plan.get("editorial_template") in ("b0807_original_segmented_15_25", "decision_28_40"):
            from src.core.editorial_templates import build_segment_prompts
            prompt_duration = float(plan.get("total_expected_duration", 0))
            prompt_events = build_segment_prompts(
                plan["editorial_template"], plan.get("opening_question"),
                plan.get("segment_observations"), prompt_duration)
            sub_events.extend({"t_start": e["start"], "t_end": e["end"], "text": e["text"], "guide": plan["editorial_template"] == "decision_28_40"}
                              for e in prompt_events)

        # —— 违规词：字幕删词（2026-10-30 用户要求）——
        # 只从字幕文本里删掉违禁词（不显示即可），声音继续、画面不打码。
        # 删哪些词由 Agent 一轮复核的决策清单决定（violation_handling.json）。
        vw_c = self.constraints.get("violation_words", {}) or {}
        handling_c = vw_c.get("handling", {}) or {}
        subtitle_action = str(handling_c.get("subtitle_action", "delete") or "delete")
        delete_words = [w for w in
                        (self.violation_handling.get("subtitle_delete_words") or [])
                        if w]
        masked_words: List[str] = []
        if handling_c.get("subtitle_mask", True) and delete_words:
            from src.tools.detect_violation import mask_text_action
            cleaned_events = []
            for ev in sub_events:
                new_text, hits = mask_text_action(
                    ev.get("text", "") or "", delete_words,
                    action=subtitle_action)
                if hits:
                    masked_words.extend(hits)
                cleaned_events.append({**ev, "text": new_text})
            sub_events = cleaned_events
            if masked_words:
                print(f"[VIOLATION] 字幕删词 {len(masked_words)} 处: "
                      f"{', '.join(sorted(set(masked_words))[:8])}"
                      f"（动作 {subtitle_action}，不消音/不打码）")

        # 1. 生成对应时间的变色字幕（优先应用经过审计的导演字幕同音错字精校）
        ass_path = os.path.join(self.work_dir, "subtitles.ass")
        sub_cfg = plan.get("subtitles", {}) or {}
        keywords = sub_cfg.get("keywords", [])
        sub_replacements = sub_cfg.get("replacements") or {}
        if isinstance(sub_replacements, dict) and sub_replacements:
            # 按原词长度降序替换，防止短词误截长词
            ordered_repls = sorted(
                [(str(k), str(v)) for k, v in sub_replacements.items() if k and v],
                key=lambda kv: len(kv[0]),
                reverse=True,
            )
            fixed_count = 0
            new_events = []
            for ev in sub_events:
                txt = str(ev.get("text", "") or "")
                orig_txt = txt
                for wk, fv in ordered_repls:
                    if wk in txt:
                        txt = txt.replace(wk, fv)
                if txt != orig_txt:
                    fixed_count += 1
                new_events.append({**ev, "text": txt})
            sub_events = new_events
            if fixed_count:
                print(f"[ASSEMBLER] 已应用导演字幕精校: 修正 {fixed_count} 条字幕事件")
        sub_margin_v = max(220, int(sub_cfg.get("margin_v") or 240))
        sub_font_size = max(34, min(64, int(sub_cfg.get("font_size") or 50)))
        sub_max_hl = max(0, int(sub_cfg.get("max_highlights_per_line") or 0))
        if text_on:
            generate_ass_subtitles(
                sub_events,
                ass_path,
                keywords=keywords,
                margin_v=sub_margin_v,
                font_size=sub_font_size,
                max_highlights_per_line=sub_max_hl,
            )
        elif os.path.exists(ass_path):
            os.remove(ass_path)   # 防止上一轮残留的 ASS 被 QC 误读

        # 2. 合成 Boom 冲击音
        # R8：参考成片实测**无任何音效**（纯现场人声裸轨）。
        # 关闭时生成等长静音轨而非删输入——保持后续滤镜链的索引与结构完全不变，
        # 避免"少一路输入"导致 amix 参数与 limiter 链错位。
        boom_wav = os.path.join(self.work_dir, "boom.wav")
        if boom_enabled:
            generate_sub_bass_boom(boom_wav, duration=1.2)
        else:
            try:
                self._run_cmd(
                    ["ffmpeg", "-y", "-f", "lavfi", "-i",
                     "anullsrc=r=48000:cl=stereo", "-t", "1.2",
                     "-c:a", "pcm_s16le", boom_wav],
                    cwd=self.work_dir, desc="Boom 静音占位轨")
                print("[ASSEMBLER] Boom 音效已按 R8 关闭（生成静音占位轨）")
            except Exception as e:
                print(f"[ASSEMBLER] 生成静音占位轨失败（{e}），回退到生成音效")
                generate_sub_bass_boom(boom_wav, duration=1.2)

        # 3. 生成 Hook 卡片与 CTA 贴片（支持 V3.8 packaging 减法开关）
        pkg_cfg = plan.get("packaging") if isinstance(plan.get("packaging"), dict) else {}
        hook_cfg_plan = plan.get("hook_card") if isinstance(plan.get("hook_card"), dict) else {}
        cta_cfg_plan = plan.get("cta") if isinstance(plan.get("cta"), dict) else {}
        hook_enabled = bool(hook_cfg_plan.get("enabled", pkg_cfg.get("hook_card_enabled", True)))
        if plan.get("editorial_template") in ("b0807_original_segmented_15_25", "decision_28_40"):
            hook_enabled = False
        cta_enabled = bool(cta_cfg_plan.get("enabled", pkg_cfg.get("cta_enabled", True)))

        hook_text = hook_cfg_plan.get("text", "今晚必看爆款")
        hook_y = int(hook_cfg_plan.get("y", 280))  # 动态避让人脸顶（B10）
        hook_png = os.path.join(self.work_dir, "hook_card.png") if (text_on and hook_enabled) else ""
        hook_c = self.constraints.get("hook_card", {}) or {}
        if hook_png:
            generate_hook_card(hook_text, hook_png,
                               width=int(hook_c.get("width", 720) or 720),
                               height=int(hook_c.get("height", 168) or 168))

        cta_text = cta_cfg_plan.get("text", "戳左下方小黄车查看上身搭配")
        cta_png = os.path.join(self.work_dir, "cta_badge.png") if (text_on and cta_enabled) else ""
        if cta_png:
            generate_cta_badge(cta_text, cta_png)

        # 3.4 V3.8 极简左侧常驻身材尺码角标（仅在导演传入真实核实数据时启用）
        badge_cfg = pkg_cfg.get("model_size_badge") if isinstance(pkg_cfg.get("model_size_badge"), dict) else {}
        badge_png = ""
        badge_box = {"x": 36, "y": 560, "w": 0, "h": 0, "lines": []}
        if text_on and badge_cfg.get("enabled") and badge_cfg.get("lines"):
            _b_path = os.path.join(self.work_dir, "model_size_badge.png")
            try:
                badge_png, bw, bh = generate_model_size_badge(badge_cfg["lines"], _b_path, cfg=badge_cfg)
                badge_box = {
                    "x": int(badge_cfg.get("x", 36) or 36),
                    "y": int(badge_cfg.get("y", 560) or 560),
                    "w": bw,
                    "h": bh,
                    "lines": list(badge_cfg["lines"]),
                }
                print(f"[ASSEMBLER] 极简身材尺码角标: {badge_box['lines']} @ ({badge_box['x']},{badge_box['y']}) {bw}x{bh}")
            except Exception as e:
                print(f"[WARN] 身材尺码角标生成失败（跳过）: {e}")
                badge_png = ""

        # 3.5 顶部平台标识条（2026-10-24 新增；V3.8 clean_highlight / live_minimal 默认克制关闭）
        bar_c = self.constraints.get("platform_bar", {}) or {}
        bar_suppressed_by_pkg = (pkg_cfg.get("platform_bar_enabled") is False)
        bar_png = ""
        shop_name = ""
        account = ""
        if bar_c.get("enabled", True) and text_on and not bar_suppressed_by_pkg:
            brand = plan.get("brand", {}) or {}
            shop_name = bar_c.get("shop_name") or brand.get("title_en") or ""
            account = bar_c.get("account") or (
                f"@{brand.get('subtitle_cn')}" if brand.get("subtitle_cn") else "")
            if shop_name or account:
                bar_png = os.path.join(self.work_dir, "platform_bar.png")
                try:
                    generate_platform_bar(bar_png, bar_c, shop_name=shop_name,
                                          account=account)
                    print(f"[ASSEMBLER] 顶部平台标识条: 店铺《{shop_name}》 账号《{account}》")
                except Exception as e:
                    print(f"[WARN] 平台标识条生成失败（不阻断）: {e}")
                    bar_png = ""
        elif bar_suppressed_by_pkg and text_on:
            print(f"[ASSEMBLER] 顶部平台标识条已按包装模式 ({pkg_cfg.get('mode')}) 克制关闭")

        # 3.6 挂角利益点贴纸（按分镟时序出现/消失）
        sticker_c = self.constraints.get("video_sticker", {}) or {}
        # (png, t_in, t_out, side, y)——side/y 由 agent_director 依人脸位置
        # 逐镜计算（原先固定右侧，导致某些镜次挂角贴纸压脸）。
        sticker_pngs: List[Tuple[str, float, float, str, int]] = []
        # 贴纸几何默认值（§5.3 也要用，这里先定义好，避免前向引用）
        sticker_size = int(sticker_c.get("size", 220) or 220)
        sticker_mx = int(sticker_c.get("margin_x", 40) or 40)
        sticker_my = int(sticker_c.get("margin_y", 300) or 300)
        sticker_side = sticker_c.get("side", "right")
        if sticker_c.get("enabled", True) and text_on:
            fade_in_s = float(sticker_c.get("fade_in_sec", 0.35) or 0.35)
            fade_out_s = float(sticker_c.get("fade_out_sec", 0.35) or 0.35)
            hold_ratio = float(sticker_c.get("hold_ratio", 0.72) or 0.72)
            delay_ratio = float(sticker_c.get("delay_ratio", 0.10) or 0.10)
            for c in plan["clips"]:
                text = (c.get("sticker_text") or "").strip()
                if not text:
                    continue
                tl = timeline.get(c["id"]) or {}
                t0 = float(tl.get("start", 0.0))
                dur = float(tl.get("dur", 0.0))
                if dur <= 0.2:
                    continue
                t_in = t0 + dur * delay_ratio
                t_out = t0 + dur * (delay_ratio + hold_ratio)
                t_out = min(t_out, t0 + dur - 0.05)
                if t_out - t_in < fade_in_s + fade_out_s + 0.1:
                    continue
                png = os.path.join(self.work_dir, f"{c['id']}_sticker.png")
                try:
                    generate_stage_sticker(text, png, sticker_c)
                except Exception as e:
                    print(f"[WARN] 挂角贴纸生成失败 {c['id']}（跳过）: {e}")
                    continue
                _side = str(c.get("sticker_side") or sticker_side)
                _sy = int(c.get("sticker_y", sticker_my) or sticker_my)
                sticker_pngs.append((png, t_in, t_out, _side, _sy))
            if sticker_pngs:
                print(f"[ASSEMBLER] 挂角利益点贴纸: {len(sticker_pngs)} 个（带淡入淡出时序）")

        # 计算总时长（转场折减）
        last_clip = plan["clips"][-1]
        total_dur = timeline[last_clip["id"]]["start"] + timeline[last_clip["id"]]["dur"]

        # 4. 韵序预测（保留 concat demuxer 测量，转场对响度影响可忽）
        concat_txt = os.path.join(self.work_dir, "concat_list.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for c in plan["clips"]:
                clip_path = os.path.join(self.clips_dir, f"{c['id']}.mp4").replace(os.sep, "/")
                f.write(f"file '{clip_path}'\n")
        measured = self._measure_loudness(concat_txt, boom_wav, total_dur)

        # 5. FFmpeg 输入与滤镜网络编排
        # V4.2/V4.5：响度目标与真峰值一律读 constraints.audio，高瞬态峰值 dynamic 自动前置削峰+欠补校正。
        audio_c = self.constraints.get("audio", {}) or {}
        target_lufs = float(audio_c.get("loudness_lufs", -10.5) or -10.5)
        tp_max = float(audio_c.get("true_peak_max_dbtp", -0.5) or -0.5)
        ln_spec = build_loudnorm_audio_spec(measured, target_lufs, tp_max)
        pre_loudnorm_filter = ln_spec["pre_filter"]
        loudnorm_params = ln_spec["loudnorm_params"]
        limiter_limit = ln_spec["limiter_limit"]
        if ln_spec["measured_valid"]:
            mode_desc = (
                "linear（纯增益）"
                if ln_spec["linear_safe"]
                else ("dynamic+前置削峰补偿（高瞬态峰值）" if pre_loudnorm_filter else "dynamic（动态压缩，安静素材）")
            )
            print(f"[LOUDNORM] 模式选择: {mode_desc}"
                  f"（需增益 {ln_spec['gain_needed']:.1f}dB, 增益后 TP 预估 {ln_spec['tp_after_gain']:.1f}dBTP, "
                  f"目标 I={ln_spec['effective_target_lufs']:.1f} LUFS）")

        # 输入：0..n-1 切片，n=Boom，之后 PNG 叠加层
        inputs: List[str] = []
        for c in plan["clips"]:
            clip_path = os.path.join(self.clips_dir, f"{c['id']}.mp4").replace(os.sep, "/")
            inputs += ["-i", clip_path]
        boom_idx = n_clips
        inputs += ["-i", boom_wav]

        fc: List[str] = []
        # —— 5.1 转场链（xfade / acrossfade | 硬切 concat）——
        # 链构建抽成模块级函数 build_transition_chain，以便被单元测试直接覆盖
        # （滤镜链错误必须在秒级暴露，而不是等端到端流水线）。
        _ids = [c["id"] for c in plan["clips"]]
        _chain, cur_v, cur_a = build_transition_chain(
            n_clips, trans_on and n_clips >= 2, trans_d, audio_xfade,
            timeline=timeline, clip_ids=_ids,
            micro_afade_sec=micro_afade_sec,
            sync_short=plan.get("editorial_template") in ("b0807_original_segmented_15_25", "decision_28_40"))
        fc += _chain
        if trans_on and n_clips >= 2:
            print(f"[ASSEMBLER] 转场链: {n_clips} 切片 xfade/acrossfade "
                  f"{trans_d:.2f}s（音频交叉淡化={'on' if audio_xfade else 'off'}）")
        else:
            print(f"[ASSEMBLER] 转场链: {n_clips} 切片硬切拼接（concat"
                  f"{f', micro_afade={micro_afade_sec:.3f}s' if micro_afade_sec > 0 else ''}）")

        # —— 5.1b 低损视听轻去重滤镜链（V4.2，默认开启、可一键关闭）——
        # ⚠️ 必须落在**底图阶段**：微缩放+裁切若放到字幕/贴纸/标识条/Hook/CTA 之后，
        # 会连叠加层一起缩放裁切，导致文字与角标相对画幅偏移，与 qc_auditor 的
        # meta 坐标断言不一致。此处先行处理底图，后续叠加层坐标即与 QC 严格一致。
        dedup = resolve_dedup_profile(self.constraints)
        dedup_meta: Dict[str, Any] = {"enabled": dedup["enabled"], "applied": False}
        if dedup["enabled"]:
            _seed = "|".join(
                [str(c.get("id", "")) for c in plan.get("clips", [])]
                + [f"{total_dur:.2f}"]
            )
            dedup_filter = build_dedup_filter(dedup, seed=_seed)
            fc.append(f"[{cur_v}]{dedup_filter}[vdedup]")
            cur_v = "vdedup"
            dedup_meta.update({
                "applied": True,
                "stage": "base_frame",
                "micro_zoom": pick_micro_zoom(dedup, seed=_seed),
                "eq_perturb": bool(dedup["eq_perturb"]),
                "strip_metadata": bool(dedup["strip_metadata"]),
                "filter": dedup_filter,
            })
            print(f"[ASSEMBLER] 轻去重滤镜链（底图阶段）: {dedup_filter}")
        else:
            print("[ASSEMBLER] 轻去重滤镜链: 已关闭（dedup_profile.enabled=false）")

        # —— 5.2 字幕（plain 模式旁路）——
        if text_on:
            ass_rel = os.path.basename(ass_path)
            fc.append(f"[{cur_v}]subtitles={ass_rel}[vsub]")
            cur_v = "vsub"

        # —— 5.3 叠加层（贴纸 → 标识条 → Hook卡 → CTA）——
        in_idx = boom_idx
        # sticker_size / sticker_mx / sticker_my / sticker_side 已在 §3.6 定义
        fade_in_s = float(sticker_c.get("fade_in_sec", 0.35) or 0.35)
        fade_out_s = float(sticker_c.get("fade_out_sec", 0.35) or 0.35)
        for (png, t_in, t_out, st_side, st_y) in sticker_pngs:
            in_idx += 1
            rel = os.path.basename(png)
            inputs += ["-loop", "1", "-framerate", str(FPS),
                       "-t", f"{total_dur:.2f}", "-i", rel]
            fc.append(
                f"[{in_idx}:v]format=rgba,"
                f"fade=t=in:st={t_in:.3f}:d={fade_in_s:.3f}:alpha=1,"
                f"fade=t=out:st={max(t_in, t_out - fade_out_s):.3f}:d={fade_out_s:.3f}:alpha=1"
                f"[stk{in_idx}]"
            )
            sx = (OUT_W - sticker_size - sticker_mx) if st_side == "right" else sticker_mx
            nxt = f"vstk{in_idx}"
            fc.append(
                f"[{cur_v}][stk{in_idx}]overlay={sx}:{st_y}"
                f":enable='between(t,{t_in:.3f},{t_out:.3f})':alpha=premultiplied[{nxt}]"
            )
            cur_v = nxt

        if bar_png:
            in_idx += 1
            rel = os.path.basename(bar_png)
            inputs += ["-loop", "1", "-framerate", str(FPS),
                       "-t", f"{total_dur:.2f}", "-i", rel]
            fc.append(f"[{in_idx}:v]format=rgba[bar{in_idx}]")
            nxt = f"vbar{in_idx}"
            fc.append(f"[{cur_v}][bar{in_idx}]overlay=0:0:alpha=premultiplied[{nxt}]")
            cur_v = nxt

        # V3.8 极简左侧常驻身材尺码角标
        if badge_png:
            in_idx += 1
            rel = os.path.basename(badge_png)
            inputs += ["-loop", "1", "-framerate", str(FPS),
                       "-t", f"{total_dur:.2f}", "-i", rel]
            fc.append(f"[{in_idx}:v]format=rgba[bdg{in_idx}]")
            nxt = f"vbdg{in_idx}"
            fc.append(
                f"[{cur_v}][bdg{in_idx}]overlay={badge_box['x']}:{badge_box['y']}:alpha=straight[{nxt}]"
            )
            cur_v = nxt

        # Hook 卡片（0~2.5s；plain 模式不叠）
        if hook_png:
            in_idx += 1
            hook_in = in_idx
            hook_rel = os.path.basename(hook_png)
            inputs += ["-i", hook_rel]
            fc.append(f"[{cur_v}][{hook_in}:v]overlay=(W-w)/2:{hook_y}"
                      f":enable='between(t,0,2.5)':alpha=premultiplied[vhook]")
            cur_v = "vhook"

        # CTA 贴片（末 2.5s；plain 模式不叠）
        if cta_png:
            in_idx += 1
            cta_in = in_idx
            cta_rel = os.path.basename(cta_png)
            inputs += ["-i", cta_rel]
            fc.append(f"[{cur_v}][{cta_in}:v]overlay=40:1440"
                      f":enable='gte(t,{max(0.0, total_dur - 2.5):.2f})':alpha=premultiplied[vcta]")
            cur_v = "vcta"

        # —— 5.4 全片头尾淡入淡出 -—
        if fade_in > 0 or fade_out > 0:
            fades = []
            if fade_in > 0:
                fades.append(f"fade=t=in:st=0:d={fade_in:.3f}")
            if fade_out > 0:
                fades.append(f"fade=t=out:st={max(0.0, total_dur - fade_out):.3f}:d={fade_out:.3f}")
            fc.append(f"[{cur_v}]{','.join(fades)}[vfinal]")
            cur_v = "vfinal"

        # —— 5.4b 轻去重滤镜链已在 5.1b（底图阶段）注入，此处不再重复 ——

        # —— 5.5 音频混流 + 响度归一化 -—
        if boom_enabled:
            fc += [
                f"[{boom_idx}:a]volume=0.45[boom_hit]",
                f"[{cur_a}][boom_hit]amix=inputs=2:duration=first:weights='1.0 1.0'[amix]",
            ]
        else:
            # Boom 关闭：直接旁路，保持 loudnorm/limiter 链完全一致
            fc += [f"[{cur_a}]anull[amix]"]
        fc += [
            f"[amix]{pre_loudnorm_filter}loudnorm={loudnorm_params}[aloud]",
            f"[aloud]alimiter=limit={limiter_limit}:level=false[alim]",
            f"[alim]afade=t=out:st={max(0.0, total_dur - 0.25):.2f}:d=0.25[aout]",
        ]

        os.makedirs(os.path.dirname(os.path.abspath(output_mp4_path)), exist_ok=True)
        self._run_cmd([
            "ffmpeg", "-y",
        ] + inputs + [
            "-filter_complex", ";".join(fc),
            "-map", f"[{cur_v}]", "-map", "[aout]",
        ] + (["-map_metadata", "-1"] if dedup["strip_metadata"] else []) + [
            "-t", f"{total_dur:.2f}",
            "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            output_mp4_path
        ], cwd=self.work_dir, desc=f"最终总装导出 ({total_dur:.1f}s)")

        # —— 5.5b 导出后闭环响度校验与修正（Issue #34 Item 3）——
        # 高瞬态素材 dynamic loudnorm 仍可能欠补（实测 -12.8 LUFS），
        # 按实测偏差做最多 2 轮增益+真峰值限幅修正，避免 QC 拦截且不破 TP。
        loudness_measurements: List[Dict[str, Any]] = []
        loudness_corrections = 0
        try:
            m0 = measure_ebur128_loudness(output_mp4_path)
            loudness_measurements.append({"pass": 0, **m0})
            for pass_i in range(1, 4):
                cur_i = m0.get("integrated_lufs")
                cur_tp = m0.get("true_peak_dbtp")
                if cur_i is None:
                    break
                delta = target_lufs - float(cur_i)
                tp_ok = (cur_tp is None) or (float(cur_tp) <= tp_max)
                if abs(delta) <= 0.6 and tp_ok:
                    break
                if not tp_ok and delta > 0:
                    # 真峰值已超上限时不得继续加增益，先压回峰值再谈响度
                    delta = -0.5
                delta = max(-3.0, min(3.0, delta))
                if abs(delta) < 0.2 and tp_ok:
                    break
                tmp_fix = output_mp4_path + f".loudfix{pass_i}.mp4"
                corr_filter = build_loudness_correction_filter(delta, tp_max)
                try:
                    self._run_cmd([
                        "ffmpeg", "-y", "-i", output_mp4_path,
                        "-map", "0:v:0", "-map", "0:a:0",
                        "-c:v", "copy",
                        "-af", corr_filter,
                        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                        "-movflags", "+faststart",
                        tmp_fix,
                    ], cwd=self.work_dir, desc=f"响度闭环修正 #{pass_i} ({delta:+.2f}dB)")
                except Exception as e:
                    print(f"[LOUDNORM] 闭环修正 #{pass_i} 失败（保留上一版）: {e}")
                    if os.path.exists(tmp_fix):
                        try:
                            os.remove(tmp_fix)
                        except OSError:
                            pass
                    break
                if not os.path.isfile(tmp_fix) or os.path.getsize(tmp_fix) == 0:
                    break
                os.replace(tmp_fix, output_mp4_path)
                loudness_corrections = pass_i
                m0 = measure_ebur128_loudness(output_mp4_path)
                loudness_measurements.append({"pass": pass_i, **m0})
                print(f"[LOUDNORM] 闭环修正 #{pass_i}: delta={delta:+.2f}dB -> "
                      f"I={m0.get('integrated_lufs')} LUFS, TP={m0.get('true_peak_dbtp')} dBTP")
        except Exception as e:
            print(f"[LOUDNORM] 闭环校验跳过（{e}）")

        if loudness_corrections == 3:
            if loudness_measurements[-1]["pass"] != 3:
                raise RuntimeError("三轮响度校正后复测失败")
            final_i = m0.get("integrated_lufs")
            final_tp = m0.get("true_peak_dbtp")
            tolerance = float(audio_c.get("loudness_tolerance", 1.5))
            if (final_i is None or not abs(final_i - target_lufs) <= tolerance
                    or final_tp is None or not final_tp <= tp_max):
                raise RuntimeError(f"三轮响度校正后未达标 I={final_i} LUFS, TP={final_tp} dBTP")

        # —— 5.6 叠加元素清单（QC 复测依据） -—
        zoom_c_meta = self.constraints.get("zoom_effect", {}) or {}
        magn_c_meta = self.constraints.get("magnifier_effect", {}) or {}
        magnifier_events = []
        for c in plan["clips"]:
            m = c.get("magnifier") or {}
            if not m.get("enabled"):
                continue
            r = int(m.get("r", magn_c_meta.get("radius", 130)) or 130)
            cx = max(r + 8, min(OUT_W - r - 8, int(m.get("cx", 0))))
            cy = max(r + 100, min(OUT_H - r - 260, int(m.get("cy", 0))))
            magnifier_events.append({
                "clip_id": c["id"],
                "cx": cx, "cy": cy, "r": r,
                "zoom": float(m.get("zoom", magn_c_meta.get("zoom", 1.8)) or 1.8),
                "t_in": float(m.get("t_in", 0.3)),
                "t_out": float(m.get("t_out", 0.0)),
                "box": [cx - r, cy - r, cx + r, cy + r],
            })
        overlay_meta = {
            "render_profile": render_profile,
            "packaging_mode": pkg_cfg.get("mode", "standard"),
            "text_layers_enabled": text_on,
            "subtitles": {
                "margin_v": sub_margin_v,
                "font_size": sub_font_size,
                "max_highlights_per_line": sub_max_hl,
            },
            "platform_bar": {
                "applied": bool(bar_png),
                "suppressed_by_packaging": bool(bar_suppressed_by_pkg),
                "height": int(bar_c.get("height", 88) or 88) if bar_png else 0,
                "top": int(bar_c.get("top", 0) or 0),
                "shop_name": shop_name if bar_png else "",
                "account": account if bar_png else "",
            } if bar_png else {
                "applied": False,
                "suppressed_by_packaging": bool(bar_suppressed_by_pkg),
            },
            "model_size_badge": {
                "applied": bool(badge_png),
                "x": badge_box["x"],
                "y": badge_box["y"],
                "w": badge_box["w"],
                "h": badge_box["h"],
                "lines": badge_box["lines"],
            } if badge_png else {"applied": False},
            "hook_card": {
                "applied": bool(hook_png),
                "x": (OUT_W - int(hook_c.get("width", 720) or 720)) // 2,
                "y": hook_y,
                "w": int(hook_c.get("width", 720) or 720),
                "h": int(hook_c.get("height", 168) or 168),
                "t_in": 0.0, "t_out": 2.5,
                "text": hook_text,
            },
            "cta_badge": {
                "applied": bool(cta_png),
                "x": 40, "y": 1440, "w": 480, "h": 100,
                "t_in": max(0.0, total_dur - 2.5), "t_out": total_dur,
                "text": cta_text,
            },
            "sticker_events": [
                {
                    "clip_id": os.path.basename(png).replace("_sticker.png", ""),
                    "png": os.path.basename(png),
                    "t_in": round(t_in, 3),
                    "t_out": round(t_out, 3),
                    "fade_in_sec": fade_in_s,
                    "fade_out_sec": fade_out_s,
                    "size": sticker_size,
                    "side": st_side,
                    "x": (OUT_W - sticker_size - sticker_mx) if st_side == "right" else sticker_mx,
                    "y": st_y,
                }
                for (png, t_in, t_out, st_side, st_y) in sticker_pngs
            ],
            "zoom_events": [
                {
                    "clip_id": c["id"],
                    "zoom": c.get("zoom", 1.0),
                    "trigger_sec": float(zoom_c_meta.get("trigger_sec", 0.8)),
                    "transition_sec": float(zoom_c_meta.get("transition_sec", 1.2)),
                    "easing": str(zoom_c_meta.get("easing", "smoothstep")),
                    "y_anchor": c.get("y_anchor", 0.35),
                }
                for c in plan["clips"] if float(c.get("zoom", 1.0) or 1.0) > 1.0
            ],
            # 2026-10-27 新增：放大镟 / 转场 / 淡入淡出 / 违规处理
            "magnifier_events": magnifier_events,
            "transition": {
                # use_trans 已随 R7 重构移入 build_transition_chain，
                # 这里按"是否真的发生了视频叠化"来记录（硬切模式为 False）。
                "applied": bool(trans_d > 0.0 and trans_on),
                "type": "fade" if (trans_d > 0.0 and trans_on) else "none",
                "duration_sec": round(trans_d, 3) if (trans_d > 0.0 and trans_on) else 0.0,
                "audio_crossfade": bool(audio_xfade and trans_d > 0.0 and trans_on),
                "n_clips": n_clips,
                # R7 风格来源，便于人工复核成片属于哪种剪辑语言
                "style_mode": (_tstyle.get("mode") if _tstyle else None),
            },
            "fade": {
                "applied": bool(fade_in > 0 or fade_out > 0),
                "fade_in_sec": round(fade_in, 3),
                "fade_out_sec": round(fade_out, 3),
            },
            "dedup_profile": dedup_meta,
            "violation_handling": {
                "subtitle_masked_words": sorted(set(masked_words)),
                "n_subtitle_masked": len(masked_words),
                "applied": self.violation_report.get("applied", {}),
            },
            "mirror_clips": [c["id"] for c in plan["clips"]
                             if c.get("effect") == "hflip"
                             and c["id"] not in self.mirror_abandoned],
            "mirror_abandoned": sorted(self.mirror_abandoned),
            "occlusion_applied": {
                cid: v.get("applied", False)
                for cid, v in (self.occlusion_log or {}).items()
            },
            "occlusion_detail": self.occlusion_log or {},
            "split_clips": [c["id"] for c in plan["clips"]
                            if c.get("effect") == "split"],
            "total_duration": round(total_dur, 3),
            "loudness_measurements": loudness_measurements,
            "loudness_corrections": loudness_corrections,
        }
        meta_path = os.path.join(self.work_dir, "video_overlay_meta.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(overlay_meta, f, ensure_ascii=False, indent=2)
        print(f"[ASSEMBLER] 叠加元素清单已落盘: {meta_path}")

        # 违规处理执行报告（QC 审计依据）
        vreport = {
            "subtitle_masked_words": sorted(set(masked_words)),
            "n_subtitle_masked": len(masked_words),
            "applied": self.violation_report.get("applied", {}),
            "handling_summary": (self.violation_handling.get("summary", {}) or {}),
        }
        vreport_path = os.path.join(self.work_dir, "violation_handling_report.json")
        with open(vreport_path, "w", encoding="utf-8") as f:
            json.dump(vreport, f, ensure_ascii=False, indent=2)

        print(f"[ASSEMBLER] 成片导出成功: {output_mp4_path} ({total_dur:.2f}s)")
        return output_mp4_path, total_dur
