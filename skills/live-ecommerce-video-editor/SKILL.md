---
name: live-ecommerce-video-editor
description: Autonomously direct and produce short e-commerce product videos from livestream footage and verified product specs using evidence-based SKU matching, visual Contact Sheets, coherent narrative selection, precise timestamp cuts, FFmpeg rendering, seam review Critic Loop, and strict technical/editorial QC; use when directed by task handoff.
---

# Live E-Commerce Video Editor — V3.7 Agent-First Visual Director Skill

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

## Universal V3.7 Agent-First Execution Pipeline

### 0. Phase A: Pre-Flight Ledger Check & Wireless Phone Material Intake (When Pulling from Phone)
1. **Check Historical Excel Ledger** (deduplicate daily product choices):
   ```bash
   python -m src.cli log-excel --list
   ```
2. **Verify Wireless ADB Health** (zero-tap check; supports Android 11+ wireless TLS without USB cable):
   ```bash
   python scripts/jiuyifang_collector.py --mode doctor --wireless-only
   ```
3. **Collect In-Stock Showcase-Verified Product Footage & Link** (main-account first, flexible segments, in-editor SKU sync, dual-SHA-256 verified post-copy phone cleanup):
   ```bash
   python scripts/jiuyifang_collector.py --mode full --wireless-only \
     --product-index 0 --account-policy main_first --segments auto \
     --output-root "workspace/YYYY-MM-DD/01_raw" --clean-phone
   ```
   - **Pre-Edit In-Stock & Showcase Gate (Mandatory)**: Workbench collection automatically activates BOTH **`有素材`** AND **`有库存`** filters, and synchronizes the exact target SKU inside `直播剪辑` via `搜索商品` (`[SKU-SYNC]`) so off-shelf or 1st-slot livestream SKUs never cause SKU drift. Before investing render time, confirm the SKU is in stock and linkable in cloned Douyin (`我的橱窗` / `选品车` or added via Jiuyifang mini-program).
   - Supports `--account-tab "<标签名>"` and `--livestream-index <N>` when the Agent chooses another account or extra livestream session.
   - **Strict SHA-256 Verified Cleanup Gate**: `--clean-phone` (and batch `--mode cleanup-phone --apply-cleanup`) removes `/sdcard/Pictures/WeiXin/<file>.mp4` **only after** verifying a readable `ffprobe`-valid local MP4, exact byte count equality, non-symlink path, and matching current phone/local SHA-256 (with zero auto-retry on destructive delete). Any mismatch or device check failure preserves the phone file. Standalone `--mode cleanup-phone` defaults to read-only preview (`--dry-run`):
     ```bash
     python scripts/jiuyifang_collector.py --mode cleanup-phone --wireless-only --dry-run
     python scripts/jiuyifang_collector.py --mode cleanup-phone --wireless-only --apply-cleanup
     ```
4. **Optional Link-Only Intake** (when user already has local raw MP4s + Douyin product link):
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
  - `analysis/director_brief.md` (with Section 0 auto-injected from `contracts/competitor_playbooks.yaml`)
  - `analysis/storyboards/sheet_01.jpg ...` (4×4 annotated Contact Sheets)
  - `analysis/storyboards/cover_sheet.jpg` (all cover candidates side-by-side)

### 3. Visual Directorial Decision & Mandatory ASR Subtitle Audit (V3.6)
- **Read** `<work_dir>/analysis/director_brief.md` (including Section 0 competitor benchmarks & matched style preset: `trust_proof_three_stage` vs `high_energy_styling_fastcut`).
- **Visually inspect** `analysis/storyboards/cover_sheet.jpg` and `sheet_*.jpg` via `read_file`:
  - Confirm **every selected clip genuinely shows the hero SKU** (for coats/outerwear, NEVER open or pad with innerwear-only or another coat color/style that belongs to `OTHER_SKU`!).
  - Benchmark against `contracts/competitor_playbooks.yaml` (e.g., `唐小木 7713430032533693297`):
    - **Opening 0–10s**: Immediate clear wearing/styling visual hook + 2–5 clean angle/outfit switches (lead shot ≤4s).
    - **Fabric/craft 3-shot proof**: Macro texture close-up → full-body fit/silhouette → hand-touch/collar/cuff detail.
    - **Speech continuity & sentence completeness**: Pick coherent contiguous spoken paragraphs (contiguous same-source clips merge seamlessly via `merge_contiguous: true`); NEVER end a compiled clip on a dangling connector (`但是`/`因为`/`所以`/`并且`/`而且`) or mid-sentence cut-off; NEVER include live-stream filler (`我们就过了`/`把那个外套拿下`/`换下一个`).
    - **Restrained packaging**: Hide redundant side stickers (`"sticker_text": ""`) on visually rich or crowded shots; set a clean, non-truncated `hook_card_override` with face-safe `y` (`[150, 430]`).
- **Optional Competitor Learning** (whenever the user shares a new Douyin link or local reference clip):
  ```bash
  python scripts/learn_competitor_video.py --url "<douyin_share_text_or_url>" --persist-playbook
  ```
  Then visually inspect its `storyboard.jpg` and `cover_analysis.jpg` via `read_file` before updating `contracts/competitor_playbooks.yaml`.
- **Mandatory ASR Subtitle Proofreading Tool (`audit-subtitles`)**:
  ```bash
  python -m src.cli audit-subtitles --run "<work_dir>" --proposal "<work_dir>/decisions/sequence_proposal.json" --strict
  ```
  - Inspect EVERY selected clip's exact ASR text. Fix ALL homophone typos (e.g. `泪里→内里`, `多天的→冬天的`, `毛帽外套→毛毛外套`, `奥毛→澳毛`, `中工→重工`, `体花→提花`) via `subtitle_replacements` (`{"错词": "正词"}`) — **never alter facts or invent claims**. Drop any garbled/unintelligible or filler clips instead of rendering gibberish.
- Save `<work_dir>/decisions/sequence_proposal.json` (v3.4):
```json
{
  "schema_version": "3.4",
  "run_id": "<run_id>",
  "candidate_pool_hash": "<candidate_pool_hash>",
  "proposal_id": "director_cut_v1",
  "agent_name": "external-agent",
  "playback_speed": 1.15,
  "merge_contiguous": true,
  "merge_contiguous_max_gap_sec": 1.2,
  "ordered_candidate_ids": ["c_src_01_001", "c_src_01_002", "c_src_01_005"],
  "chosen_cover_id": "cand_01_live01",
  "style": "balanced",
  "hook_card_override": {"text": "舒芙蕾秋冬保暖立领外套", "y": 155},
  "cta_override": {"text": "戳左下角小黄车看上身搭配"},
  "subtitle_replacements": {"泪里": "内里", "多天的": "冬天的"},
  "clip_overrides": {
    "c_src_01_005": {"cut_adjust_end_ms": 200, "zoom": 1.28, "sticker_text": "绵羊毛面料"}
  },
  "decision_reasons": ["开场直接实穿主推外套且句末完整", "已完成全量ASR字幕错字校对"]
}
```
> **Gray-Zone Override Rule**: `visual_overrides` is ONLY permitted for `UNCERTAIN` candidates after visually inspecting real frames in `work_dir`. Overriding `OTHER_SKU` is permanently hard-blocked.

### 4. Phase `validate-plan`: Constraint, Subtitle & Completeness Gateway Pre-check
```bash
python -m src.cli validate-plan --run "<work_dir>" --proposal "<work_dir>/decisions/sequence_proposal.json"
```
- Audits `candidate_pool_hash`, source allowlist, `visual_overrides`, `cut_adjust_ms` (±500ms), factual sticker claims, **unproofread ASR typos & off-product fillers (BLOCK)**, dangling sentence endings, playback speed (`1.15x`), duration bounds (`45–65s`), and cover framing gate.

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

### 9. Phase `schedule-publish`: Cloned Douyin (`User 999`) Next-Day Staggered Scheduled Publishing (V3.7)
When daily production targets **next-day scheduled publishing** (default 3 videos/day in MIUI Dual App cloned Douyin `--user 999` at non-top-of-hour Beijing slots **`11:45`**, **`17:35`**, **`20:20`**):
1. **Plan next-day slots** (verifies Douyin's `>= +2h` and `<= 14d` window):
   ```bash
   python scripts/douyin_scheduled_publisher.py --plan-slots 3
   ```
2. **Push delivered video & 3:4 cover to phone** (Android 13 MediaStore `scan_file` immediate refresh):
   ```bash
   python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --user 999 \
     --action push-media --video "<03_publish/...mp4>" --cover "<03_publish/..._cover.jpg>" --tag <SKU>
   ```
3. **Configure Post in Cloned Douyin (`--user 999`)**:
   - Launch cloned Douyin (`--action launch`), select the pushed `.mp4`, and apply the custom `3:4` cover (`编辑封面 → + 相册 → 保存`, visually verify zero crop).
   - **Exact SKU Small-Yellow-Cart Anchor (Fail-Closed)**: Open `添加标签 → 商品 → 我的橱窗 / 选品车`, match the exact SKU via `find_exact_sku_node_in_xml` (strict boundary matching — **NEVER attach a different/approximate SKU**; if unavailable, abort or save to drafts and report).
   - **Douyin Native `AI 润色` + 4–5 Hot `#话题`**: Enter a factual seed title + `>= 10`-character seed description (so `AI 润色` activates), tap `AI 润色`, append 4–5 high-heat relevant `#话题` (e.g., `#秋冬穿搭`, category tags), and audit via `audit_publish_copy_compliance` + visual screenshot check (zero price digits, zero prohibited superlatives, zero IME typos).
4. **Lock Staggered Schedule Time & Submit**:
   - Open `高级设置 → 定时发布` and dial the wheel via RapidOCR triple-row feedback loop:
     ```bash
     python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> \
       --action dial-picker --schedule-date tomorrow --schedule-time <11:45|17:35|20:20> \
       --out-png <sku>_scheduled_ready.png
     ```
   - **Visually verify** the confirmation screenshot (`read_file`) shows the custom 3:4 cover, compliant copy + hashtags, exact SKU anchor, and bottom-right **`定时发布`** button before tapping submit.
5. **Post-Upload Verification & Isolated Batch Phone Cleanup**:
   - Record the unique `batch_id` returned by each `push-media` call. After confirming that video has finished uploading to cloned Douyin, clean **only** its staged video and cover (never `rm -rf` the folder):
     ```bash
     python scripts/douyin_scheduled_publisher.py --serial <LAN_IP:PORT> --action cleanup-media --batch-id <BATCH_ID>
     ```
   - Capture the `我 → 作品` profile screenshot confirming all scheduled videos show `定时发布中`.

---

## Mandatory Safeguards

1. **AI Agent Directs Everything**: Never bypass visual Contact Sheet review, ASR proofreading, or source evaluation with a blind script.
2. **Strict AND for Delivery**: Never mark `DELIVERED` or copy to `03_publish/` if either Technical QC or Editorial QC fails or is skipped.
3. **Clear Product Storytelling**: Every clip must clearly present the hero product with complete spoken sentences and proofread subtitles.
4. **No Fabricated Facts**: Never invent prices, certifications, fabric compositions, or selling points.
5. **Read-Only Raw Assets & Verified Phone Cleanup**: Never overwrite local `01_raw/` raw videos; only delete temporary MP4s from the phone AFTER atomic pull + `ffprobe` + size verification succeed.
6. **Douyin 3:4 Cover & Zero Black-Screen Gate**: Vertical video is `9:16` (`1080×1920`); Douyin vertical `cover.jpg` MUST be `3:4` (`1080×1440`) from a sharp, real, on-SKU frame (`std >= 14.0`, `mean >= 22.0`).
