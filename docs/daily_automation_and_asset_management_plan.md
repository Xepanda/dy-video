# 每日 AI Agent 主导生产流程、按日资产目录与定时发布规范 (V3.7)

> **核心原则**：**由 AI Agent 主导全部业务决策与导演执行**（阅读文档/规则/台账 → 选品并核验有库存/可挂橱窗 → 评估账号与下载素材 → 视觉看图选镜与叙事拼接 → ASR 字幕校对 → 审片与双层 QC → 清理手机临时文件 → 追加 Excel 台账 → 分身抖音次日错峰定时发布）；仓库内所有 Python 脚本均严格定位为**被 Agent 调用的原子化工具**，绝不用纯脚本盲跑取代 Agent 视觉与内容判断。

---

## 一、统一按日期四级资产目录（与 Git 代码库彻底隔离）

`workspace/` 已加入 `.gitignore`，所有日常生产素材、中间产物、发布成片与 Excel 台账均沉淀在此，确保你每天只需打开当日 `03_publish/` 直接取视频与 3:4 封面发布：

```text
workspace/                                  # 统一本地数据根（.gitignore 隔离，绝不污染 Git）
├── daily_production_ledger.xlsx            # ★ 每日产品与产出视频 Excel 自动追加台账 ★
└── YYYY-MM-DD/                             # 按自然日归档的当日工作包
    ├── 01_raw/                             # 【原始素材层】只读留档，采集后绝不修改
    │   └── <SKU>/
    │       ├── *.mp4                       # 无线拉回并经 ffprobe + SHA-256 校验的讲解切片
    │       ├── product_ref/                # 抖音商品高清参考主图
    │       ├── product_meta.json           # 来源账号(主号/其他)、商品链接、手机清理记录
    │       └── job_spec.json               # 任务契约
    ├── 02_work/                            # 【中间产物层】ASR / Contact Sheets / QC 日志
    │   └── <SKU>/
    │       ├── job_spec.json               # 指向 01_raw/<SKU>/ 绝对路径的工作副本
    │       ├── work/<run_id>/              # 单次剪辑运行区（素材充足时可派生多个 run_id 产多条视频）
    │       └── output/<run_id>/            # 渲染与双层 QC 产物
    ├── 03_publish/                         # 【唯一交付取件区】★ 用户只需打开此目录取封面+视频发布 ★
    │   ├── YYYY-MM-DD_<SKU>_<商品名>_v1.mp4
    │   ├── YYYY-MM-DD_<SKU>_<商品名>_v1_cover.jpg         # 抖音 3:4 (1080×1440) 高定竖版封面
    │   ├── YYYY-MM-DD_<SKU>_<商品名>_v1_copywriting.md    # 零价格/零极限词可直接复制文案
    │   └── ...                                            # 素材充足时同款可追加 _v2 不同角度/节奏版本
    └── 04_logs/                            # 【运维审计层】无线体检与采集现场截图
        └── collector_debug/
```

---

## 二、AI Agent 端到端标准作业流程（工具调用地图）

| 阶段 | AI Agent 自主判断职责 | 调用的原子化工具命令 |
| :---: | :--- | :--- |
| **1. 每日选品去重** | 读取历史台账，决定今日要做的未处理商品与目标条数 | `python -m src.cli log-excel --list` |
| **2. 手机无线体检** | 确认手机无线连接、电量、未锁屏、MIUI 触控权限与时钟正常 | `python scripts/jiuyifang_collector.py --mode doctor --wireless-only` |
| **3. 在售核验、灵活采集与清理** | 工作台同步开启 **`有素材` + `有库存`** 筛选并在剪辑页自动对齐精确 SKU（`[SKU-SYNC]`）；**主号优先**，主号不足时评估其他账号；剪辑前核验商品在分身抖音橱窗在售可挂车；拷贝并通过本地 `ffprobe` + 精确字节数 + 双端 SHA-256 核验后自动清理手机微信临时 MP4（任何核验失败或哈希不匹配自动保留原文件；独立 `cleanup-phone` 默认只预览，实际执行需 `--apply-cleanup`） | `python scripts/jiuyifang_collector.py --mode full --wireless-only --product-index <N> --account-policy main_first --segments auto --output-root "workspace/YYYY-MM-DD/01_raw" --clean-phone`<br>（独立清理预览/执行：`--mode cleanup-phone --wireless-only --dry-run` / `--apply-cleanup`） |
| **4. 预处理与多模态分析** | 生成候选池、3 点抽帧 Contact Sheets、封面候选拼图与注入竞品规则的 `director_brief.md` | `python -m src.cli prepare --spec ...`<br>`python -m src.cli analyze --run <work_dir>` |
| **5. 导演看图选片与字幕校对** | `read_file` 审看 `cover_sheet.jpg` 与 `sheet_*.jpg`；严选本品完整语段（拒内搭充外套、拒过场废话、拒断句）；运行字幕审计并填好 `subtitle_replacements` | `python -m src.cli audit-subtitles --run <work_dir> --proposal <proposal.json> --strict`<br>`python -m src.cli validate-plan --run <work_dir> --proposal <proposal.json>` |
| **6. 渲染、审片与双层 QC** | 渲染成片与 3:4 封面 → `read_file` 复核 `cover.jpg`、`seams_review.jpg`、`overlay_review.jpg` → 运行技术 QC（含成片 ASR 复检）+ 内容 QC（含 `SubtitleProofreadGate`） | `python -m src.cli render --run <work_dir>`<br>`python -m src.cli inspect-render --run <work_dir>`<br>`python -m src.cli qc --run <work_dir>` |
| **7. 交付归档与 Excel 登记** | 仅双层 QC 全绿后签署 `deliver`，拷贝至 `03_publish/`，并自动追加写入 `workspace/daily_production_ledger.xlsx`；素材充足时可对同款换角度/钩子派生第 2 条视频 | `python -m src.cli deliver --run <work_dir>`<br>`python -m src.cli log-excel --run <work_dir> --publish-video ... --publish-cover ...` |
| **8. 分身抖音次日错峰定时发布** | 每日产出的 3 条成品自动推送至手机中转相册并在**分身抖音（`--user 999`）**排入**次日**三档非整点错峰定时发布：**`11:45` / `17:35` / `20:20`**（北京时间）；严格设置 3:4 封面、精确同 SKU 小黄车锚点（禁错挂）、触发原生 **`AI 润色`**（正文种子 ≥ 10 字激活）+ 4–5 个高热相关 `#话题` 并合规复核；确认本次上传完成后，按 `push-media` 返回的 `batch_id` 仅清理该次中转文件 并截屏核验 `定时发布中` 队列 | `python scripts/douyin_scheduled_publisher.py --plan-slots 3`<br>`python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --user 999 --action push-media --video ... --cover ... --tag <SKU>`<br>`python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --action dial-picker --schedule-date tomorrow --schedule-time <11:45\|17:35\|20:20> --out-png ...`<br>`python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --action cleanup-media --batch-id <BATCH_ID>` |
