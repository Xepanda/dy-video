# 竞品视频学习能力建设：GitHub 方案调研、实测拆解与工作流沉淀

> **版本**：V3.5（2026-11-30）
> **配套工具**：`src/tools/competitor_downloader.py` · `src/tools/competitor_analyzer.py` · `scripts/learn_competitor_video.py`
> **规则沉淀载体**：`contracts/competitor_playbooks.yaml`（自动注入每次剪辑任务的 `analysis/director_brief.md`）

---

## 一、GitHub 开源方案调研与选型结论

围绕「抖音分享口令/短链下载 + 视频风格/节奏/切片/封面自动拆解 + 规则沉淀至剪辑工作流」三个子问题，调研了 GitHub 上主流开源方案：

### 1.1 抖音视频链接下载方案对比

| GitHub 项目 / 方案 | 核心机制 | 优点 | 局限 / 维护成本 | 本仓库定位 |
| :--- | :--- | :--- | :--- | :--- |
| **`Evil0ctal/Douyin_TikTok_Download_API`** | FastAPI 异步 REST API + Docker + MCP | 生态成熟、支持抖音/TikTok 无水印解析、返回完整元数据 | 需独立部署常驻服务或容器 | **可选外挂源**（已支持 `--api-url` 参数无缝对接） |
| **`JoeanAmier/TikTokDownloader` / `F2`** | `curl_cffi` + CLI / Web API | 支持主页批量下载、画质选择全 | 高画质接口常需定期更新浏览器 Cookie | 适合后续批量抓全主页时参考 |
| **`yt-dlp/yt-dlp`** | 通用多平台音视频下载 CLI | 覆盖 B站/YouTube/TikTok 等几乎全部视频站 | 抖音直链解析对 Cookie 敏感 | **可选兜底源**（已支持 `--use-yt-dlp`） |
| **Playwright 公开桌面页拦截（本仓库主方案）** | 跟踪 `v.douyin.com` 短链得 `aweme_id` → 本地 Edge/Chrome 打开 `douyin.com/video/<id>` → 拦截 `aweme/v1/web/aweme/detail/` | **零额外部署、零 Cookie 维护、复用仓库现有 Playwright 栈**；同步拿到无水印 H.264 视频、官方封面图与公开互动数据；遇风控立即报 `BLOCKED` 绝不绕过 | 依赖本机已安装 Edge/Chrome/Chromium | **默认主下载器**（已落地并实测跑通） |

### 1.2 视频拆解与节奏/封面分析方案对比

| GitHub 项目 / 工具 | 核心能力 | 优点 | 局限 | 借鉴落点 |
| :--- | :--- | :--- | :--- | :--- |
| **`Breakthrough/PySceneDetect`** | OpenCV 帧内容/自适应镜头边界检测 | 轻量、无深度学习权重 | 对渐变/高动态走动需调阈值 | 结合本仓库双判据（帧差倍数 + 单帧 `Δα`）实现无额外依赖的高精度硬切/叠化检测 |
| **`soCzech/TransNetV2`** | 3D CNN 深度镜头切点与转场识别 | 复杂转场（闪白/叠化）识别率高 | 引入 PyTorch/TF 重权重 | 本仓库已用 `α(t)` 线性混合残差法实测区分硬切/叠化，后续可作为可选后端 |
| **`JuneYaooo/rea-video` (`VIDEO.md`)** | 逐镜逆向拆解、切点/节奏/字幕结构化输出 | `VIDEO.md` 结构清晰、适合复刻 | 偏通用短片，无电商漏斗指标 | 借鉴其逐镜结构化报告模板，产出 `competitor_report.md` |
| **`Rimagination/dy-note`** | 抖音转录 + 钩子模式提取 + Agent Skill 资产化 | 直接对接 AI 剪辑 Agent | 偏文本口播拆解，缺镜头视觉层 | 借鉴其规则资产化理念，落地 `contracts/competitor_playbooks.yaml` + `director_brief.md` 自动注入 |
| **`Everless321/dYm`** | 无水印下载 + FFmpeg 关键帧 + 多模态视觉分析 | 结合视觉看图突破纯指标盲区 | 依赖外部付费 Vision API | 复用本仓库 **Contact Sheet (`storyboard.jpg` + `cover_analysis.jpg`)** 交给外部多模态 Agent 零 API 费审片 |

---

## 二、真实竞品样本实测拆解（唐小木【爆款穿搭】）

> **测试输入**：`6.48 复制打开抖音，看看【唐小木【爆款穿搭】的作品】木木宠粉福利，人手一件，绝美重工蕾丝打底衫毛衣，氛... https://v.douyin.com/roSaRzujxkc/ WMJ:/ u@F.Ul 07/27 :4pm`
> **自动解析作品 ID**：`7713430032533693297`
> **实测命令**：`python scripts/learn_competitor_video.py --url "<分享口令>" --persist-playbook`

### 2.1 量化实测指标总览

| 维度 | 实测数据 | 关键解读 |
| :--- | :--- | :--- |
| **基础规格** | `720×1280` (9:16) · `59.1s` · `30 fps` · `1118.7 kbps` | 标准 60s 黄金带货时长 |
| **镜头与硬切 (R7)** | `28` 镜 / `27` 切点 · **硬切 25 / 短叠化 2 (硬切占比 93%)** | 绝大多数为干脆物理硬切，仅片尾 `52.8s`/`57.0s` 两处 ~0.1s 短过渡 |
| **切片节奏 (R10)** | 均长 `2.11s` · 区间 `0.73s ~ 5.83s` · 前 10s **5 个切点** | 典型**高频快切型**（大量 <3s 快切 + 3~6s 核心讲解） |
| **语音与咬合 (R1/R5)** | 语音占比 **100%** · 语速 `464 字/分` · 句长中位 `1.06s`（收紧比 `0.66`）· **25/27 切点紧贴 ASR 句末（中位偏移 `0.08s`）** + 2 处 L-Cut（7%） | 彻底剪净换气冷场与直播废话，信息密度极高 |
| **画面包装 (`style`)** | **`subtitle_only`（顶栏 0% / 侧边贴纸 0% / 底部单行字幕 100%）** | 零冗余贴纸遮挡，仅底部安全区单行白字+核心词黄字高亮 |
| **音频质感 (R8)** | 响度 `-7.7 LUFS` · LRA `2.6` · 低中频比 `-12.2 dB` · 含轻配乐衬底 · **Boom 窄带比无合成轰鸣** | 高响度 + 轻氛围配乐，无低频 Boom 干扰人声 |
| **封面特征 (`cover`)** | 官方封面直接取第 0 秒 `9:16` 首帧；无独立海报大字（`poster_texts=[]`），仅底端露出第 0 秒视频烧录字幕 1 行 | **优势**：主体饱满不遮挡；**短板**：9:16 首帧在主页 3:4 槽位会被裁切，且微张嘴/手部略糊 |

### 2.2 多模态视觉联系表（`storyboard.jpg`）深度洞察

结合对全部 28 个分镜中点帧的人眼/多模态视觉复核，该竞品呈现 4 个极具复用价值的剪辑结构亮点：

1. **开场 0~10s「先给高潮再细讲」前置叠穿快闪**：
   - `#1` (0.0–3.6s) 强情绪承诺钩子 → `#2–#4` (3.6–7.2s) 白色蕾丝打底衫单穿快切 → **`#5–#6` (7.2–10.2s) 立刻切入酒红色大衣叠穿效果**！不把高颜值穿搭憋到片尾，前 10 秒就让观众看到「单穿 + 搭大衣」双重视觉价值。
2. **中段 21~34s 教科书级「工艺实证三连击」**：
   - `#13–#14` (21.9–26.5s)：直接将蕾丝袖口/提花纹理怼近镜头做**满屏微距面料特写**；
   - `#15` (26.5–28.4s)：瞬间拉远至**全身站姿**展示弹性与整体比例；
   - `#16` (28.4–34.2s，全片最长 5.83s)：切回中近景，**主播手摸领口与袖口**实证「不扎肉、不勒脖子」。
3. **中后段 42~59s 多场景一衣多穿连续轰炸**：
   - 依次快速切换浅蓝牛仔裤单穿 (`#21`) → 双手扶肩线展示正肩直角肩 (`#22`) → 酒红大衣中景+全身 (`#23–#24`) → 粉色皮草外套叠穿（近景/全身/中景，`#25–#27`） → 酒红大衣中景收尾 (`#28`)，用真实上身画面逐一兑现标题中「大衣/皮草/通勤约会」卖点。
4. **轻量化字幕美学（去贴纸化）**：
   - 暖光柔焦直播间 + 精致白色蕾丝细节下，全片无顶栏、无花哨侧边贴纸，仅靠安全区下方单行精简字幕 + 黄字高亮关键词承接卖点，既适合静音刷屏又不破坏服装高级感。

### 2.3 标杆竞品 vs 现有工作流差距诊断与 V3.6 补强矩阵

对照本标杆竞品（`唐小木 7713430032533693297`）与此前由纯脚本自动编排产出的两条低质量成片（`W26710`、`M26367`），逐项拆解核心差距并完成工程补强：

| 对比维度 | 标杆竞品表现（`7713430032533693297`） | 此前低质成片暴露的问题（`W26710` / `M26367`） | 根因定位 | V3.6 仓库补强落点 |
| :--- | :--- | :--- | :--- | :--- |
| **决策主体** | 人类编导围绕「清晰介绍蕾丝打底衫」逐镜挑素材 | 纯脚本 `auto_proposal_builder` 盲选片段，无人看图审核 | 绕过了 AI Agent 视觉审片与导演判断 | **彻底移除纯脚本托管**；回归「AI Agent 主导决策、脚本仅作原子工具」的 V3.6 `SKILL.md` 规范 |
| **开场与内容聚焦** | 0–10s 直接实穿白色蕾丝上衣 + 立刻快闪大衣叠穿，全片紧扣本品 | `M26367` 卖外套却用「仅穿内搭蹲地」开场并夹杂「我们就过了」「把那个外套拿下」；`W26710` 后段混入粉色棉服 | 无视觉 Contact Sheet 核查 + 缺少过场废话过滤门禁 | 强化 `SKILL.md` 必看 Contact Sheet 规则；在 `contracts/asr_typo_rules.yaml` + `validate-plan` + `SubtitleProofreadGate` 硬拦截直播过场废话 |
| **切片衔接与口播完整** | 25/27 切点紧贴 ASR 句末（中位偏移 `0.08s`），语音密度 100%，零半截断句 | `M26367` 退化为 17 段碎片硬拼；多处停在半句话或悬空连词上 | `LanguageIntegrityGate` 仅做弱警告且未检测句末悬空连词 | 增强 `asr_subtitle_auditor.py` 检测 `INCOMPLETE_SENTENCE`/悬空连词（`但是/因为/所以说`等）与极短碎片；坚持连续语段块优先合并 |
| **ASR 字幕校对** | 单行字幕准确可读，核心词高亮清晰 | 出现大量未校对同音错字：`泪里`（内里）、`拉茫茫明天`、`多天的外套`（冬天）、`毛帽外套`（毛毛）、`奥毛`（澳毛） | 缺少渲染前强制 ASR 字幕校对工具与门禁 | 新增 `python -m src.cli audit-subtitles` 工具 + `contracts/asr_typo_rules.yaml` 错字库，并在 `validate-plan` 与 `EditorialQcAuditor.SubtitleProofreadGate` 设为 **BLOCK** |
| **Hook 卡与画面避让** | 中上部服饰区干净不遮脸 | `W26710` Hook 卡文字被半词截断（`舒芙蕾秋冬款休闲保`）且默认 `y=280` 压脸 | `_derive_hook_text` 按行劈断词 + 未前置检查人脸安全 | 修复 `_derive_hook_text` 优先完整拼接 ≤16 字不劈词；结合 `overlay_review.jpg` 视觉复核与 `overlay_face_safety` 门禁 |
| **素材来源灵活性** | 同一款单品整合多套搭配与多段讲解 | 采集器写死只切「主号」，主号无场次直接报错；拷贝后未清理手机临时 MP4 | 缺少多账号评估策略与手机清理机制 | 升级 `jiuyifang_collector.py` 支持 `--account-policy main_first`（主号优先、其他账号可评估）与默认只复制、独立清理预览 `--mode cleanup-phone --dry-run`；实际清理需显式 `--apply-cleanup` 并核对双端 SHA-256 |

---

## 三、V3.8 双标杆深度拆解与工作流落地（2026-12-02）

在 `7713430032533693297` 基础上，补充拆解了两条同源唐小木矩阵高转化样本：
- **`7699436565046793081`（唐小木（日常穿搭）· 100%绵羊毛显瘦大衣 · `58.5s`）**：反常识对比钩子（「比普通鸭绒服更轻」）+ 71% L-Cut 声画错位 + 双 8s 360° 版型长镜 + 蓝围巾叠穿插切 + 极简无顶栏/无方贴纸 + 胸腰下方单行黄字高亮字幕 + 25 天稀缺/黄黑皮收口。
- **`7697145630490305189`（唐小木（直播返场）· 招财鹅 95鹅绒服 · `69.4s`）**：100% 物理硬切 + 94% 句末精准咬合（中位偏移 `0.093s`）+ `99.5%` 语音密度 + 前 10s 5 切闪电亮 3 色 + 中段 `13.5s` 坐姿交心破年龄焦虑 + 控制变量四色对比/第 55s 四色同框 + 左侧极简常驻尺码锚点 + 尾 2.5s 报 S/M/L 体重直给收口（藏赞比 `0.48` / 转赞比 `0.78`）。

提炼两片**共同底层成功逻辑**并落地为 **V3.8 仓库工程能力**：
1. **减法视觉包装模式（`packaging_mode: "clean_highlight"` / `"live_minimal"`）**：`src/core/plan_compiler.py` + `src/core/video_assembler.py` + `src/qc/qc_auditor.py` 原生支持隐藏深色大顶栏与冗余方贴纸、仅保留干净服饰展示区；
2. **中下安全区克制黄字高亮字幕**：`src/graphics/ass_subtitles.py` 支持动态 `margin_v=420`（`y≈78%`，胸腰下方、小黄车上方）、最长词优先不嵌套、以及 `max_highlights_per_line=1` 单行单核心词亮黄高亮；
3. **可选极简左侧常驻身材尺码角标**：`src/graphics/video_overlays.py` 新增 `generate_model_size_badge()`，联动 `validate_plan.py` 零价格/零违规校验与 `check_overlay_face_safety.py` 压脸审计；
4. **哑铃式呼吸节奏与决策收口审计**：`contracts/constraints.yaml` 校准 `hook_cuts_per_10s_max: 5` 与 `mid_section_max_clip: 14.5`，`src/qc/editorial_qc.py` 新增 `PacingBreathingGate`；`contracts/asr_typo_rules.yaml` 补充实测高频同音错字。

---

## 四、结论沉淀到当前工作流（已落地闭环）

通过对比先前拆解的 `SSY410163`（三段式信任论证型）与本次实测的 `唐小木 7713430032533693297`（高频快切多穿搭型），已将结论持久化到以下 3 处工作流节点：

1. **机器可读知识库**：`contracts/competitor_playbooks.yaml`
   - 固化两大女装带货风格预设：`trust_proof_three_stage`（半身裙/高客单版型款）与 `high_energy_styling_fastcut`（打底衫/毛衣/多外套叠穿款）；
   - 沉淀 6 条合规去噪后的 `active_director_guidelines`（硬切句末对齐、前 10s 叠穿快闪、面料三连击、轻包装克制贴纸、多场景一衣多穿、严守零价格与 3:4 清晰封面红线）。
2. **自动注入每次导演简报**：`src/core/director_digest.py`
   - `build_director_digest()` 自动读取 `contracts/competitor_playbooks.yaml`，在每次任务生成的 `analysis/director_brief.md` 顶部写入「零、已沉淀竞品学习规则」章节，确保后续每条视频剪辑自动受益。
3. **Agent 技能规范同步**：`.agents/skills/live-ecommerce-video-editor/SKILL.md` 与 `skills/live-ecommerce-video-editor/SKILL.md` 新增竞品学习闭环说明与双风格预设指引。

---

## 五、后续日常使用方式

```bash
# 方式 1：直接粘贴抖音分享口令或短链（自动下载无水印视频 + 官方封面 + 全维度拆解 + 沉淀规则）
python scripts/learn_competitor_video.py \
  --url "6.48 复制打开抖音，看看... https://v.douyin.com/roSaRzujxkc/ ..." \
  --persist-playbook

# 方式 2：分析本地已下载的竞品切片 MP4
python scripts/learn_competitor_video.py \
  --video "path/to/competitor_clip.mp4" \
  --persist-playbook

# 方式 3：若后续部署了自建 Evil0ctal/Douyin_TikTok_Download_API 服务
python scripts/learn_competitor_video.py \
  --url "https://v.douyin.com/xxx/" \
  --api-url "http://127.0.0.1:8000" \
  --persist-playbook
```

执行完成后，所有产物自动保存在 `output/competitor_learning/<id>/`（不污染 Git 仓库）：
- `source_video.mp4` / `official_cover.jpg` / `metadata.json`
- `competitor_report.md` / `competitor_report.json`
- `storyboard.jpg`（全片分镜联系表）/ `cover_analysis.jpg`（官方封面与首帧对比图）
