---
name: live-ecommerce-video-editor
description: Autonomously direct and produce short e-commerce product videos from livestream footage and verified product specs using evidence-based SKU matching, visual Contact Sheets, coherent narrative selection, precise timestamp cuts, FFmpeg rendering, seam review Critic Loop, and strict technical/editorial QC; use when directed by task handoff.
---

# Live E-Commerce Video Editor — V3.9 Agent-First Visual Director Skill

## Core Architecture Principle: AI Agent Leads, Scripts Are Atomic Tools

You are the **sole multimodal video directing Agent** (AGY / Codex / Claude Code). **Never hand over product selection, source evaluation, clip selection, subtitle proofreading, or quality judgment to a blind deterministic autopilot script.**

Every script and CLI command in this repository is strictly an **atomic tool that you inspect and invoke**:
1. Before acting, read repository constraints (`contracts/constraints.yaml`, `contracts/competitor_playbooks.yaml`, `contracts/asr_typo_rules.yaml`), historical production ledger (`python -m src.cli log-excel --list`), and product metadata.
2. **Every editorial decision serves one overarching goal: clearly, accurately, and coherently introducing the hero product** — zero off-product/innerwear-only padding, zero cut-off mid-sentence speech, zero unproofread ASR typos, zero price/violation leaks, and a crisp `3:4` (`1080×1440`) real-person cover.
3. **Flexible Material Sourcing (Main Account First, Multi-Account & Multi-Video Capable)**:
   - Prefer `主号` livestream clips first (`--account-policy main_first`), because host voice, lighting, and brand fit are highest quality;
   - When `主号` has no sessions or insufficient usable footage, inspect/evaluate other account tabs (`全部` / `矩阵号` / `其他账号`) — visually verify via Contact Sheets whether the host is actually wearing and clearly presenting the exact hero SKU before using them;
   - Select multiple segments flexibly (`--segments auto` for fast 2–6 min clips, or explicit `--segments 1,3,4` / multiple sessions);
   - When a product has abundant distinct high-quality footage (e.g. multiple styling angles or >10 min of clean `SAME_SKU` speech), you may produce **multiple distinct videos** for that SKU under separate `run_id`s (e.g. `_v1` styling fast-cut + `_v2` fabric/fit deep proof), logging each output in the Excel ledger.

---

## Universal V3.9 Agent-First Execution Pipeline

### 0. Phase A: Pre-Flight Quota/Queue Check, Ledger Dedup & Wireless Phone Intake (When Pulling from Phone)
1. **Check Daily Quota & Carry-Over Queue FIRST** (V3.9 / V4.1 — 0-second local quota precheck prevents running 7-minute selection/cover flows when today's cart-video quota is full):
   ```bash
   python scripts/douyin_scheduled_publisher.py --action precheck-quota --daily-quota 2 --schedule-date today
   python scripts/douyin_scheduled_publisher.py --action queue-plan --daily-quota 2
   ```
   - `precheck-quota` exits with code `3` (`QUOTA_EXCEEDED`) immediately when `publish_queue.json` already has `daily_quota` `SCHEDULED` entries for the target date.
   - Inspect `carryover_assigned` vs `new_production_needed`: always schedule verified carry-over videos in `workspace/publish_queue.json` first, and only collect/produce `new_production_needed` fresh SKUs!
2. **Check Historical Excel Ledger** (deduplicate daily product choices):
   ```bash
   python -m src.cli log-excel --list
   ```
3. **Verify Wireless ADB Health** (zero-tap check; supports Android 11+ wireless TLS without USB cable):
   ```bash
   python scripts/jiuyifang_collector.py --mode doctor --wireless-only
   ```
4. **Collect In-Stock Showcase-Verified Product Footage & Link** (main-account first, flexible segments, Fail-Closed in-editor SKU sync, automatic `≥120MB` official direct-link PC download, dual-SHA-256 verified post-copy phone cleanup):
   ```bash
   python scripts/jiuyifang_collector.py --mode full --wireless-only \
     --product-index 0 --account-policy main_first --segments auto \
     --download-mode auto --output-root "workspace/YYYY-MM-DD/01_raw" --clean-phone
   ```
   - **Pre-Edit In-Stock & Fail-Closed `[SKU-SYNC]` Gate (V3.9 Mandatory)**: Workbench collection automatically activates BOTH **`有素材`** AND **`有库存`** filters. If the workbench card truncates the SKU, `[SKU-SYNC]` pre-fetches the full SKU from `product_url` (with core product-title verification fallback) and switches to the exact SKU inside `直播剪辑` via `搜索商品` — if switching fails, it aborts Fail-Closed (`SkuSyncMismatchError`) rather than silently downloading an off-SKU video.
   - **Auto Direct-Link Bypass for Large Files (`≥120MB`)**: With `--download-mode auto` (default), clips `≥120MB` or encountering WeChat album save timeout automatically tap Jiuyifang's official `复制链接` and stream directly to PC (`ffprobe` + atomic `.part`), leaving zero temporary bytes on the phone.
   - Supports `--account-tab "<标签名>"` and `--livestream-index <N>` when the Agent chooses another account or extra livestream session.
   - **Strict SHA-256 Verified Cleanup Gate**: `--clean-phone` (and batch `--mode cleanup-phone --apply-cleanup`) removes `/sdcard/Pictures/WeiXin/<file>.mp4` **only after** verifying a readable `ffprobe`-valid local MP4, exact byte count equality, non-symlink path, and matching current phone/local SHA-256 (with zero auto-retry on destructive delete). Any mismatch or device check failure preserves the phone file. Standalone `--mode cleanup-phone` defaults to read-only preview (`--dry-run`):
     ```bash
     python scripts/jiuyifang_collector.py --mode cleanup-phone --wireless-only --dry-run
     python scripts/jiuyifang_collector.py --mode cleanup-phone --wireless-only --apply-cleanup
     ```
5. **Optional Link-Only Intake** (when user already has local raw MP4s + Douyin product link):
   ```bash
   python -m src.cli fetch-product --url "<douyin_product_url>" --project "<project_root>" --spec-out "<job_spec.json>"
   ```

### 1. Phase `prepare`: Workspace, Asset Allowlist & Category Profile
```bash
python -m src.cli prepare --spec "<path_to_job_spec.json>"
```
- Registers explicit source videos into `input_manifest.json` with SHA-256 hashes (keeps `01_raw/` / `素材/` strictly read-only).
- Generates isolated `work/<run_id>/` and `output/<run_id>/`.

### 2. Phase `analyze`: Deterministic Extraction, Hybrid Vision & Visual Digest
```bash
python -m src.cli analyze --run "<work_dir>"
```
- Runs Faster-Whisper ASR, pause/scene cut detection, 3-point frame extraction, cover candidate extraction, and `HybridGarmentVisionBackend`.
- Freezes `analysis/candidates.json` (`candidate_pool_hash`) and builds:
  - `analysis/director_brief.md` (with Section 0 auto-injected from `contracts/competitor_playbooks.yaml`, explicit `valid_cover_ids` vs rejected covers, and `LOW_ON_TOPIC_COVERAGE` early-exit alert when deduplicated on-SKU speech `<38s`)
  - `analysis/storyboards/sheet_01.jpg ...` (4×4 annotated Contact Sheets)
  - `analysis/storyboards/cover_sheet.jpg` (all cover candidates side-by-side with green `[PASS]` / red `[FAIL]` gate badges — **only select green `[PASS]` cover IDs!**)

### 3. Visual Directorial Decision & Mandatory ASR Subtitle Audit (V3.8)
- **Read** `<work_dir>/analysis/director_brief.md` (including Section 0 competitor benchmarks & auto-matched style preset: `lcut_atmosphere_highlight`, `live_hardcut_multicolor_proof`, `trust_proof_three_stage`, or `high_energy_styling_fastcut`).
- **Visually inspect** `analysis/storyboards/cover_sheet.jpg` and `sheet_*.jpg` via `read_file`:
  - Confirm **every selected clip genuinely shows the hero SKU** (for coats/outerwear, NEVER open or pad with innerwear-only or another coat color/style that belongs to `OTHER_SKU`!).
  - Apply the **V3.8 Cross-Sample Benchmark Common Laws** (`contracts/competitor_playbooks.yaml`, validated across `7699436565046793081`, `7697145630490305189`, and `7713430032533693297`):
    - **Zero-filler high speech density & 100% hard cuts**: Target ≥93% speech density, 100% physical hard cuts (zero dissolves, zero Boom SFX), sentence-boundary alignment (±0.15s) or intentional ≤30% L-Cut B-roll switches.
    - **Opening 0–10s gold window**: Open with a counter-intuitive contrast or direct slimming/pain-point hook (lead shot ≤4s) and 3–5 angle/color/styling cuts within the first 10s.
    - **Dumbbell breathing rhythm (NEVER uniform flat slices)**: Fast cuts (1.5–3s) at opening → **deliberately preserve 1–2 long deep-proof shots (6–14s)** in the middle for 360° fit/shoulder proof or customer-concern reassurance → pick up energy at the closing.
    - **Subtractive packaging (`packaging_mode: "clean_highlight"`)**: Suppress heavy dark top bars and noisy square auto-stickers so the hero garment stays visually pristine; place single-line subtitles at `MarginV=420` (`y≈78%`, lower-chest/waist sweet spot) with **at most 1 golden-yellow highlight word per line** (`max_highlights_per_line: 1`); when verified host height/weight/size info exists in the raw footage or spec, optionally attach a subtle left-margin `model_size_badge` (NEVER fabricate measurements).
    - **Decision-pushing 5s closing**: Close on real host sizing guidance (`S/M/L` weight ranges), skin-tone/body-type reassurance (`黄黑皮/小个子闭眼入`), color recommendation, or fabric scarcity instead of generic hard-sell shouting.
    - **Speech continuity & sentence completeness**: Pick coherent contiguous spoken paragraphs (contiguous same-source clips merge seamlessly via `merge_contiguous: true`); NEVER end a compiled clip on a dangling connector (`但是`/`因为`/`所以`/`并且`/`而且`) or mid-sentence cut-off; NEVER include live-stream filler (`我们就过了`/`把那个外套拿下`/`换下一个`).
- **Optional Competitor Learning** (whenever the user shares a new Douyin link or local reference clip):
  ```bash
  python scripts/learn_competitor_video.py --url "<douyin_share_text_or_url>" --persist-playbook
  ```
  Then visually inspect its `storyboard.jpg` and `cover_analysis.jpg` via `read_file` before updating `contracts/competitor_playbooks.yaml`.
- **Mandatory ASR Subtitle Proofreading Tool (`audit-subtitles`)**:
  ```bash
  python -m src.cli audit-subtitles --run "<work_dir>" --proposal "<work_dir>/decisions/sequence_proposal.json" --strict
  ```
  - Inspect EVERY selected clip's exact ASR text. Fix ALL homophone typos (e.g. `泪里→内里`, `多天的→冬天的`, `毛帽外套→毛毛外套`, `奥毛→澳毛`, `中工→重工`, `体花→提花`, `羽绒发→羽绒服`, `险泡→显胖`, `必演入→闭眼入`, `真某→真毛`) via `subtitle_replacements` (`{"错词": "正词"}`) — **never alter facts or invent claims**. Drop any garbled/unintelligible or filler clips instead of rendering gibberish.
- Save `<work_dir>/decisions/sequence_proposal.json` (v3.8):
```json
{
  "schema_version": "3.8",
  "run_id": "<run_id>",
  "candidate_pool_hash": "<candidate_pool_hash>",
  "proposal_id": "director_cut_v1",
  "agent_name": "external-agent",
  "packaging_mode": "clean_highlight",
  "subtitle_margin_v": 420,
  "max_highlights_per_line": 1,
  "playback_speed": 1.15,
  "merge_contiguous": true,
  "merge_contiguous_max_gap_sec": 1.2,
  "ordered_candidate_ids": ["c_src_01_001", "c_src_01_002", "c_src_01_005"],
  "chosen_cover_id": "cand_01_live01",
  "style": "balanced",
  "hook_card_override": {"enabled": true, "text": "冬至一字口袋大衣显瘦实穿", "y": 155},
  "cta_override": {"enabled": false},
  "highlight_keywords_override": ["绵羊毛", "显瘦", "保暖", "不掉毛", "闭眼入"],
  "subtitle_replacements": {"泪里": "内里", "多天的": "冬天的"},
  "clip_overrides": {
    "c_src_01_005": {"cut_adjust_end_ms": 200, "zoom": 1.28}
  },
  "decision_reasons": ["开场反差钩子+哑铃式长短镜呼吸节奏", "采用V3.8 clean_highlight减法包装与全量ASR校对"]
}
```
> **Gray-Zone Override Rule**: `visual_overrides` is ONLY permitted for `UNCERTAIN` candidates after visually inspecting real frames in `work_dir`. Overriding `OTHER_SKU` is permanently hard-blocked.

### 4. Phase `validate-plan`: Constraint, Subtitle & Completeness Gateway Pre-check
```bash
python -m src.cli validate-plan --run "<work_dir>" --proposal "<work_dir>/decisions/sequence_proposal.json"
```
- Audits `candidate_pool_hash`, source allowlist, `visual_overrides`, `cut_adjust_ms` (±500ms), factual sticker/replacement claims (do NOT write literal `100%` in `subtitle_replacements` unless verified in spec — use `全羊毛/纯羊毛`), **unproofread ASR typos & off-product fillers (BLOCK)**, dangling sentence endings, playback speed (`1.15x`), duration bounds (`45–65s`), cover framing gate, **shift-left `fabric_ratio ≤ 25%` (BLOCK before FFmpeg render)**, and **`PacingBreathingGate` preview (WARN before render)**.

### 5. Phase `render`: Physical Assembly
```bash
python -m src.cli render --run "<work_dir>"
```
- Renders `9:16` `1080×1920 @ 60FPS` `output/<run_id>/final.mp4` (default `1.15x` speed, contiguous speech merging + `25ms` micro-afade), **`3:4` `1080×1440` Douyin vertical `cover.jpg`**, `copywriting.md`, and `render_manifest.json`.

### 6. Phase `inspect-render`: Visual Critic Loop (Seam + Finished-Frame Reflection)
```bash
python -m src.cli inspect-render --run "<work_dir>"
```
- **MANDATORY visual check via `read_file`** on `output/<run_id>/cover.jpg`, `output/<run_id>/seams_review.jpg`, and `output/<run_id>/overlay_review.jpg`:
  - Verify zero off-product/innerwear-only frames, zero face-colliding Hook Card/stickers, zero subtitle typos, and smooth seam transitions. If any defect appears, refine `sequence_proposal.json` and re-run `validate-plan -> render`.

### 7. Phase `qc`: Dual Quality Audit Gate (Technical + Continuity + Editorial + Final ASR)
```bash
python -m src.cli qc --run "<work_dir>"
```
- Runs engineering Technical QC (`technical_qc.json`, including `overlay_face_safety`, `cover` 3:4 & non-blank check, and **Final ASR speech verification V1–V5**), `ContinuityAuditor` (`continuity_review.json`), and Editorial QC (`editorial_qc.json`, including `ProductIdentityGate`, `SellingPointEvidenceGate`, **`SubtitleProofreadGate`**, **`LanguageIntegrityGate`**, and `SeamContinuityGate`).

### 8. Phase `deliver` & `log-excel`: Immutable Sign-off & Daily Excel Ledger Append
```bash
python -m src.cli deliver --run "<work_dir>"
python -m src.cli log-excel --run "<work_dir>" \
  --publish-video "<workspace/YYYY-MM-DD/03_publish/...mp4>" \
  --publish-cover "<workspace/YYYY-MM-DD/03_publish/..._cover.jpg>" \
  --notes "已完成Contact Sheet审片与ASR字幕校对"
```
- `deliver` requires Technical QC PASS AND Editorial QC PASS AND intact SHA-256 hash chain.
- Copy verified `final.mp4`, `cover.jpg`, and `copywriting.md` into `workspace/YYYY-MM-DD/03_publish/` so the user only picks publish-ready files from one flat folder.
- Append the delivered record into `workspace/daily_production_ledger.xlsx` via `log-excel`.

### 9. Phase `schedule-publish`: Cloned Douyin (`User 999`) Next-Day Staggered Scheduled Publishing (V3.9 / V4.1)
When daily production targets **next-day scheduled publishing** in MIUI Dual App cloned Douyin (`--user 999`):
- **Respect Daily Cart-Video Quota & Zero-Second Precheck**: Before pushing media or launching Douyin, run `--action precheck-quota --daily-quota <2|3>` (exits `3` if already full in `publish_queue.json`) and `--action queue-plan --daily-quota <2|3>` (for 2/day quota accounts, default slots are **`11:45`** + **`20:20`** Beijing time; for 3/day accounts, **`11:45`**, **`17:35`**, **`20:20`**).
- **Auto-Resolved Wireless ADB & Fast-Read/Slow-Hand Anti-Risk Discipline (V4.1)**:
  - `--serial` and `--adb` are optional when `ADB_WIRELESS_TARGET`, `D:\tmp\dy-video-state\adb_wireless.json`, or `output/collector_debug/adb_wireless.json` is populated (`resolve_default_wireless_serial` + `_default_adb_candidates`).
  - Default `--backend auto` uses `uiautomator2` long-connection + persistent RapidOCR for fast screen reading (`<1s`) while enforcing **human-paced random intervals (`1.2–2.2s`), ±4–7px tap/swipe coordinate jitter, and `slow_type=True` chunked Chinese input**; `publish-assist` always calls `stop_uiautomator()` in `finally` on exit.
  - **NEVER use Windows PowerShell `adb exec-out screencap -p > out.png`** (PowerShell writes UTF-16LE and corrupts PNGs) — always use `--action screencap --out-png <path>` or `--action dump-xml --out-xml <path>`.
1. **Single-Process Front-Stage State Machine (`publish-assist`, V4.1 Preferred)**:
   ```bash
   python scripts/douyin_scheduled_publisher.py --backend auto --user 999 \
     --action publish-assist --video "<03_publish/...mp4>" --cover "<03_publish/..._cover.jpg>" \
     --tag <SKU> --sku-id <SKU> --short-title "<合规短标题>" \
     --publish-mode tomorrow --schedule-time <11:45|17:35|20:20> --hashtag-count 4 \
     --out-png workspace/YYYY-MM-DD/04_logs/douyin_schedule/<sku>_scheduled_ready.png
   ```
   - Automatically runs `precheck-quota` → `push-media` → `launch` → `navigate_to_publish_page` (`拍摄 → 相册 → 视频 → 首片 → 下一步`) → `apply_custom_cover_from_album` (`编辑封面 → 相册 → 保存`) → `open_product_tag_and_check_quota` (`添加标签 → 商品 → 限额检测`) → exact in-stock SKU matching (auto-switching `我的橱窗 / 专属高佣`, failing closed on `NO_IN_STOCK_SKU` / `AMBIGUOUS_SKU` / `QUOTA_EXCEEDED`) → `set-short-title` slow input → `append-hashtags` + `verify-copy` → `open-and-dial-picker`, outputting `step_timings_ms` and a final confirmation screenshot (**NEVER clicks final `发作品`/`发布`**). Pass `--no-auto-navigate` to disable front-stage auto-navigation or `--ignore-local-quota` to bypass local queue precheck.
2. **Atomic Sub-Actions (Manual / Stepwise Fallback)**:
   - **Plan quota & carry-over slots**: `--action queue-plan --daily-quota 2`
   - **Push delivered video & 3:4 cover**: `--action push-media --video <mp4> --cover <jpg> --tag <SKU>`
   - **Zero-Typo Short Title (`set-short-title` / `ai-short-title`)**: Use `--action set-short-title --short-title "<合规短标题>"` for compliance-audited `slow_type=True` direct input (zero AI wait), or `--action ai-short-title` to invoke Douyin's built-in `AI小应帮写标题`.
   - **Pre-Publish Copy & Hashtag Audit (`append-hashtags` + `verify-copy`)**: Use `--action append-hashtags --hashtag-count 4` (`KEYCODE_MOVE_END (123)` + `KEYCODE_BACK (4)`), then `--action verify-copy --min-hashtags 4` to verify zero price/extreme-word violations and sufficient `#话题` count before scheduling.
   - **Lock Staggered Schedule Time & Submit**: `--action open-and-dial-picker --schedule-date tomorrow --schedule-time <11:45|17:35|20:20> --out-png <path>`. **Visually verify** the confirmation screenshot (`read_file`) shows the custom 3:4 cover, compliant copy + hashtags, exact SKU anchor, and bottom-right **`定时发布`** button before manual/final submit. If the video came from `publish_queue.json`, run `--action queue-mark-scheduled --sku-id <SKU> --scheduled-datetime "<YYYY-MM-DD HH:MM>"`; if `QUOTA_EXCEEDED` is hit, defer via `--action queue-defer`.
3. **Post-Upload Verification & Isolated Batch Phone Cleanup**:
   - Record the unique `batch_id` returned by `push-media` / `publish-assist`. After confirming that video has finished uploading to cloned Douyin, clean **only** its staged video and cover (never `rm -rf` the folder):
     ```bash
     python scripts/douyin_scheduled_publisher.py --action cleanup-media --batch-id <BATCH_ID>
     ```
   - Capture the `我 → 作品` profile screenshot via `--action screencap` confirming all scheduled videos show `定时发布中`.

---

## Mandatory Safeguards

1. **AI Agent Directs Everything**: Never bypass visual Contact Sheet review, ASR proofreading, or source evaluation with a blind script.
2. **Strict AND for Delivery**: Never mark `DELIVERED` or copy to `03_publish/` if either Technical QC or Editorial QC fails or is skipped.
3. **Clear Product Storytelling**: Every clip must clearly present the hero product with complete spoken sentences and proofread subtitles.
4. **No Fabricated Facts**: Never invent prices, certifications, fabric compositions, or selling points.
5. **Read-Only Raw Assets & Verified Phone Cleanup**: Never overwrite local `01_raw/` raw videos; only delete temporary MP4s from the phone AFTER atomic pull + `ffprobe` + size verification succeed.
6. **Douyin 3:4 Cover & Zero Black-Screen Gate**: Vertical video is `9:16` (`1080×1920`); Douyin vertical `cover.jpg` MUST be `3:4` (`1080×1440`) from a sharp, real, on-SKU frame (`std >= 14.0`, `mean >= 22.0`).

---

## V4.3 抖音官方教学与防压流品控补充规范

> 本节为**增量追加**（V4.3），不删除、不改写上方任何既有章节；与既有条款冲突时，以本节的**防压流/防封号硬门禁**为准。

### 1. 30 秒官方三段式公式

| 段落 | 时长 | 目标 | 硬性要求 |
| --- | --- | --- | --- |
| 钩子（Hook） | 0–3s | 止滑 | 第 0 帧即正片；首句直给上身效果或痛点；零寒暄、零空镜、零黑场 |
| 论证（Proof） | 3–22s | 建立信任 | 版型 / 面料 / 上身效果三选二为主线；中段允许一个核心论证长镜（≤14.5s） |
| 决策收口（Close） | 22–30s | 转化 | 尺码 / 颜色怎么选、适合什么身材；引导评论区提问而非站外跳转 |

### 2. 黄金前 3 秒钩子与 L-cut / 气口压缩规范

- **黄金前 3 秒**：0–3s 内至少 2 个切点（钩子区 2–5 切/10s），句长中位 1.2–3.0s。
- **L-cut 先行**：下一句的音频可提前 0.1–0.3s 切入画面，消除句间冷场；不得让画面先于语音空跑超过 0.3s。
- **气口压缩**：句间气口 > 0.35s 一律压缩到 ≤ 0.2s；`cut_on_speech_pause` 仍要求切点落在 ASR 句末（容差 0.45s）。
- **首帧铁律**：`fade_effect.fade_in_sec` 必须为 `0.0`；任何片头淡入/黑场/白场都属阻断项。

### 3. 抖音左下角小黄车合规转化钩子（严禁站外引流）

- 合规转化**只能**通过抖音站内组件完成：左下角小黄车、评论区置顶答疑、主页橱窗。
- **严禁**任何站外导流表述：微信 / 小程序 / 加V / 加微 / 二维码 / 扫码 / 私信领福利 / 外部链接。
- **严禁**官方明令禁止的利益诱导与服务承诺：加急发货 / 送运费险 / 7天无理由 / 返现 / 好评返 / 免费送 / 内部价。
- 置顶评论只用**纯尺码 / 身高体重 / 颜色挑选**类提问拉升评论率（见 `scripts/douyin_scheduled_publisher.py` 的 `generate_pinned_comment`，内置违禁词断言）。
- 久一坊小程序仅供**内部选品与素材采集**，绝不可出现在成片口播、字幕、标题、封面或评论区。

### 4. 官方 5 大高频违规红线

1. **站外导流**：任何引导离开抖音平台的话术与画面元素。
2. **虚假宣传 / 货不对板**：口播、字幕、封面与商品实际属性不一致（含材质、季节、尺码）。
3. **价格与极限词**：成片字幕与发布文案零价格；禁用「最」「第一」「顶级」「绝对」「100%」等绝对化用语（法定纺织品成分标注除外）。
4. **低质画面**：首帧黑屏、封面黑屏/白边/纯色占位、明显糊脸与运动模糊。
5. **诱导互动与利益承诺**：以返现/红包/送福利换取点赞评论关注；承诺发货时效与售后政策。

### 5. 首帧黑屏 / 封面白边熔断铁律

- **片头黑屏硬门禁**（`contracts/constraints.yaml` → `video.opening_black_screen`）：
  在 `0.0 / 0.05 / 0.15 / 0.30 / 0.50 / 1.0 / 2.0 / 3.0` 秒采样，任一采样帧出现
  `mean_luma < 28.0` **或** `dark_ratio > 0.70` **或** `p95_luma < 50.0` 即 **BLOCK**。
  渲染阶段出口同样复测：命中即强制 `fade_effect.fade_in_sec = 0.0` 自动重渲染 1 次；
  **复测仍失败则直接阻断交付**（宁可延迟，也不放行黑屏残次品）。
- **封面白边硬门禁**（`contracts/constraints.yaml` → `cover.white_border`）：
  全封面左右 5% 边缘条带与每张商品贴图卡片内部左右 8% 条带的近白占比
  （`luma > 238` 且 `sat < 20`）超出阈值即 **BLOCK**（贴图卡片 ≥ 0.65；全图柱状白边 ≥ 0.90）。
  久一坊 `1000×1000` 商品图自带的预烤白柱边必须在贴图前用
  `ProductImageAdapter.trim_uniform_sidebars` 精准裁除（保留 ≥ 45% 宽高，防误伤白底主体）。
- **自然帧封面**（`cover_style: clean_natural`）底部极简标题距底留白 **≥ 180px**，
  避让抖音主页网格左下角播放数角标（如 `▷ 419`）。
