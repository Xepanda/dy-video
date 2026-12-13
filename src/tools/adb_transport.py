#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""adb_transport.py - 无线 ADB 连接保活、瞬时断连自愈与 mDNS 重发现公共模块（V3.9）。

供 `scripts/jiuyifang_collector.py` 与 `scripts/douyin_scheduled_publisher.py` 共享，
解决跨终端会话无线 ADB daemon 自动退出导致 `device not found` 的痛点，并确保
破坏性命令（如 `rm`）绝不在模糊传输异常后盲目重试。
"""

from __future__ import annotations

import re
import subprocess
import time
from typing import Dict, List, Optional, Sequence, Tuple

TRANSIENT_ADB_ERROR_HINTS: Tuple[str, ...] = (
    "device offline",
    "not found",
    "closed",
    "protocol fault",
    "broken pipe",
    "connection reset",
    "cannot connect",
    "unable to connect",
    "host is down",
    "no route to host",
    "timed out",
    "超时",
    "transport error",
)


def is_wireless_serial(serial: str) -> bool:
    """判断 ADB serial 是否属于局域网无线调试端点（IP:PORT 或 Android 11+ TLS mDNS）。"""
    s = (serial or "").strip()
    if not s:
        return False
    if "_adb-tls-connect._tcp" in s or s.startswith("adb-"):
        return True
    if ":" in s:
        _, port_str = s.rsplit(":", 1)
        return port_str.isdigit()
    return False


def is_transient_adb_error(message: str) -> bool:
    """判断异常文本是否属于可自动重连恢复的瞬时无线 ADB 断连故障。"""
    low = (message or "").lower()
    return any(hint in low for hint in TRANSIENT_ADB_ERROR_HINTS)


def parse_mdns_wireless_endpoints(mdns_output: str) -> List[Dict[str, str]]:
    """解析 `adb mdns services` 输出，提取 `_adb-tls-connect._tcp` 无线调试端点列表。"""
    services: List[Dict[str, str]] = []
    for raw_line in (mdns_output or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("list of "):
            continue
        parts = re.split(r"\s+", line)
        if len(parts) < 3:
            continue
        name, svc_type, endpoint = parts[0], parts[1], parts[2]
        if "_adb-tls-connect" not in svc_type or ":" not in endpoint:
            continue
        host, port = endpoint.rsplit(":", 1)
        if not port.isdigit():
            continue
        services.append(
            {
                "name": name,
                "service_type": svc_type,
                "endpoint": endpoint,
                "host": host,
                "port": port,
            }
        )
    return services


def _device_state_from_list(devices_output: str, serial: str) -> Optional[str]:
    for raw_line in (devices_output or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[0] == serial:
            return parts[1]
    return None


def _run_raw(
    adb_path: str,
    args: Sequence[str],
    *,
    timeout: int = 20,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    cmd = [adb_path, *args]
    if binary:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _ping_endpoint(adb_path: str, endpoint: str, timeout: int = 8) -> bool:
    try:
        ping = _run_raw(adb_path, ["-s", endpoint, "shell", "echo", "ok"], timeout=timeout)
        return ping.returncode == 0 and "ok" in (ping.stdout or "")
    except subprocess.TimeoutExpired:
        return False


def _try_connect_endpoint(adb_path: str, endpoint: str, timeout: int = 12) -> bool:
    ep = (endpoint or "").strip()
    if not ep:
        return False
    try:
        dev_res = _run_raw(adb_path, ["devices"], timeout=min(10, timeout))
        state = _device_state_from_list(dev_res.stdout or "", ep)
        if state == "unauthorized":
            raise RuntimeError(
                f"无线设备 {ep} 处于 unauthorized 未授权状态，请在手机确认调试授权弹窗"
            )
        if state == "device":
            if _ping_endpoint(adb_path, ep, timeout=min(8, timeout)):
                return True
            # 幽灵在线态：显式断开后重连，避免永远卡在死 socket
            _run_raw(adb_path, ["disconnect", ep], timeout=8)
            state = None
        elif state == "offline":
            _run_raw(adb_path, ["disconnect", ep], timeout=8)

        if state != "device":
            conn = _run_raw(adb_path, ["connect", ep], timeout=timeout)
            combined = f"{conn.stdout or ''} {conn.stderr or ''}".lower()
            if "failed to authenticate" in combined or "unauthorized" in combined:
                raise RuntimeError(f"无线设备 {ep} 认证/授权失败: {(conn.stdout or conn.stderr or '').strip()}")
            if "unable to connect" in combined or "cannot connect" in combined or conn.returncode != 0:
                return False
        return _ping_endpoint(adb_path, ep, timeout=min(8, timeout))
    except subprocess.TimeoutExpired:
        return False


def _mdns_service_matches_target(svc: Dict[str, str], target: str) -> bool:
    """严格按原设备 IP 或 mDNS 服务名精确匹配，禁止跨设备误连局域网内其他手机。"""
    if ":" in target:
        host = target.rsplit(":", 1)[0].strip()
        return bool(host and svc.get("host") == host)
    # Android 11+ mDNS serial 格式: adb-SERIAL-xxxxxx._adb-tls-connect._tcp
    svc_name = target.split(".", 1)[0].strip()
    return bool(svc_name and svc.get("name") == svc_name)


def ensure_wireless_connected(
    adb_path: str,
    serial: str,
    *,
    allow_mdns: bool = True,
    timeout: int = 12,
    retries: int = 2,
) -> str:
    """确保无线 ADB 端点已在线；掉线时自动重连原端点，必要时经 mDNS 精确捕获同设备新端口。"""
    target = (serial or "").strip()
    if not target:
        raise ValueError("必须提供设备 serial")
    if not is_wireless_serial(target):
        return target

    for attempt in range(max(1, int(retries))):
        if _try_connect_endpoint(adb_path, target, timeout=timeout):
            return target
        if attempt + 1 < retries:
            time.sleep(1.0)

    if allow_mdns:
        try:
            mdns_res = _run_raw(adb_path, ["mdns", "services"], timeout=10)
            for svc in parse_mdns_wireless_endpoints(mdns_res.stdout or ""):
                ep = svc["endpoint"]
                if _mdns_service_matches_target(svc, target) and _try_connect_endpoint(adb_path, ep, timeout=timeout):
                    return ep
        except subprocess.TimeoutExpired:
            pass

    raise RuntimeError(
        f"无线 ADB 端点 {target} 连接失败或已离线，请检查手机无线调试开关与局域网状态"
    )


def run_adb_with_reconnect(
    adb_path: str,
    serial: str,
    args: Sequence[str],
    *,
    check: bool = True,
    timeout: int = 60,
    binary: bool = False,
    retry_on_disconnect: bool = True,
    allow_mdns: bool = True,
) -> Tuple[subprocess.CompletedProcess, str]:
    """执行设备级 ADB 命令，乐观直连优先，仅在瞬时断连时 `adb connect` 恢复并重试 1 次。

    注意：对 `rm` 等破坏性命令请传 `retry_on_disconnect=False`，绝不在模糊传输失败或超时后重复删除。
    """
    active_serial = (serial or "").strip()
    try:
        res = _run_raw(adb_path, ["-s", active_serial, *args], timeout=timeout, binary=binary)
    except subprocess.TimeoutExpired:
        if not (retry_on_disconnect and is_wireless_serial(active_serial)):
            raise
        active_serial = ensure_wireless_connected(
            adb_path, active_serial, allow_mdns=allow_mdns, retries=2
        )
        res = _run_raw(adb_path, ["-s", active_serial, *args], timeout=timeout, binary=binary)

    if res.returncode != 0 and retry_on_disconnect and is_wireless_serial(active_serial):
        err_msg = (
            (res.stderr.decode("utf-8", errors="replace") if isinstance(res.stderr, bytes) else (res.stderr or ""))
            + " "
            + (res.stdout.decode("utf-8", errors="replace") if isinstance(res.stdout, bytes) else (res.stdout or ""))
        )
        if is_transient_adb_error(err_msg):
            active_serial = ensure_wireless_connected(
                adb_path, active_serial, allow_mdns=allow_mdns, retries=2
            )
            res = _run_raw(adb_path, ["-s", active_serial, *args], timeout=timeout, binary=binary)

    if check and res.returncode != 0:
        raise subprocess.CalledProcessError(
            res.returncode,
            [adb_path, "-s", active_serial, *args],
            output=res.stdout,
            stderr=res.stderr,
        )
    return res, active_serial


PNG_MAGIC: bytes = b"\x89PNG\r\n\x1a\n"


def adb_screencap_bytes(
    adb_path: str,
    serial: str,
    *,
    timeout: int = 20,
    allow_mdns: bool = True,
) -> Optional[bytes]:
    """经 `exec-out screencap -p` 直接取回 PNG 二进制流（手机零落盘、零 pull、零 rm）。

    失败（命令非 0、超时或 PNG 魔数不符）一律返回 None，由调用方回退落盘拉取模式。
    """
    try:
        res, _ = run_adb_with_reconnect(
            adb_path,
            serial,
            ["exec-out", "screencap", "-p"],
            check=False,
            timeout=timeout,
            binary=True,
            retry_on_disconnect=False,
            allow_mdns=allow_mdns,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    if res.returncode != 0:
        return None
    data = res.stdout if isinstance(res.stdout, bytes) else bytes(res.stdout or b"")
    if not data or not data.startswith(PNG_MAGIC):
        return None
    return data
