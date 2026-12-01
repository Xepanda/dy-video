# 安卓真机 ADB 无线调试配置、异常处理与验证规范

> **适用场景**：小米 `Mi 10S`（Android 13 / MIUI & HyperOS）等 Android 11+ 真机脱离 USB 数据线，通过局域网 **Android 原生无线调试（TLS 动态端口）** 完成 `scripts/jiuyifang_collector.py` 整条素材与链接自动化采集链路。
> **核心升级（相较传统 `adb tcpip 5555`）**：传统 `tcpip 5555` 在手机重启或网络重置后会失效，必须重新插 USB 线激活；**Android 11+ 原生无线调试（`adb pair` + 无线调试开关）** 配对一次后持久化保存于手机「已配对的设备」中，**手机全程无需再连接电脑 USB**。

---

## 一、前置条件清单（Prerequisites）

### 1. 手机端系统设置（小米 MIUI / HyperOS 必查项）
1. **开启开发者选项**：`设置 → 我的设备 → 全部参数与信息 → 连续点击系统版本号 7 次`。
2. **开启无线调试**：`设置 → 更多设置 → 开发者选项 → 无线调试`（开关打开，并在弹窗勾选「始终允许在此网络上进行调试」）。
3. **关键必开项 — 开启「USB 调试（安全设置）」**：
   - 小米手机默认会阻止通过 ADB 注入触控事件（`input swipe / keyevent` 报 `INJECT_EVENTS` 权限拒绝）；
   - 必须在开发者选项中开启 **`USB 调试（安全设置）`**（开启需要插入 SIM 卡并登录小米账号验证，开启一次后无线调试同样生效）。
4. **防休眠与防锁屏设置**（脱离电脑 USB 后最常见掉线/误点根因）：
   - 开启开发者选项中的 **「不锁定屏幕（充电时屏幕不会休眠）」**，并将手机接普通电源充电器（无需连电脑）；
   - 将息屏时间调长（如 10 分钟或永不），或执行采集前确保屏幕处于已解锁状态；
   - 在 `设置 → 应用设置 → 微信 → 省电策略` 设为 **「无限制」**，避免后台下载大视频被系统杀进程。
5. **自动校准系统时间**：
   - `设置 → 更多设置 → 日期与时间 → 自动设置时间` 开启（防止与电脑时钟偏差 >180s 触发小程序「服务器打瞌睡」签名校验失败）。

### 2. 网络与电脑端环境条件
1. **同局域网互通**：手机与电脑连接同一路由器局域网（2.4G/5G 同网段即可），**关闭路由器「AP 隔离 / 客户端隔离」**。
2. **建议路由器绑定静态 IP（DHCP 静态分配）**：将手机 MAC 固定到同一内网 IP（例如 `192.168.1.100`），避免 IP 漂移。
3. **ADB 版本要求**：`platform-tools >= 30.0.0`（支持 `adb pair` 与 mDNS；本机已实测 `1.0.41 / 37.0.3` 正常）。
4. **首次配对（仅需一次）**：
   - 手机进入 `无线调试 → 使用配对码配对设备`，记录「IP 地址和端口（配对端口）」与 6 位配对码；
   - 在电脑执行：
     ```bash
     python scripts/jiuyifang_collector.py --mode pair \
       --adb "<path_to_adb.exe>" \
       --pair-addr 192.168.1.100:<配对端口> \
       --pair-code <6位配对码> \
       --serial 192.168.1.100:<无线调试主页面端口>
     ```
   - 配对成功后，手机「已配对的设备」将持久出现电脑名（例如 `<user>@<hostname>`），后续不再需要重新配对。

---

## 二、无线优先连接状态机（代码已实现）

`scripts/jiuyifang_collector.py` 的 `AdbClient.connect()` 已升级为 **Android 11+ 无线优先** 策略：

1. **显式指定优先**：`--serial <IP:PORT>` 或环境变量 `ADB_WIRELESS_TARGET`；若加 `--wireless-only` 参数，**严格拒绝任何 USB 序列号回退**；
2. **在线无线设备优选**：自动扫描 `adb devices -l`，**原生 TLS 无线调试（非 5555 端口 / `_adb-tls-connect._tcp`）优先级高于旧 `tcpip:5555`**，并用 `shell echo ok` 做活体探针，过滤幽灵连接；
3. **mDNS 自动发现**：调用 `adb mdns services` 自动捕获局域网内 `_adb-tls-connect._tcp` 端点（可无感应对端口轮换）；
4. **本地缓存自动重连**：自动读写 `output/collector_debug/adb_wireless.json`（已 `.gitignore`，不入库），记住最近一次成功的 `IP:端口` 与 `adb.exe` 路径；后续直接运行 `--wireless-only` 无需重复传 `--adb` 和 `--serial`；
5. **USB 仅作可选兼容**：仅在**未**传 `--wireless-only` 且无线均不可达时，才兼容旧 USB 设备或 USB 自动引导 `tcpip 5555`。

---

## 三、异常处理与自动恢复机制

| 异常现象 | 常见根因 | 代码自动处理 | 人工排查 / 恢复步骤 |
| :--- | :--- | :--- | :--- |
| **`device offline` / `protocol fault` / `closed`** | 无线信号瞬时抖动、手机进入深度 Doze 或 ADB 长连接断开 | `_run_device_cmd` 自动捕获瞬时断连，执行 `adb disconnect → adb connect`（最多重试 3 次），失败后自动查 `mDNS` 尝试捕获新端口 | 若重试仍失败，在手机「无线调试」页面确认最新端口号，执行 `--mode doctor --wireless-only --serial <IP:新端口>` 刷新缓存 |
| **无线调试端口变化** | 手机重启、切换 Wi-Fi 或重新开关「无线调试」后，Android 会重新分配高位随机端口 | 先尝试 `mDNS` 自动发现；未开启 mDNS 广播时抛出明确 `WirelessConnectionError` 提示排查步骤 | 在手机「无线调试」主页面看新端口，传一次 `--serial <IP:新端口>` 即可刷新本地缓存 |
| **`unauthorized` 未授权** | 未完成首次配对，或手机侧撤销了 USB/无线调试授权 | 直接抛出 `WirelessConnectionError` 阻断，不盲目重试 | 在手机确认授权弹窗，或重新执行 `--mode pair` 配对 |
| **手机熄屏 / 锁屏** | 脱离电脑 USB 供电后手机自动息屏锁屏 | `full` / `clip-editor` 模式执行前调用 `ensure_screen_awake()`：熄屏自动发 `KEYCODE_WAKEUP(224)` 唤醒；若检测到锁屏立即抛出 `ScreenLockedError` 快速失败，防止误点击锁屏界面 | 解锁手机，并接电源开启开发者选项「充电时保持唤醒」 |
| **`INJECT_EVENTS` / 点击无反应** | 小米手机未开启「USB 调试（安全设置）」 | `input swipe` 返回非零退出码并中止 | 在开发者选项中开启「USB 调试（安全设置）」 |
| **时钟偏差 `ClockDriftError`** | 手机与电脑系统时间相差超过 180s，导致久一坊签名校验失败报「服务器打瞌睡」 | 启动前强制对比 `date +%s`，超阈值立即阻断 | 手机开启「自动设置日期和时间」 |
| **`--wireless-only` 拒绝 USB** | 电脑插着 USB 线但无线调试未连通 | 拒绝静默回退到 USB，确保测试的确实是纯无线链路 | 检查手机无线调试开关与当前 IP:端口 |

---

## 四、无线调试验证方式（Acceptance & Verification）

### 1. 零点击全链路健康体检（`--mode doctor`，推荐每次脱离 USB 后先跑）
```bash
# 首次指定 adb 与无线端点（成功后会自动写入本地缓存 output/collector_debug/adb_wireless.json）
python scripts/jiuyifang_collector.py --mode doctor --wireless-only \
  --adb "<path_to_adb.exe>" \
  --serial 192.168.1.100:<无线调试端口>

# 后续免参直接体检（自动复用缓存的 adb 路径与无线端点）
python scripts/jiuyifang_collector.py --mode doctor --wireless-only
```
**通过标准**：返回退出码 `0` 且 JSON 中 `overall_ok: true`，同时满足：
- `is_wireless: true` 且 `transport_type: "wireless_tls"`；
- `miui_adb_input_enabled: true`（小米 MIUI/HyperOS 上自动校验 `persist.security.adbinput=1`，确保允许无线模拟触控）；
- `battery.usb_powered: false`（验证确实已脱离电脑 USB 供电/数据线）；
- `power_lock.awake: true` 且 `power_lock.locked: false`；
- `clock_drift_sec <= 180`；
- `wireless_screencap_pull` 为 `PASS`（实测无线截屏 + `adb pull` 成功）；
- `weixin_storage_readable` 为 `PASS`（可访问 `/sdcard/Pictures/WeiXin`）。

### 2. 零点击页面状态与 OCR 联调验证（`--mode inspect`）
```bash
python scripts/jiuyifang_collector.py --mode inspect --wireless-only
```
**通过标准**：输出当前页面识别状态（`WORKBENCH` / `CLIP_EDITOR` / `LIVE_LIST` 等）及 OCR 文本箱数 `box_count > 0`。

### 3. 拔线真机全流程采集验收（`--mode full`）
拔掉连接电脑的 USB 数据线（可接普通电源充电器），手机打开微信或停在桌面，运行：
```bash
python scripts/jiuyifang_collector.py --mode full --wireless-only --product-index 0 --segments all
```
**通过标准**：全程无 USB 连接下自动完成拉起微信 → 久一坊工作台 → 加橱窗/复制链接 → 主号直播剪辑 → 分段导出下载 → 无线 `adb pull` → `ffprobe` 校验 → 抓取商品主图并生成 `job_spec.json`。

### 4. 离线单元测试回归
```bash
python -u tests/test_jiuyifang_collector.py
```
覆盖传输类型识别、TLS 优先级、`--wireless-only` 拒绝 USB、mDNS/本地缓存回退、瞬时 `device offline` 自动重连、配对参数校验与锁屏熔断。
