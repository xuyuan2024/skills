---
name: reference-organizer
description: >-
  Organize and review local research PDFs into a Chinese LaTeX literature review
  (`ctex` + `xelatex`): recursively scan folders, extract paper titles, maintain
  `codex_review/library.csv` (read/recorded/checked), and generate/update
  `codex_review/review.tex` where every summarized claim MUST include its source
  location (section + PDF page). Follow folder→section rules (root PDFs become
  standalone sections; subfolders become sections; papers become subsections).
  Use when asked to 整理文献/文献综述/扫描PDF/逐篇总结并标注原文位置/更新CSV/编译xelatex/公式OCR候选.
---

# Reference Organizer

把一个文献文件夹（含子目录）变成可断点续跑的“文献库 + 可编译的中文综述 TeX”，并强制执行：**所有总结都必须标注原文位置**。

## When to Use
- 需要递归扫描本地 PDF、生成/更新文献台账（CSV）并维护阅读状态
- 需要生成中文综述 `review.tex`（按文件夹组织章节），并用 `xelatex` 编译成 PDF
- 需要逐篇总结：研究问题 / 方法 / 贡献 / 与 topic 相关要点（逐条标注出处）

## When NOT to Use
- 要写“新研究论文”或要做实验/复现（这个 skill 只做整理与综述记录）
- 需要自动生成可靠 BibTeX 或做引用校验（不覆盖 citation 工作流）

## Inputs
- 文献根目录（包含 PDF 的目录）
- 研究 topic（写入 `codex_review/topic.yaml` / `codex_review/topic.tex`）
- 偏好：排除规则、目录结构、是否对公式做 OCR 候选

## Outputs
- `codex_review/library.csv`：台账（状态机：read/recorded/checked）
- `codex_review/review.tex` + `codex_review/review.pdf`：中文综述（`hyperref` 蓝色链接、无红框；Topic 为不编号章节）
- `codex_review/papers/<id>.tex`：逐篇论文内容（不写章节标题）
- `codex_review/papers/index.tex`：章节结构入口（由脚本生成）
- `codex_review/extracts/<id>.txt`：逐页文本缓存（用于定位与减少重复读取）
- `codex_review/figures/...`：证据片段（图/公式页图等，用于 check 与公式 OCR）

**Conventions**：从 skill 目录运行 `python3 scripts/reference_organizer.py ...`；`--root <literature_root>` 指向文献根目录；所有生成物都在 `<literature_root>/codex_review/`。

## 硬性规则（必须遵守）

1. **位置标注强制**：写入 TeX 的每一条结论/总结必须附带位置，最低要求为：`Sec(编号/标题) + PDF p.N`。若章节信息提取不可靠，至少保留 `PDF p.N`，必要时加 1–2 句原文短引。
2. **无位置就不写**：拿不到位置的信息不得写入 TeX，也不得将该论文在 CSV 中标记为 `recorded=1` 或 `checked=1`。
3. **公式默认开启 OCR 候选**：遇到需要在综述中“复现/引用”的公式，默认生成一个“证据片段”（从 PDF 渲染页图或裁剪区域），然后再产出 OCR 得到的 LaTeX **候选**。在 `checked=1` 前，不把 OCR LaTeX 当最终真相。
4. **按文件夹组织（最多两层）**（由 `papers/index.tex` 生成）：  
   - 根目录 PDF（`root/*.pdf`）：每篇论文单独占一个 `\\section{论文标题}`  
   - 子目录 PDF（`root/<folder>/*.pdf`）：`\\section{folder}` + `\\subsection{论文标题}`  
   - 更深目录：仍用第一层目录作为 `\\section{a}`；把剩余目录折叠进论文标题，仍用 `\\subsection{b/... — 论文标题}`  
   - 章节页眉/目录过长时：脚本会为 `section/subsection` 生成可选“短标题”用于 TOC 与页眉显示（正文仍显示完整标题）
5. **每篇必须按固定结构写**（以 `papers/<id>.tex` 模板为准）：  
   - 至少覆盖：概览、研究问题、模型与方法、主要结论、贡献与局限、与 Topic 相关要点  
   - 不要只写一句话：每个小节至少 2 条要点（Topic 小节至少 3 条）  
   - 每条要点建议写 2--3 句（同一条内的信息应来自同一处或相邻位置，方便定位标注）  
   - 不要用关键词匹配表格替代逐条总结

---

## Gated Workflow（推荐）

> Tip: 先跑 `python3 scripts/reference_organizer.py --help`；每个子命令也支持 `--help`。

### Gate 0：初始化与骨架
1. 初始化：`python3 scripts/reference_organizer.py --root <literature_root> init`
   - 仅更新 LaTeX 排版模板 `review.tex`（不覆盖你的 topic）：`python3 scripts/reference_organizer.py --root <literature_root> init --force-review`
2. 一键生成骨架（scan + paper stubs + index，可选编译）：  
   `python3 scripts/reference_organizer.py --root <literature_root> bootstrap --compile`
3. 打开 `codex_review/review.pdf` 检查章节结构是否符合预期；不符合就先调整目录/排除规则/文件摆放，再重新 bootstrap。

### Gate 1：逐篇记录循环
默认目标：**一次性把所有论文按顺序读完并记录**（不询问“先读哪篇”）。除非用户显式指定 `--id` 或要求暂停，否则按 `library.csv` 的排序（根目录优先，其次子目录）从上到下依次处理。

对每篇论文重复（直到全部完成）：
1. 取下一篇（或直接列出队列）：  
   - 下一篇：`python3 scripts/reference_organizer.py --root <literature_root> next --stage read`  
   - 列出所有待读：`python3 scripts/reference_organizer.py --root <literature_root> next --stage read --all`（可加 `--limit N`）
2. 抽取逐页缓存：`python3 scripts/reference_organizer.py --root <literature_root> extract --id <paper_id>`
   - 上下文控制：不要把整篇 `extracts/<id>.txt` 都塞进对话；只用 `show` 按页查看需要的部分：  
     `python3 scripts/reference_organizer.py --root <literature_root> show --id <paper_id> --page <N>`
3. 生成/更新论文条目模板：`python3 scripts/reference_organizer.py --root <literature_root> paper --id <paper_id> --overwrite`
4. 填充 `codex_review/papers/<id>.tex`：  
   - 按模板小节补全：概览 / 研究问题 / 模型与方法 / 主要结论 / 贡献与局限  
   - 与 Topic 相关要点：至少 3 条，逐条给出处  
5. 编译检查：`python3 scripts/reference_organizer.py --root <literature_root> compile`
6. 更新台账（推荐用脚本，避免手工改 CSV 出错）：  
   - 标记读完并已记录：  
     `python3 scripts/reference_organizer.py --root <literature_root> mark --id <paper_id> --read 1 --recorded 1 --compile-ok 1`  
   - 逐条对照通过后再标记：  
     `python3 scripts/reference_organizer.py --root <literature_root> mark --id <paper_id> --checked 1`
7. **上下文压缩（强烈建议每篇一次）**：在 Codex CLI 对话框里输入 `/compact`，把已完成论文的对话压缩成摘要，避免上下文爆炸；因为所有产出都已落盘（`papers/*.tex`、`library.csv`、`extracts/*.txt`），压缩不会丢进度。

## 脚本（优先用脚本，少手工造轮子）

该 skill 自带脚本：`scripts/reference_organizer.py`

- 初始化：`python3 scripts/reference_organizer.py --root <literature_root> init`
- 扫描并更新台账：`python3 scripts/reference_organizer.py --root <literature_root> scan`
- 标题抽取不准时：`python3 scripts/reference_organizer.py --root <literature_root> scan --refresh-titles`
- 一键生成骨架：`python3 scripts/reference_organizer.py --root <literature_root> bootstrap [--compile]`
- 标题抽取不准时：`python3 scripts/reference_organizer.py --root <literature_root> bootstrap --refresh-titles [--compile]`
- 选下一篇：`python3 scripts/reference_organizer.py --root <literature_root> next`
- 列出所有待读/待记录/待核对：`python3 scripts/reference_organizer.py --root <literature_root> next --stage read|record|check --all`
- 抽取逐页文本：`python3 scripts/reference_organizer.py --root <literature_root> extract --id <paper_id>`
- 按页查看抽取文本（减少上下文爆炸）：`python3 scripts/reference_organizer.py --root <literature_root> show --id <paper_id> --page <N>`
- 生成论文模板：`python3 scripts/reference_organizer.py --root <literature_root> paper --id <paper_id>`
- 生成章节结构：`python3 scripts/reference_organizer.py --root <literature_root> index --include-unrecorded`
- 编译综述：`python3 scripts/reference_organizer.py --root <literature_root> compile --include-unrecorded`
- 更新 CSV 状态：`python3 scripts/reference_organizer.py --root <literature_root> mark --id <paper_id> --read 1 --recorded 1 --compile-ok 1`
- 修复既有条目的排版（不覆盖正文）：`python3 scripts/reference_organizer.py --root <literature_root> format --apply`
- 校验一致性：`python3 scripts/reference_organizer.py --root <literature_root> validate [--strict]`

## 公式 OCR（默认开启）的推荐写法

1. 先确定位置：`Sec + PDF p.N (+ Eq.(n))`
2. 生成证据片段（至少保留页图；能裁剪更好）
3. 用大模型视觉能力从证据片段输出 LaTeX 候选
4. 用 `xelatex` 编译片段做语法校验；不通过则回退为插图
5. 逐条对照原文通过后，才把该条记为 `checked=1`

## 依赖与降级策略

- 标准库优先；PDF 抽取顺序：`pymupdf` → `pypdf` → 系统 `pdftotext` → 系统 `gs`（Ghostscript txtwrite）。
- 抽取失败时，允许退化为：只记录文件名/标题占位 + 手工定位页码，但仍必须满足“无位置不写入 TeX”。

## 排除规则（glob 简述）

脚本的 `--exclude` 使用 POSIX glob：
- `*`：匹配任意字符（不跨目录）
- `**`：可跨目录匹配
- 例：`codex_review/**`、`**/review.pdf`

## Success Criteria
- `codex_review/review.tex` 可用 `xelatex` 编译成功（产出 `review.pdf`）
- `library.csv` 中 `recorded=1` 的论文：对应 `papers/<id>.tex` 存在，且每条总结都有 `\\loc{...}{...}` 位置标注
- `checked=1` 的论文：逐条对照通过（不确定就降级为 TODO + 继续保留证据片段）

## Safety & Guardrails
- 不得编造位置、结论或公式；拿不到证据就写 TODO 并保持 `checked=0`
- 批量覆盖/重写 `papers/*.tex` 前，先确认是否需要 `--overwrite`（避免覆盖手工修订）
