# -*- coding: utf-8 -*-
"""
competitor_downloader.py - 竞品短视频链接解析与无水印下载器 (V3.5)
====================================================================
职责：
  1. 从用户粘贴的抖音分享口令（如 `6.48 复制打开抖音... https://v.douyin.com/xxx/`）
     或直接视频链接（`douyin.com/video/<id>` / `iesdouyin.com/share/video/<id>`）提取规范链接与 `aweme_id`；
  2. 支持多下载源策略（按零配置优先级自动回退）：
     - Primary：Playwright 本地公开网页渲染（Edge/Chrome/Chromium），拦截 `aweme/v1/web/aweme/detail/`
       提取无水印视频直链、官方封面图（origin_cover/cover）、文案、话题标签与公开互动指标；
     - Optional API：兼容自建 `Evil0ctal/Douyin_TikTok_Download_API` REST 接口（`--api-url`）；
     - Optional CLI：支持 `yt-dlp` 下载其他平台或显式启用回退（`--use-yt-dlp`）；
     - Local File：直接接入本地竞品 `.mp4` 文件（零网络依赖）。
  3. 安全红线：仅读取公开作品页面数据，绝不绕过登录墙、滑动验证码或反爬挑战；
     若页面触发风控拦截，立即抛出 `CompetitorDownloadBlockedError` 明确上报。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple


class CompetitorDownloadError(RuntimeError):
    """竞品视频链接解析或下载失败。"""


class CompetitorDownloadBlockedError(CompetitorDownloadError):
    """目标页面触发登录墙、滑块验证码或访问限制（禁止绕过，直接上报）。"""


_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？；（）()【】\[\]]+", re.IGNORECASE)
_AWEME_ID_RE = re.compile(r"/(?:video|note|slides)/(\d{10,24})(?:[/?#]|$)")
_MODAL_ID_RE = re.compile(r"(?:modal_id|aweme_id|item_ids)=(\d{10,24})")
_AUTHOR_HINT_RE = re.compile(r"看看[【\[](.+?)的作品[】\]]|看看[【\[](.+?)[】\]]的作品")
_HASHTAG_RE = re.compile(r"#([^\s#，。！？；、]+)")

_BLOCKED_HOST_HINTS = (
    "passport.",
    "sso.",
    "verify.",
    "captcha.",
)

_BLOCKED_TEXT_HINTS = (
    "请完成安全验证",
    "滑动拼图",
    "拖动滑块",
    "人机验证",
    "行为验证",
    "验证码",
    "访问频率过高",
)

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0"
)
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.0 Mobile/15E148 Safari/604.1"
)


# ---------------------------------------------------------------- 纯函数解析器（可离线单测）

def extract_share_url(raw_text: str) -> str:
    """从抖音分享口令或纯 URL 文本中提取规范 http/https 链接。"""
    if not raw_text or not str(raw_text).strip():
        raise CompetitorDownloadError("竞品视频链接不能为空")
    s = str(raw_text).strip()
    m = _URL_RE.search(s)
    if not m:
        raise CompetitorDownloadError(f"未在输入文本中识别到有效链接: {s[:120]}")
    url = m.group(0).rstrip(".,;!?】）)")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CompetitorDownloadError(f"无效链接格式: {url}")
    return url


def extract_aweme_id_from_url(url: str) -> Optional[str]:
    """从跳转后的抖音/iesdouyin URL 中提取作品 aweme_id。"""
    if not url:
        return None
    m = _AWEME_ID_RE.search(url)
    if m:
        return m.group(1)
    m2 = _MODAL_ID_RE.search(url)
    if m2:
        return m2.group(1)
    return None


def parse_share_text_hints(raw_text: str) -> Dict[str, Any]:
    """从原始分享文案中提取作者名、话题标签与文案摘要作为离线辅助线索。"""
    text = str(raw_text or "").strip()
    author_m = _AUTHOR_HINT_RE.search(text)
    author_hint = ""
    if author_m:
        author_hint = (author_m.group(1) or author_m.group(2) or "").strip()
    hashtags = list(dict.fromkeys(h.strip() for h in _HASHTAG_RE.findall(text) if h.strip()))
    # 去掉口令前后噪声，保留作品描述片段
    desc_hint = text
    if author_m:
        desc_hint = text[author_m.end():].strip()
    desc_hint = _URL_RE.sub("", desc_hint).strip()
    return {
        "author_hint": author_hint,
        "hashtags_hint": hashtags,
        "desc_hint": desc_hint[:240],
    }


def check_douyin_blocked(url: str, title: str = "", body_text: str = "") -> Optional[str]:
    """检测页面是否触发验证/封禁拦截。未拦截返回 None。"""
    low_url = (url or "").lower()
    for h in _BLOCKED_HOST_HINTS:
        if h in low_url:
            return f"页面重定向至认证/验证域 ({h})"
    combined = f"{title or ''}\n{(body_text or '')[:1500]}"
    has_video_signals = any(tok in combined for tok in ("抖音", "精选", "推荐", "合集"))
    for hint in _BLOCKED_TEXT_HINTS:
        if hint in combined:
            if hint == "验证码" and has_video_signals and "安全验证" not in combined:
                continue
            return f"页面触发风控或人机验证提示: '{hint}'"
    return None


def _pick_url_list(obj: Any) -> List[str]:
    if isinstance(obj, dict):
        urls = obj.get("url_list") or obj.get("urlList") or []
        return [str(u) for u in urls if isinstance(u, str) and u.startswith("http")]
    if isinstance(obj, list):
        return [str(u) for u in obj if isinstance(u, str) and u.startswith("http")]
    return []


def parse_aweme_detail_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """解析抖音 `aweme/v1/web/aweme/detail/` 或兼容 API 返回的 JSON 为标准化元数据。"""
    if not isinstance(payload, dict):
        return {}
    ad = payload.get("aweme_detail")
    if not isinstance(ad, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            ad = data.get("aweme_detail") if isinstance(data.get("aweme_detail"), dict) else data
        else:
            ad = payload
    if not isinstance(ad, dict):
        return {}

    aweme_id = str(ad.get("aweme_id") or ad.get("id") or "").strip()
    desc = str(ad.get("desc") or ad.get("title") or "").strip()
    hashtags = list(dict.fromkeys(h.strip() for h in _HASHTAG_RE.findall(desc) if h.strip()))
    for te in ad.get("text_extra") or []:
        if isinstance(te, dict) and te.get("hashtag_name"):
            hn = str(te["hashtag_name"]).strip()
            if hn and hn not in hashtags:
                hashtags.append(hn)

    author_raw = ad.get("author") if isinstance(ad.get("author"), dict) else {}
    author = {
        "nickname": str(author_raw.get("nickname") or "").strip(),
        "sec_uid": str(author_raw.get("sec_uid") or "").strip(),
        "uid": str(author_raw.get("uid") or "").strip(),
        "follower_count": int(author_raw.get("follower_count") or 0),
    }

    stats_raw = ad.get("statistics") if isinstance(ad.get("statistics"), dict) else {}
    digg = int(stats_raw.get("digg_count") or 0)
    comment = int(stats_raw.get("comment_count") or 0)
    collect = int(stats_raw.get("collect_count") or 0)
    share = int(stats_raw.get("share_count") or 0)
    statistics = {
        "digg_count": digg,
        "comment_count": comment,
        "collect_count": collect,
        "share_count": share,
        "collect_to_digg_ratio": round(collect / digg, 4) if digg > 0 else 0.0,
        "share_to_digg_ratio": round(share / digg, 4) if digg > 0 else 0.0,
    }

    vid_obj = ad.get("video") if isinstance(ad.get("video"), dict) else {}
    video_urls: List[str] = []

    # 优先挑选高码率且为 H.264/MP4 的无水印直链（兼容所有本地 FFmpeg/OpenCV 管线）
    bit_rates = vid_obj.get("bit_rate") if isinstance(vid_obj.get("bit_rate"), list) else []
    sorted_br = sorted(
        [b for b in bit_rates if isinstance(b, dict)],
        key=lambda b: (
            0 if int(b.get("is_h265") or 0) == 0 else 1,
            -int(b.get("bit_rate") or 0),
        ),
    )
    for br in sorted_br:
        for u in _pick_url_list(br.get("play_addr")):
            if u not in video_urls:
                video_urls.append(u)

    for key in ("play_addr", "play_addr_h264", "download_addr"):
        for u in _pick_url_list(vid_obj.get(key)):
            # 替换 playwm -> play 以优先无水印流
            clean_u = u.replace("/playwm/", "/play/")
            if clean_u not in video_urls:
                video_urls.append(clean_u)

    cover_urls: List[str] = []
    for key in ("origin_cover", "cover", "dynamic_cover"):
        for u in _pick_url_list(vid_obj.get(key)):
            if u not in cover_urls:
                cover_urls.append(u)

    music_raw = ad.get("music") if isinstance(ad.get("music"), dict) else {}
    music_info = {
        "title": str(music_raw.get("title") or "").strip(),
        "author": str(music_raw.get("author") or "").strip(),
        "is_original": bool(music_raw.get("is_original", False)),
    }

    anchor_raw = ad.get("anchor_info") if isinstance(ad.get("anchor_info"), dict) else {}
    anchor_title = str(anchor_raw.get("title") or "").strip()

    images_raw = ad.get("images") if isinstance(ad.get("images"), list) else []
    aweme_type = int(ad.get("aweme_type") or 0)
    is_image_note = bool((aweme_type == 68 or len(images_raw) > 0) and not video_urls)

    return {
        "aweme_id": aweme_id,
        "aweme_type": aweme_type,
        "is_image_note": is_image_note,
        "desc": desc,
        "hashtags": hashtags,
        "author": author,
        "statistics": statistics,
        "duration_ms": int(vid_obj.get("duration") or ad.get("duration") or 0),
        "width": int(vid_obj.get("width") or 0),
        "height": int(vid_obj.get("height") or 0),
        "video_urls": video_urls,
        "cover_urls": cover_urls,
        "music": music_info,
        "anchor_title": anchor_title,
        "create_time": int(ad.get("create_time") or 0),
    }


# ---------------------------------------------------------------- 运行时下载器

def resolve_short_douyin_url(url: str, timeout: int = 15) -> Tuple[str, Optional[str]]:
    """跟踪 `v.douyin.com` 短链重定向，返回 `(final_url, aweme_id)`。"""
    import requests

    aweme_id = extract_aweme_id_from_url(url)
    if aweme_id:
        return url, aweme_id
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": _MOBILE_UA},
            allow_redirects=True,
            timeout=timeout,
        )
    except Exception as e:
        raise CompetitorDownloadError(f"短链重定向解析失败 ({url}): {type(e).__name__}: {e}") from e
    final_url = resp.url or url
    blocked = check_douyin_blocked(final_url)
    if blocked:
        raise CompetitorDownloadBlockedError(blocked)
    aweme_id = extract_aweme_id_from_url(final_url)
    return final_url, aweme_id


def _ffprobe_basic(video_path: str) -> Dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height,r_frame_rate",
        "-of",
        "json",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise CompetitorDownloadError(f"下载视频 ffprobe 校验失败: {res.stderr.strip()}")
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams") or []
    vs = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not vs:
        raise CompetitorDownloadError("下载文件不包含有效视频流")
    fmt = info.get("format") or {}
    return {
        "width": int(vs.get("width") or 0),
        "height": int(vs.get("height") or 0),
        "codec": str(vs.get("codec_name") or ""),
        "fps": str(vs.get("r_frame_rate") or ""),
        "duration_sec": round(float(fmt.get("duration") or 0.0), 3),
        "size_bytes": int(fmt.get("size") or os.path.getsize(video_path)),
    }


def _stream_download(urls: List[str], dest_path: str, *, referer: str, timeout: int = 60, min_bytes: int = 20_000) -> str:
    import requests

    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    headers = {
        "User-Agent": _DESKTOP_UA,
        "Referer": referer,
        "Accept": "*/*",
    }
    last_err = ""
    tmp_path = dest_path + ".part"
    for u in urls:
        try:
            with requests.get(u, headers=headers, stream=True, timeout=timeout) as r:
                if r.status_code not in (200, 206):
                    last_err = f"HTTP {r.status_code} for {u[:80]}"
                    continue
                total = 0
                with open(tmp_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            total += len(chunk)
                if total < min_bytes:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                    last_err = f"文件过小 ({total} bytes) for {u[:80]}"
                    continue
                os.replace(tmp_path, dest_path)
                return u
        except Exception as e:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            last_err = f"{type(e).__name__}: {e}"
    raise CompetitorDownloadError(f"所有直链下载均失败（尝试 {len(urls)} 个 URL）: {last_err}")


def _fetch_via_playwright_desktop(aweme_id: str, timeout_ms: int = 30000) -> Dict[str, Any]:
    """通过本地 Playwright（Edge/Chrome/Chromium）打开公开桌面详情页并拦截 `aweme/detail` 元数据。"""
    from playwright.sync_api import sync_playwright

    target_url = f"https://www.douyin.com/video/{aweme_id}"
    captured_payloads: List[Dict[str, Any]] = []
    captured_video_urls: List[str] = []

    with sync_playwright() as p:
        browser = None
        launch_errors = []
        for channel in ("msedge", "chrome", None):
            try:
                if channel:
                    browser = p.chromium.launch(headless=True, channel=channel)
                else:
                    browser = p.chromium.launch(headless=True)
                break
            except Exception as e:
                launch_errors.append(f"{channel or 'chromium'}: {e}")
        if browser is None:
            raise CompetitorDownloadError(f"无法启动 Playwright 浏览器: {'; '.join(launch_errors)}")

        try:
            ctx = browser.new_context(
                user_agent=_DESKTOP_UA,
                viewport={"width": 1280, "height": 800},
                locale="zh-CN",
            )
            page = ctx.new_page()

            def on_response(resp) -> None:
                u = resp.url
                ct = (resp.headers or {}).get("content-type", "")
                if "aweme/v1/web/aweme/detail" in u and "json" in ct:
                    try:
                        j = resp.json()
                        if isinstance(j, dict) and j.get("aweme_detail"):
                            captured_payloads.append(j)
                    except Exception:
                        pass
                elif "video" in ct and "uuu_265.mp4" not in u and "douyinstatic" not in u:
                    if u not in captured_video_urls:
                        captured_video_urls.append(u)

            page.on("response", on_response)
            page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            # 轮询等待详情接口返回（最长 7 秒）
            for _ in range(14):
                if captured_payloads:
                    break
                page.wait_for_timeout(500)

            title = page.title()
            final_url = page.url
            try:
                body_text = page.inner_text("body")[:1500]
            except Exception:
                body_text = ""

            dom_sources = page.eval_on_selector_all(
                "video source, video",
                "els => els.map(e => e.src || e.getAttribute('src') || '').filter(Boolean)",
            )
            for src in dom_sources or []:
                if isinstance(src, str) and src.startswith("http") and "uuu_265.mp4" not in src:
                    if src not in captured_video_urls:
                        captured_video_urls.append(src)
        finally:
            browser.close()

    if captured_payloads:
        meta = parse_aweme_detail_payload(captured_payloads[0])
        for u in captured_video_urls:
            if u not in meta["video_urls"]:
                meta["video_urls"].append(u)
        meta["source_page_url"] = target_url
        meta["fetcher"] = "playwright_desktop_web"
        return meta

    blocked_reason = check_douyin_blocked(final_url, title, body_text)
    if blocked_reason:
        raise CompetitorDownloadBlockedError(blocked_reason)

    if captured_video_urls:
        return {
            "aweme_id": aweme_id,
            "desc": title.replace(" - 抖音", "").strip(),
            "hashtags": list(dict.fromkeys(_HASHTAG_RE.findall(title))),
            "author": {"nickname": "", "sec_uid": "", "uid": "", "follower_count": 0},
            "statistics": {},
            "duration_ms": 0,
            "width": 0,
            "height": 0,
            "video_urls": captured_video_urls,
            "cover_urls": [],
            "music": {},
            "anchor_title": "",
            "create_time": 0,
            "source_page_url": target_url,
            "fetcher": "playwright_dom_fallback",
        }

    raise CompetitorDownloadError(f"未能从 {target_url} 解析到公开视频流（页面标题: {title}）")


def _fetch_via_custom_api(share_url: str, api_url: str, timeout: int = 25) -> Dict[str, Any]:
    """兼容自建 Evil0ctal/Douyin_TikTok_Download_API 服务接口。"""
    import requests

    endpoint = api_url.rstrip("/")
    if "/api/" not in endpoint:
        endpoint = f"{endpoint}/api/hybrid/video_data"
    resp = requests.get(endpoint, params={"url": share_url, "minimal": "false"}, timeout=timeout)
    if resp.status_code != 200:
        raise CompetitorDownloadError(f"自建解析 API 返回 HTTP {resp.status_code}")
    payload = resp.json()
    meta = parse_aweme_detail_payload(payload)
    if not meta.get("video_urls"):
        raise CompetitorDownloadError("自建解析 API 未返回有效视频直链")
    meta["fetcher"] = "douyin_tiktok_download_api"
    return meta


def download_competitor_video(
    raw_input: str,
    output_root: str,
    *,
    api_url: Optional[str] = None,
    use_yt_dlp: bool = False,
    timeout_ms: int = 30000,
) -> Dict[str, Any]:
    """
    统一下载入口：接收本地视频路径或抖音分享口令/URL，下载视频与官方封面并落盘 metadata.json。
    """
    # 1) 本地已有竞品视频文件直通模式
    if raw_input and os.path.isfile(raw_input):
        src_abs = os.path.abspath(raw_input)
        stem = re.sub(r"[^\w\-]", "_", os.path.splitext(os.path.basename(src_abs))[0]).strip("_") or "local_video"
        work_dir = os.path.join(output_root, stem)
        os.makedirs(work_dir, exist_ok=True)
        local_copy = os.path.join(work_dir, "source_video.mp4")
        if os.path.abspath(local_copy) != src_abs:
            shutil.copy2(src_abs, local_copy)
        probe = _ffprobe_basic(local_copy)
        meta = {
            "aweme_id": stem,
            "source_type": "local_file",
            "original_input": src_abs,
            "desc": os.path.splitext(os.path.basename(src_abs))[0],
            "hashtags": [],
            "author": {"nickname": "", "sec_uid": "", "uid": "", "follower_count": 0},
            "statistics": {},
            "video_path": os.path.abspath(local_copy),
            "official_cover_path": None,
            "probe": probe,
            "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        meta_path = os.path.join(work_dir, "metadata.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        meta["work_dir"] = os.path.abspath(work_dir)
        meta["metadata_path"] = os.path.abspath(meta_path)
        return meta

    # 2) 在线分享链接模式
    share_url = extract_share_url(raw_input)
    hints = parse_share_text_hints(raw_input)
    resolved_url, aweme_id = resolve_short_douyin_url(share_url)
    meta: Dict[str, Any] = {}

    if api_url:
        meta = _fetch_via_custom_api(share_url, api_url=api_url)
    elif aweme_id and ("douyin.com" in resolved_url or "iesdouyin.com" in resolved_url):
        if "/note/" in resolved_url or "/slides/" in resolved_url:
            raise CompetitorDownloadError(
                f"该链接为抖音图文/图集作品 ({resolved_url})，非视频作品，暂不支持视频剪辑节奏拆解"
            )
        try:
            meta = _fetch_via_playwright_desktop(aweme_id, timeout_ms=timeout_ms)
        except CompetitorDownloadBlockedError:
            raise
        except CompetitorDownloadError:
            if use_yt_dlp:
                meta = {"aweme_id": aweme_id, "fetcher": "yt_dlp", "video_urls": []}
            else:
                raise
    elif use_yt_dlp:
        meta = {"aweme_id": aweme_id or f"vid_{int(time.time())}", "fetcher": "yt_dlp", "video_urls": []}
    else:
        raise CompetitorDownloadError(
            f"未能从链接中解析抖音 aweme_id ({resolved_url})；若为其他平台请附加 --use-yt-dlp"
        )

    if meta.get("is_image_note") and not meta.get("video_urls"):
        raise CompetitorDownloadError(
            f"作品 {meta.get('aweme_id') or aweme_id} 为抖音图文/图集笔记（无视频流），暂不支持视频节奏拆解"
        )

    item_id = str(meta.get("aweme_id") or aweme_id or f"vid_{int(time.time())}")
    work_dir = os.path.join(output_root, f"dy_{item_id}")
    os.makedirs(work_dir, exist_ok=True)
    video_path = os.path.join(work_dir, "source_video.mp4")

    if meta.get("fetcher") == "yt_dlp" or (use_yt_dlp and not meta.get("video_urls")):
        try:
            import yt_dlp
        except ImportError as e:
            raise CompetitorDownloadError("未安装 yt-dlp，请先执行 `pip install yt-dlp` 后重试") from e

        ydl_opts = {
            "outtmpl": video_path,
            "format": "mp4/bestvideo+bestaudio/best",
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(resolved_url, download=True) or {}
                meta.setdefault("desc", info.get("description") or info.get("title") or "")
                meta.setdefault("author", {"nickname": info.get("uploader") or ""})
        except Exception as e:
            raise CompetitorDownloadError(f"yt-dlp 下载失败 ({resolved_url}): {type(e).__name__}: {e}") from e
        used_url = resolved_url
    else:
        used_url = _stream_download(
            meta.get("video_urls") or [],
            video_path,
            referer="https://www.douyin.com/",
            timeout=90,
            min_bytes=20_000,
        )

    probe = _ffprobe_basic(video_path)

    # 下载官方封面图（origin_cover / cover）
    official_cover_path: Optional[str] = None
    cover_urls = meta.get("cover_urls") or []
    if cover_urls:
        cov_dest = os.path.join(work_dir, "official_cover.jpg")
        try:
            _stream_download(cover_urls, cov_dest, referer="https://www.douyin.com/", timeout=30, min_bytes=2_000)
            official_cover_path = os.path.abspath(cov_dest)
        except Exception:
            official_cover_path = None

    # 回填分享口令中的作者/描述线索（若页面字段为空）
    if not (meta.get("author") or {}).get("nickname") and hints.get("author_hint"):
        meta.setdefault("author", {})["nickname"] = hints["author_hint"]
    if not meta.get("desc") and hints.get("desc_hint"):
        meta["desc"] = hints["desc_hint"]

    meta.update(
        {
            "aweme_id": item_id,
            "source_type": "douyin_share_link",
            "original_input": raw_input,
            "share_url": share_url,
            "resolved_url": resolved_url,
            "downloaded_stream_url": used_url,
            "video_path": os.path.abspath(video_path),
            "official_cover_path": official_cover_path,
            "probe": probe,
            "work_dir": os.path.abspath(work_dir),
            "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    )

    meta_path = os.path.join(work_dir, "metadata.json")
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    meta["metadata_path"] = os.path.abspath(meta_path)
    return meta
