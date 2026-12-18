# dy-live-ecommerce-editor (抖音带货直播切片 AI 视觉导演剪辑系统 V3.9)

一套以 **AI Agent 主导决策与执行、脚本严格作为原子工具** 为核心理念的**抖音带货短视频 AI 视觉导演剪辑系统与高定封面工具链**。
聚焦女装直播切片带货，将多段数小时直播素材提炼为 **45~65 秒（默认 `1.15x` 干脆节奏 + 同源连续口播无缝合并）** 黄金高转化成片，同步输出 **抖音 `3:4` 标准竖版高定封面（`1080×1440`，零黑屏门禁）**，并配套完整防篡改哈希链、视觉联系表审片、成片接缝与图层回看 Critic Loop、安卓真机防风控素材采集器及双层质量硬门禁。

---

## 核心架构：Agent-First 视觉导演总控 + 确定性媒体工具链（ADR-001 & ADR-002）

* **Windows EXE（无 Agent 依赖配置器）**：只负责点选素材、配置商品事实与保存 `job_spec.json` + `AGENT_TASK.md`，不隐式启动任何 Agent 或渲染进程。
* **外部多模态 Agent（AGY / Codex / Claude Code = 剪辑总导演）**：阅读压缩后的 `director_brief.md`，直接看 **4×4 分镜联系表（Contact Sheets）** 与 **封面对比拼板（`cover_sheet.jpg`）** 用“眼睛”选片、微调切点/特效/贴纸、审阅灰区片段，并在渲染后通过 `inspect-render` 视觉回看接缝拼图（`seams_review.jpg`）进行局部自修复。
* **通用确定性 CLI（`python -m src.cli` = 媒体计算与防篡改硬门禁）**：执行 64 位源素材 SHA-256 白名单登记、ASR 与相对凹陷气口检测、顺序 3 点（25%/50%/75%）抽帧、Pose 躯干 ROI + 轻量 ONNX（自动降级 ROI HSV）混合视觉打分、FFmpeg 60FPS 物理音画锁合与双层 QC 门禁签署。

> 架构决策与升级文档：
> - [ADR-001: Agent-First 控制权架构](docs/superpowers/plans/2026-11-21-adr-001-agent-first-architecture.md)
> - [ADR-002: V3.3/V3.4 视觉导演、混合视觉感知与灰区放权](docs/superpowers/plans/2026-11-24-adr-002-visual-director-and-hybrid-perception.md)
> - [V3.3/V3.4 架构升级总方案](docs/dy-video-v3.3-v3.4-architecture-upgrade-plan.md) · [可执行任务卡](docs/dy-video-v3.3-v3.4-task-cards.md)

---

## V3.9 视觉导演全流程（Universal CLI Pipeline）

### 0. 素材采集、商品链接一键抓取与任务配置（Windows EXE / CLI / 安卓真机采集器）
1. 运行根目录 `启动任务配置器.exe`（或 `SpecCreator.exe`）：
   - **① 项目工作区**：选择已有项目（支持 `raw/`、`素材/`、`materials/`、`input/`）或新建项目；
   - **② 素材与商品链接**：直接粘贴抖音/抖店商品链接，点击 **「⚡ 一键解析商品」** 自动抓取商品名称、品牌、款号、品类、事实卖点与高清主图（下载至 `<project_root>/product_ref/`，彻底省去手动填写“商品与标签”步骤；需要微调时可展开折叠区）；勾选原始直播视频；
   - **③ 剪辑与风格**：确认时长、节奏（默认 `1.15x` 倍速，可选 `1.0 / 1.1 / 1.15 / 1.2`）、字幕与封面策略卡片；
   - **④ 生成任务与交付**：点击 **「📋 生成任务并交给 Agent」**，一键复制任务指令交给本地多模态 Agent（AGY / Codex / Claude Code）。
2. 或直接通过 CLI 一键从链接生成 `job_spec.json`：
```bash
python -m src.cli fetch-product --url "<抖音商品链接>" --project "<项目目录>" --spec-out "<job_spec.json输出路径>"
```
3. **安卓真机「久一坊」无线调试防风控素材采集器**（支持 Android 11+ 原生 TLS 无线调试、免插 USB 线、自动重连与锁屏防护、RapidOCR 视觉定位 + 拟人触控 + 强制停顿 + 时钟校验 + 风控即时熔断；完整指南见 [ADB 无线调试配置与验收规范](docs/adb_wireless_debugging_guide.md)）：
```bash
# 首次配对（仅需一次，之后手机全程脱离 USB 线）
python scripts/jiuyifang_collector.py --mode pair --pair-addr 192.168.1.100:<配对端口> --pair-code <6位配对码> --serial 192.168.1.100:<调试端口>
# 零点击无线全链路健康体检（强制纯无线，自动缓存 adb 路径与端点）
python scripts/jiuyifang_collector.py --mode doctor --wireless-only
# 检查当前屏幕与 OCR（零点击）
python scripts/jiuyifang_collector.py --mode inspect --wireless-only
# 从工作台完整采集指定商品（主号优先、Fail-Closed [SKU-SYNC] 防串品、≥120MB 自动切换官方复制直链 PC 拉取、加 --clean-phone 双端 SHA-256 核验清理手机临时 MP4）
python scripts/jiuyifang_collector.py --mode full --wireless-only --product-index 0 --account-policy main_first --segments auto --download-mode auto --clean-phone
# 独立清理模式默认只读预览（需显式 --apply-cleanup 才删除双端 SHA-256 核验通过的微信临时 MP4）
python scripts/jiuyifang_collector.py --mode cleanup-phone --wireless-only --dry-run
python scripts/jiuyifang_collector.py --mode cleanup-phone --wireless-only --apply-cleanup
```
4. **竞品视频一键学习与规则沉淀**（支持抖音分享口令/短链无水印下载 + 官方封面抓取 + R1–R10 节奏/切点/包装/封面拆解 + 联系表生成 + 自动沉淀至 `contracts/competitor_playbooks.yaml` 并注入后续 `director_brief.md`；完整调研与差距分析报告见 [竞品视频学习指南](docs/competitor_video_learning_guide.md)）：
```bash
# 直接粘贴抖音分享口令/链接下载拆解并沉淀规则
python scripts/learn_competitor_video.py --url "<抖音分享口令或链接>" --persist-playbook
# 或分析本地已有竞品切片视频
python scripts/learn_competitor_video.py --video "<本地视频.mp4>" --persist-playbook
```
5. **每日产出 Excel 台账自动追加与查重**（`workspace/daily_production_ledger.xlsx`，支持同款素材充足时产出多条视频分条记录）：
```bash
# 每日选品前查询历史已做 SKU
python -m src.cli log-excel --list
# 双层 QC 通过并 deliver 后追加记录到 Excel
python -m src.cli log-excel --run "<work_dir>" --publish-video "<发布视频.mp4>" --publish-cover "<封面_3x4.jpg>"
```
6. **分身抖音（User 999）次日错峰定时发布原子工具（V3.9）**（支持无线 ADB 自动重连保活、账号每日挂车配额与跨日结转队列 `publish_queue.json`、限额弹窗 Fail-Closed 检测、Android 13 MediaStore 即时刷新、精确 SKU 小黄车防错挂、`AI小应帮写标题` 零拼音错字、`KEYCODE_MOVE_END` 尾插 `#话题`、`open-and-dial-picker` 防惯性漏触闭环拨轮及发布后按 `batch_id` 隔离清理）：
```bash
# 每日任务前先查跨日结转队列与当日可用挂车额度（2条配额自动分配 11:45 + 20:20 黄金双峰）
python scripts/douyin_scheduled_publisher.py --action queue-plan --daily-quota 2
# 推送成片与 3:4 封面至手机中转相册并即时刷新
python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --user 999 --action push-media --video "<03_publish/...mp4>" --cover "<03_publish/..._cover.jpg>" --tag <SKU>
# 高级设置滑到底后自动等待惯性停稳 → 点开定时发布 → 校验滚轮并闭环拨轮（--out-png 支持带目录路径自动建父目录）
python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --action open-and-dial-picker --schedule-date tomorrow --schedule-time 20:20 --out-png workspace/YYYY-MM-DD/04_logs/ready.png
# 上传完成并确认后，仅清理本次 push-media 返回的 batch_id 对应文件
python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --action cleanup-media --batch-id <BATCH_ID>
```
> 仅读取公开商品/作品基础信息 / 执行纯外部拟人触控，绝不绕过登录墙或验证码；遇到风控拦截会立即熔断并明确上报 `BLOCKED`。
> AI Agent 主导的每日生产流程与按日目录规范见 [每日 Agent 生产流程与资产目录规范](docs/daily_automation_and_asset_management_plan.md)。

### V4.6 选品配对与模板发布前检查

评分时用人工核验的资格证据生成 `scored_pool.json`；库存与授权素材必须有可追溯证据，不能根据试穿视频推断。证据文件示例：

```json
{"items":{"SKU123":{"in_stock":true,"stock_evidence_ref":"库存页/核验记录","authorized_material":true,"authorization_evidence_ref":"授权单号","reviewer":"复核人","verified_at":"2026-12-18T09:00:00+08:00"}}}
```

```bash
python -m src.tools.jiuyifang_product_scorer --candidates candidates.json --eligibility-evidence eligibility.json --out scored_pool.json
python scripts/douyin_scheduled_publisher.py --action queue-plan --daily-quota 2 --scored-pool scored_pool.json
```

`queue-plan` 仅从评分结果中推荐、在库、授权且有有效价格的候选按当日高低档配对；旧任务没有评分池时仍可查配额和结转，但不会产生新制商品指派。发布前通过 `--spec-path job_spec.json --plan-path plan.json` 将模板声明带到发布门禁；计划可含 `editorial_template`，任务规格在 `options.editorial_template` 声明。省略模板的旧任务按 `legacy_45_65` 检查 45–65 秒；`b0807_original_segmented_15_25` 仅接受 15–25 秒。示例：

```bash
python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --user 999 --action publish-assist --video "<03_publish/video.mp4>" --cover "<03_publish/cover.jpg>" --sku-id <SKU> --spec-path "<job_spec.json>" --plan-path "<plan.json>"
```

### 1. 初始化环境与资产白名单（`prepare`）
```bash
python -m src.cli prepare --spec "<path_to_job_spec.json>"
```
- 登记显式确认的源视频与 64 位完整 SHA-256 到 `input_manifest.json`，自动隔离历史成片；
- 加载品类档案（默认 `contracts/profiles/womenswear.yaml`），冻结 `spec_snapshot.json` 与 `spec_fingerprint`。

### 2. 多模态分析、顺序 3 点抽帧与视觉导演简报（`analyze`）
```bash
python -m src.cli analyze --run "<work_dir>"
```
- 执行镜头边界检测、相对凹陷语音气口检测、ASR 分句对齐、单次打开源视频顺序 3 点（25%/50%/75%）批抽；
- 运行混合视觉引擎（Pose 躯干 ROI + 参考图去白底 + 轻量 ONNX 语义向量，无权重时显式降级为 ROI HSV + 3 点段内漂移检测）；
- 冻结全量 `analysis/candidates.json`（`candidate_pool_hash`）并自动生成：
  - `analysis/director_brief.md`（去重压缩为 Top 40–60 精选 + 最多 12 条灰区待复核候选）；
  - `analysis/storyboards/sheet_01.jpg ...`（4×4 高清分镜联系表）；
  - `analysis/storyboards/cover_sheet.jpg`（全部封面候选同屏对比板）。

### 3. 外部多模态 Agent 视觉审片与编排提案（v3.8）
- 阅读 `director_brief.md`（第零章自动注入 `contracts/competitor_playbooks.yaml` 的双标杆共同底层法则与匹配预设），用多模态看图查看 `cover_sheet.jpg` 与 `sheet_*.jpg`；
- 按需钻取单条候选前后句上下文与 3 点原帧：
  ```bash
  python -m src.cli inspect-candidate --run "<work_dir>" --ids "c_src_01_001,c_src_01_009"
  ```
- 编写并保存 `<work_dir>/decisions/sequence_proposal.json`，并调用强制 ASR 字幕校对与口播完整性审计工具（拦截高置信度错别字、过场废话与句末悬空连词）：
  ```bash
  python -m src.cli audit-subtitles --run "<work_dir>" --proposal "<work_dir>/decisions/sequence_proposal.json" --strict
  ```
- 提案支持 V3.8 **减法视觉包装** `packaging_mode`（`clean_highlight` / `live_minimal` / `standard`）：默认推荐 `clean_highlight` 关闭深色大顶栏与满屏自动方贴纸、字幕抬至胸腰下方安全区 `subtitle_margin_v: 420` 且每句限 1 个核心词亮黄高亮（`max_highlights_per_line: 1`），支持经核实真实身材数据时的极简左侧 `model_size_badge` 尺码锚点；同时支持 `clip_overrides` 微调 `cut_adjust_start_ms/end_ms`、`zoom`、`effect`、`sticker_text`，`hook_card_override`/`cta_override`（均支持 `enabled` 开关），受审计的 `subtitle_replacements` 同音错字精校与 `highlight_keywords_override`，以及针对灰区 `UNCERTAIN` 带真实帧引用的 `visual_overrides`；`OTHER_SKU` 永不放权。
- 内容层 QC 新增 `PacingBreathingGate`（审计「前快—中慢核心长镜—尾段决策推手收口」哑铃式呼吸节奏）。

### 4. 提案审计与计划冻结（`validate-plan`）
```bash
python -m src.cli validate-plan --run "<work_dir>" --proposal "<work_dir>/decisions/sequence_proposal.json"
```
- 校验候选池/打分/证据哈希防篡改、源白名单、同源防重叠、硬时长上限、切点微调边界（±500ms 且禁止倒切吞字）、贴纸防造假、以及 `visual_overrides` 证据路径与留痕；
- 可选启用 `violation_mitigation_mode: "auto_three_channel"` 自动生成 `violation_handling.json`；
- 编译冻结 `validated_plan.json` 与 `plan_audit.json`（含 `validated_plan_hash`）。

### 5. 物理音画锁合渲染（`render`）
```bash
python -m src.cli render --run "<work_dir>"
```
- 核验计划哈希与磁盘源视频完整 SHA-256，原子输出：
  - **`9:16` 1080×1920 60FPS `output/<run_id>/final.mp4`**：默认 `1.15x` 倍速（视频 `setpts` + 音频 `atempo` + 字幕/贴纸全同步），自动合并同源相邻连续口播并施加 `25ms` 音频微淡化，成片总时长严格锁定 `45–65s`；
  - **`3:4` 1080×1440 抖音标准竖版 `output/<run_id>/cover.jpg`**：匹配抖音创作者平台/主页竖封面比例（零上下裁切），兼容浅景深直播间主体 ROI 清晰度与零黑屏兜底；
  - `copywriting.md` 与不可变 `render_manifest.json`。

### 6. 成片接缝视觉回看 Critic Loop（`inspect-render`）
```bash
python -m src.cli inspect-render --run "<work_dir>"
```
- 抽取成片全部 N-1 个接缝 `[t-0.25s, t, t+0.25s]` 三帧对照拼图 `output/<run_id>/seams_review.jpg`，以及每段成片中点帧（含首秒 Hook 卡、贴纸、字幕、结尾 CTA）四列总览拼图 `output/<run_id>/overlay_review.jpg`，并运行 `ContinuityAuditor` + `CutOptimizer` 输出局部微调建议（只读不改文件）。

### 7. 双层质量门禁审计（`qc`）
```bash
python -m src.cli qc --run "<work_dir>"
```
- 工程技术 QC（`technical_qc.json`：时长/分辨率/60FPS/−14 LUFS 响度/黑帧/零价格/压脸安全/成片 ASR 复检/封面 `3:4 1080×1440` 尺寸与零黑屏底图校验）+ 接缝连续性审计（`continuity_review.json`）+ 内容 Editorial QC（`editorial_qc.json`，含 `SeamContinuityGate`）。

### 8. 正式不可变交付签署（`deliver`）
```bash
python -m src.cli deliver --run "<work_dir>"
```
- 强制校验 `proposal_hash -> validated_plan_hash -> render_manifest -> video_sha256 -> dual_qc (AND) -> delivery_manifest` 完整哈希链与 `agent_visual_overrides` 溯源，签发不可变 `delivery_manifest.json` 并更新 `output/latest.json`。

---

## 目录结构

```text
dy-live-ecommerce-editor/
├── .agents/skills/live-ecommerce-video-editor/SKILL.md  # 外部 Agent V3.6 视觉导演技能规范
├── contracts/
│   ├── constraints.yaml               # 量化约束唯一事实源（v1.8：含 3:4 封面/1.15x 倍速/vision_v33 阈值）
│   ├── competitor_playbooks.yaml      # 竞品视频学习规则与风格预设（自动注入 director_brief.md）
│   ├── asr_typo_rules.yaml            # 直播女装 ASR 同音错字、过场废话与句末悬空连词规则库
│   ├── features.yaml                  # 统一功能开关（v2：speech_rate 默认 1.15x）
│   ├── profiles/womenswear.yaml       # 女装品类档案（数据驱动词表/ROI策略/配额）
│   └── schemas/                       # job_spec / sequence_proposals_v33 等 JSON Schema
├── docs/                              # ADR-001/002、无线调试规范、竞品学习指南、Agent 日更资产规范等
├── scripts/                           # 回归测试入口、EXE 打包、久一坊无线 ADB 采集器、竞品学习脚本
├── src/
│   ├── cli.py                         # V3.6 统一阶段 CLI 入口（含 audit-subtitles / log-excel）
│   ├── runtime/
│   │   ├── stages/                    # prepare / analyze / inspect / validate_plan / render / qc_deliver / status / security
│   │   └── stage_services.py          # 向后兼容门面
│   ├── core/
│   │   ├── vision/                    # Pose 躯干 ROI + ONNX 视觉编码器 + ROI HSV 降级
│   │   ├── director_digest.py         # Director Brief（含竞品规则注入）+ 4×4 Contact Sheets + Cover Sheet
│   │   ├── category_profile.py        # 品类档案插件加载器
│   │   ├── frame_provider.py          # 顺序 3 点批抽 + 500ms 桶去重
│   │   ├── sku_tracker.py / candidate_ranker.py / plan_compiler.py / video_assembler.py
│   ├── graphics/                      # 3:4 品牌封面渲染 / ASS 字幕 / 动态贴片
│   ├── qc/                            # qc_auditor / editorial_qc（含 SubtitleProofreadGate）/ continuity_qc
│   └── tools/                         # 底层确定性原子工具集（含竞品下载/拆解、ASR字幕审计、Excel台账、价格/违规/人脸/OCR）
└── tests/                             # 47 套自动化回归测试（python -u scripts/run_regression.py --quick）
```

---

## 回归测试

```bash
python -u scripts/run_regression.py --quick
```

---

## 附录：底层确定性原子工具速查

| 能力 | 模块入口 | 核心职责 |
| :--- | :--- | :--- |
| **封面候选与构图** | `src/tools/extract_cover_candidates.py` | 抖音 `3:4`（`1080×1440`）构图、主体 ROI 清晰度、零黑屏三级兜底、OCR 背景纯净度 |
| **真机素材采集器** | `scripts/jiuyifang_collector.py` | 安卓 Wi-Fi/USB ADB + RapidOCR 视觉定位 + 拟人触控 + 熔断保护 + 自动产出 `job_spec.json` |
| **衣着躯干匹配** | `src/tools/detect_garment_match.py` | MediaPipe Pose 躯干 ROI 裁切 + 商品图去白底前景掩码 |
| **价格与违规三通道** | `src/tools/detect_price.py` · `detect_violation.py` · `apply_violation_handling.py` | 中文数字价格拦截、抖音极限词检测与字幕/语音/OCR 三通道处置 |
| **气口与切片风格** | `src/tools/detect_speech_pauses.py` · `extract_shot_features.py` · `slicing_rules.py` · `cut_style_rules.py` | 相对凹陷气口、全身景别/视角多样性、R1–R10 剪辑风格量化 |
| **成片 ASR 与压脸安全** | `src/tools/verify_final_video_asr.py` · `check_overlay_face_safety.py` | 成片原声二次转写复核、贴纸/Hook 卡防压脸几何检查 |
| **时间线双向桥接** | `src/tools/chatcut_bridge.py` | `plan.json` ↔ OpenChatCut 多轨时间线双向导出/回注 |

### V4.7 选购讲解的发布文案

Agent 在 prepare 前把审核后的标题和正文写入 job_spec.json 的 options.editorial_brief.title 与 caption。各占一行，话题放在正文。另填 audience、opening_action、detail_evidence、decision。热点需附 trend_tag 和 trend_source。decision_28_40 的 validate-plan 将两行原文冻结进计划哈希。render 在 final.mp4 同目录生成 copywriting.md，第一行标题，第二行正文。QC、deliver 和手机预检均会复核文件。归档和推送须保留同目录关系，传入对应 --spec-path 与 --plan-path。发布页分栏逐项填写，单栏用换行连接，禁止再自动改写。助手只对可读且匹配的页面进入终审，仍需终审确认。改文案须从新任务重新签署。

### 单作品后台快照复核（离线导入）

`import_douyin_exports.py` 在兼容旧 `videos` 字段的同时，为每个作品保留 `snapshot_observations`，分别记录创作者中心与电商罗盘来源及观察时长；相同作品 ID 可以重复导入不同快照。缺失值保持 `null`，显式零保持 `0`，未列出的来源不作为零值。诊断报告仅提示推荐来源稀少/缺失和小样本，不据低播放推断处罚或算法原因，也不自动调整 A/B 策略。跨作品比较须使用相同观察窗及品类；缺少基线时明示缺失，报告提供 24/72 小时复核提示。
