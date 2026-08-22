# MyAgent —— OpenAI 兼容智能体（含工具调用）

接入清小搭智能体广场的 OpenAI 兼容服务。满足 [开发指南](guide/openai-compatible-agent-integration-guide.md) §1 的 L0 最小契约 + §5.1 思考过程，并内置 agent loop 支持 skill / MCP / builtin 三类工具调用。

> 想固定公网域名（不再每次重启换地址）见 [NAMED_TUNNEL_SETUP.md](guide/NAMED_TUNNEL_SETUP.md)。
> 多模态附件（文件/音频输入、文件产物输出）见 [多模态附件对端接口文档.md](guide/多模态附件对端接口文档.md)。

## 目录结构

```
MyAgent/
├── .github/
│   ├── ISSUE_TEMPLATE/
│   │   ├── bug_report.yml
│   │   ├── feature_request.yml
│   │   └── config.yml
│   ├── workflows/ci.yml     Windows/Linux CI：unittest + ruff
│   └── pull_request_template.md
├── config/                     写作信息齐备度规则
│   ├── readiness_general.json   未登记学科的通用兜底规则
│   ├── readiness_co2rr.json     电催化 CO2 还原规则
│   ├── readiness_pcct.json      光子计数探测器 CT 规则
│   └── readiness_output.json    语言与交付格式等通用产出规则
├── deploy/                     systemd 服务器部署
│   ├── README.md                部署步骤
│   ├── TESTING.md               日常测试与排查速查
│   ├── sci-writer.service       systemd unit
│   └── sci-writer.env.example   服务器环境变量模板
├── dev/                        开发、诊断与基准脚本
│   ├── chat.py                   快速对话（流式/非流式）
│   ├── status.py                 旧版单 profile 状态检查脚本
│   ├── benchmark_first_feedback.py  多模型首句延迟基准
│   ├── reqlog_view.py            请求日志时间轴
│   ├── probe_aminer.py           AMiner MCP 连接诊断
│   ├── check_frames.py           SSE 帧与时间预算检查
│   ├── check_progress.py         思考进度文案检查
│   ├── check_think_e2e.py        思考/正文分流端到端检查
│   ├── check_thinksplit.py       单通道思考标记切分检查
│   ├── test_prompts.md           手工测试提示词
│   ├── 开发日志_20260804.txt
│   └── 开发日志_20260806.txt
├── guide/                      接入、附件与隧道文档
│   ├── openai-compatible-agent-integration-guide.md
│   ├── 多模态附件对端接口文档.md
│   ├── NAMED_TUNNEL_SETUP.md
│   └── 新增学科包流程.md
├── skills/                     按需注入的 Markdown 指令
│   ├── 学术写作.md              通用学术写作规范
│   ├── 需求澄清.md              动笔前的要素与提纲流程
│   ├── LaTeX写作.md             LaTeX 成稿规范
│   ├── 学科-电催化CO2.md       电催化 CO2 还原学科包
│   └── 学科-PCCT.md            光子计数探测器 CT 学科包
├── src/
│   ├── __init__.py
│   ├── app.py             FastAPI 端点、agent loop、流式响应与文件下载
│   ├── tools.py           builtin / skill / MCP 注册、路由与执行
│   ├── attachments.py     附件归一化、文本提取与 SSRF 防护
│   ├── docgen.py          PDF / DOCX / PPTX / XLSX 渲染
│   ├── llm_profiles.py    上游 LLM 多 profile 路由
│   ├── readiness.py       写作信息齐备度的确定性判定
│   ├── aminer_search.py    AMiner REST 主题/布尔论文检索
│   ├── websearch.py       Tavily 通用联网搜索
│   ├── thinksplit.py      思考内容、正文与伪工具调用切分
│   ├── progress.py        思考进度的用户可见文案
│   ├── reqlog.py          请求/SSE 帧日志与探测判据
│   ├── logconf.py         uvicorn 东八区日志格式
│   └── assets/
│       ├── NotoSansCJKsc-Regular.ttf
│       ├── NotoSansCJKsc-Bold.ttf
│       └── OFL.txt
├── tests/                      unittest 回归测试
│   ├── test_agent_streaming.py
│   ├── test_native_reasoning_split.py
│   ├── test_pseudo_tool_calls.py
│   ├── test_tool_routing.py
│   ├── test_progress.py
│   ├── test_llm_profiles.py
│   ├── test_security_config.py
│   ├── test_tex_attachments.py
│   ├── test_generate_file_overwrite.py
│   ├── test_docgen_omml.py
│   └── test_docgen_typography.py
├── .env.example               本地环境变量模板
├── .gitattributes
├── .gitignore
├── .python-version            Python 版本约束
├── pyproject.toml             项目、Python 3.12 与依赖定义
├── uv.lock                    uv 依赖锁（入库）
├── requirements.txt           uv export 生成的 pip 依赖
├── profiles.json              上游 LLM profile（凭证用 ${ENV} 占位）
├── mcp_servers.json           MCP server 与工具描述覆盖
├── start.bat                  Windows 本地服务 + Cloudflare 临时隧道
├── start.sh                   Linux/macOS 本地服务 + 临时隧道
├── README.md                  本文件
├── CLAUDE.md                  项目工作指引
├── AUTHORS.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── CODE_OF_CONDUCT.md
├── SECURITY.md
├── LICENSE
├── NOTICE
├── THIRD_PARTY_NOTICES.md
└── docs/ / files/ / logs/ / reports/   运行时输入、产物、日志与基准报告（未入库）
```

## 端点

| 端点 | 用途 |
| --- | --- |
| `GET  /v1/models` | 连通性 + 凭证校验 |
| `POST /v1/chat/completions` | 对话（流式 SSE + 非流式 JSON；支持 file URL 输入、attachments 输出；音频/图像暂忽略） |
| `GET  /files/{filename}` | 下载 agent 产出的文件（不鉴权，供广场前端直取） |

鉴权：`Authorization: Bearer <credential>`，无效返回 `401`。`/files/{filename}` 例外不鉴权（对端接口文档要求附件 URL 可直接 GET）。

## 业务逻辑

请求转发到上游 LLM（OpenAI 兼容，当前默认走 DeepSeek 官方 API 的 `deepseek-v4-pro`），agent 在内部自主用三类工具完成任务，广场只看到最终文本。触发方式为 agent **内部自主**（广场不传 tools），使用上游模型的原生 function calling。

| 类别 | 说明 | 示例 |
| --- | --- | --- |
| builtin 工具 | `src/tools.py` 里的 Python 函数，进程内执行 | 时间、附件/本地文档、齐备度检查、文件产出、Tavily 与 AMiner REST 检索 |
| skill 工具 | `skills/*.md` 指令文件，`use_skill(name)` 把正文注入上下文 | 学术写作、需求澄清、LaTeX 写作、电催化 CO2、PCCT |
| MCP 工具 | 连外部 MCP server，工具名前缀 `mcp__<server>__<tool>` | AMiner 学术搜索、Firecrawl 网页抓取（配置见 `mcp_servers.json`） |

三类工具的注册机制、调用链路、MCP SDK 工作原理、启动脚本原理见文末「[实现原理与概念](#实现原理与概念)」。

## 文件输入输出（多模态附件）

对接 [多模态附件对端接口文档](guide/多模态附件对端接口文档.md)。入参出参都只用 URL，不用 base64。

### 谁抓取谁（方向别混）

文件传输是双向的，但"抓取 URL"这个动作在两个方向上由不同方负责——别把"清小搭抓取"和"你服务抓取"搞反：

| 方向 | 谁传给谁 | 承载字段 | 谁负责按 URL 抓取 |
| --- | --- | --- | --- |
| 用户传文件给 agent | 清小搭 → 你的服务 | `content[].file.url` | **你的服务**（`attachments.fetch_file_text`）下载 |
| agent 产文件给用户 | 你的服务 → 清小搭 | `x_soda.attachments[].fileUrl` | **清小搭**下载并转存到它自己的 OSS |

- **入参（用户→agent）**：清小搭把用户上传的文件先存到它自己的 OSS，只下给你一个公网 URL。你的服务（`attachments.py` 的 `fetch_file_text`，用 httpx）按这个 URL 下载并提取文本——**清小搭不替你 fetch**，它只是中转给 URL。
- **出参（agent→用户）**：你把文件写进 `files/`，在 `x_soda.attachments.fileUrl` 给一个可下载 URL（`/files/xxx`）。清小搭收到后会**自己下载并转存到它的对象存储**（对端文档 §1.6），你不必保证 URL 长期有效，只要响应返回后短时间内能拉到即可。
- **铁律**（对端文档 §4）：入参出参都只用 URL，不用 base64——base64 跟着消息落库会拖垮清小搭存储。你无需实现 base64 解码。

### 文件输入（用户 → agent）

用户上传文件时，广场以 `content` 数组传入 `file` part（只给 URL）。服务自动按 URL 拉取并提取文本，喂给本轮选中的上游 LLM。支持格式：

| 格式 | 处理 |
| --- | --- |
| txt/md/csv/json/log/yaml 等纯文本 | 直接读取 |
| pdf | pdfplumber 提取文本 |
| docx | python-docx 提取段落 |
| xlsx | openpyxl 提取单元格 |
| pptx | python-pptx 提取幻灯片文本 |
| doc/xls/ppt（旧二进制） | 不支持，提示用户转新格式 |
| input_audio / image_url | 暂不支持，自动忽略并提示 |

提取后内容作为「【文件 filename】<文本>」拼进消息，上游 LLM 据此回答（如总结、问答）。`file.file_id` 暂不支持（平台需转 URL）。

> ⚠️ **SSRF 防护**：这是本服务唯一「按调用方给的 URL 发起请求」的入口，且在
> agent loop 之前执行（请求一进来就跑，不需要模型配合）。因此会校验**解析后的
> IP**：内网、回环、云元数据（`169.254.169.254`）等地址一律拒绝，且不跟随重定向、
> 边下边计字节超限即断。本地开发要拉本机文件时可设 `ATTACH_ALLOW_PRIVATE=1`，
> **公网部署不要开**。详见 `CLAUDE.md` 的「安全」章节。

### 文件输出（agent → 用户）

agent 自主调 `write_file` 工具产文件（文本类：md/txt/csv/json/tex/bib 等）：

1. 工具把内容写入 `files/<名>_<uuid>.<ext>`，记入本轮产物列表
2. agent_loop 结束后，按对端接口文档 §1 组装 `x_soda.attachments`
3. 非流式挂响应顶层、流式挂 stop 帧
4. 下载走服务自带的 `GET /files/{filename}` 路由（**不鉴权**，符合文档"前端可直接 GET"要求）

`fileUrl` 公网地址靠环境变量 `PUBLIC_BASE_URL` 拼接（见下表）；未设时用请求 Host 头拼（本机/同域可下载，公网调试需设）。文档 §1.6 说明清小搭会转存文件，你不必保证 URL 长期有效。

> `write_file` 只写纯文本（包括 LaTeX 源文件 `.tex`/`.bib`）。要生成 **PDF/PPTX/DOCX/XLSX** 二进制文档，用 `generate_file` 工具：按文件名后缀填对应内容字段（`.pdf`/`.docx` 填 markdown，`.pptx` 填 slides，`.xlsx` 填 sheets），由 `docgen.py` 渲染成排版好的二进制文件，走与 `write_file` 完全相同的产物→附件管道。DOCX 的 `$...$`（行内）与独立 `$$...$$` 会生成可编辑的 Word 原生 OMML 公式；未加定界符的 `CO₂`、`cm⁻²` 仍走普通 Unicode 上下标逻辑。PDF 中文用打包的 Noto Sans CJK SC 字体（`src/assets/`），无需系统字体即可跨平台。

### 本地文档读取（用户 → agent 读本地文件）

agent 用 `read_file` 工具按需读取**可读目录**（`READ_DIR`，默认项目下 `docs/`）内的文档，复用附件侧 `_extract_text` 提取文本（支持 txt/md/csv/json/pdf/docx/xlsx/pptx）。`docs/` 不随仓库预置，服务导入工具模块时会自动创建。

1. 把要给 agent 读的文档放进 `docs/`（或 `READ_DIR` 指向的目录），可含子目录
2. 对话中说"读一下 报告.pdf 并总结"或"分析 docs 里的会议纪要"，agent 会调 `read_file`
3. 不确定文件名时 agent 可先调 `list_files` 查看清单

安全：`read_file` 只接受相对可读目录的路径，`resolve` 校验必须在 `READ_DIR` 之下——`../` 穿越、`C:\` 绝对路径、盘符均被拒。提取文本超 `READ_MAX_CHARS`（默认 50000 字符）会截断，避免撑爆上下文。

### 学科包（`skills/学科-*.md`）

学科知识单独成文件，不混进 `学术写作.md`。当前有两个专用学科包：

- `学科-电催化CO2.md`：电催化 CO2 还原的期刊偏好、性能指标、对照实验、术语规范与常见拒稿原因；
- `学科-PCCT.md`：光子计数探测器 CT 的成像系统、画质/剂量指标、验证证据、统计设计与写作规范。

**加新学科 = 2 个文件 + 1 行登记**：① 新建 `skills/学科-<方向>.md`（不用改代码，`_load_skills()` 自动扫目录）；② 新建 `config/readiness_<key>.json`；③ 在 `src/readiness.py` 的 `DISCIPLINES` 里登记一行。

⚠️ **第 3 步漏了不会静默放行，但只会落到 `general` 通用兜底表**：通用表仍会拦截缺少研究对象、核心结果等情况，但不知道新学科的专用指标。只有 skill 文件的发现无需改代码；启用专用齐备度规则仍必须登记 `DISCIPLINES`。

⚠️ 必须放**顶层**：`_load_skills()` 只扫一层目录，`skills/disciplines/xxx.md` 这类子目录文件除非含 `SKILL.md` 否则会被**静默忽略**。

skill 正文按需加载，学科包再多也不占每轮 prefill。

### 探测快速路径（接入向导第 2 步）

广场接入向导第 2 步会自动探测，`minimalChat` 一项**限时 5s**（指南 §7.1），发的是：

```json
{"stream":true,"max_tokens":1,"messages":[{"role":"user","content":"你好"}]}
```

优化前走完整 agent loop 实测 **4.8~5.1s**，在红线上反复横跳——根因是 7000+ token 的全量工具定义 prefill（抓包量化：一次 6517ms 的探测里本地处理只占 4.2ms）。正常对话现在采用渐进式工具暴露，但接入探测仍保留下面的确定性快速路径，避免受上游负载波动影响。

所以 `/v1/chat/completions` 入口用 `looks_like_probe()` 识别探测，直接按 §3.2 返回合规 SSE 帧，不装载工具、不调上游：**4826ms → 15ms**。

判据以 `max_tokens == 1` 为核心，四重与：

| 条件 | 说明 |
| --- | --- |
| `max_tokens` 恰为 `1` | 排除 bool（Python 里 `True == 1`） |
| 恰好一条 `role=user` 消息 | 多轮/带 system 都不算 |
| `content` 是 ≤32 字符的字符串 | 数组形式（多模态附件）一律不算 |
| 不带 `tools`/`tool_choice`/`functions` | 探测不会发这些 |

**为什么 `max_tokens==1` 足以定性**：真实用户不会要一个 1 token 的回答；即便真有人发，诚实的响应本来也只能是一个 token。其余三条用于收窄——宁可漏判（退回正常路径，最坏就是慢）也不能误判（正常对话被回一句敷衍）。

要点：

- 拦截位置在 `normalize_messages`（会按 URL 拉附件，走网络）**之前**
- **鉴权不跳过**：`check_auth` 在快速路径之前执行——探测的 `credential` 检查靠的就是 401
- 判据实现在 `src/reqlog.py`（只依赖标准库），`dev/reqlog_view.py` import 同一份，保证日志里标的「疑似探测」与线上实际拦下的是同一批
- 非流式也兜住了（指南 §11 自测清单第 2 条）

`REQLOG=1` 时打 `probe_fast_path` 点，`uv run python dev/reqlog_view.py --probe` 看命中情况。

### 追问补充（信息不全时先问再写）

用户没给全要素时，agent **追问而不是猜着生成**。三层配合：

| 层 | 位置 | 职责 |
| --- | --- | --- |
| 系统提示词 | `src/app.py` 的 `SYSTEM_PROMPT`（`build_history` 注入） | 定「何时追问」，每轮生效 |
| `需求澄清` skill | `skills/需求澄清.md` | 定「问什么」：各类任务的要素清单与追问措辞 |
| `学术写作` skill | `skills/学术写作.md` | 信息齐了之后怎么写 |

**两道闸门依次判断**，任一道未过就停下，只输出问题或提纲（不附草稿）：

**闸门一 · 信息够不够**——由 `check_readiness` 工具**确定性判定**，不靠模型感觉：

抽取（自由文本 → 槽位）是 LLM 的活，判定（槽位 → 齐不齐）是规则的活。当前登记了 `co2rr`、`pcct` 和 `general` 三套学科规则；未登记方向使用 `general` 兜底。学科表还会与 `readiness_output.json` 的语言、交付格式规则合并。判据表外置在 `config/readiness_*.json`，**改判据不改代码**。

下表以 `co2rr` 规则为例；PCCT 和通用兜底表使用各自的领域槽位：

| 层 | 槽位 | 处理 |
| --- | --- | --- |
| **硬门槛** | A1 催化剂体系 / A2 目标产物 / A3a FE+对应电位 / A5 本文增量 / A6 机理证据 | 缺则不写，出信息卡追问 |
| **半硬** | A3b 电流密度 / A4 测试构型 / B1 对照 / B2 稳定性 / B3 体裁期刊 / B4 结构-性能主线 | 可写，进 `assumptions_do_not_ask`，正文标假设 |
| **不问** | 仪器型号、DFT 参数、合成细节、定量方法等 | 模型按领域惯例填 + 打【待核实】 |

按任务分档：仅写引言不需要完整性能三元组；仅写方法只需 A1+A6；润色只需原文——**润色/改写/扩写同样要过闸门**，只有纯知识问答除外。

闸门本身容错：占位写法（「未提供」「N/A」「—」）不算已填；slots 形状跑偏会规整；判定内部异常走降级路径退回「直接出信息卡」，绝不静默放行。A4 可从电流密度（<50 H-cell / 50–500 flow cell / >500 MEA）或电解液推断，推断进假设不追问。

**代填铁律**：可填软件/泛函/仪器型号/常规合成参数（填错是笔误）；**绝不可填** ΔG 数值、能垒、峰位归属、中间体观测、XPS 价态结论（填错是伪造数据）。用户没做过的表征，其结果绝不能出现在正文里。

**闸门二 · 行文逻辑清不清**（信息齐 ≠ 可以写全文）：

- 用户给了大纲/小标题/明确顺序，或让你扩写已有草稿 → 逻辑已定，直接写
- 只给素材没说怎么组织 → 先出提纲（段落划分 + 每段论证任务 + 篇幅），停下等确认。**提纲阶段不检索**
- 用户认可后直接扩写，不重复确认；只写某一节时先锚定上下文

实测四条路径：

| 场景 | 行为 | 耗时 |
| --- | --- | --- |
| 只给素材，没给逻辑 | 出提纲 → 停 | 42.3s，0 次工具 |
| 用户自带大纲 | 直接写全文 | 196.4s，17 次工具 |
| 只要讨论一节 | 问上下文（引言的 gap / 结果结论） | — |
| 提纲已确认 | 直接扩写，不再问 | 20.6s，0 次工具 |

实际效果：

```
用户：帮我写一段论文引言
agent：写引言前需要先确认——
      1. 研究主题与学科方向？
      2. 本文的核心工作与主要发现？（引言末段要点明贡献，无法替你判断）
      3. 目标期刊？（决定语体、篇幅与引用格式）

用户：（答完三点）
agent：（直接产出引言，用用户给的真实数据，不再重复提问）
```

反之信息够时不会啰嗦——给了原文和目标期刊的润色请求会直接产出，只把真正有歧义的点放进文末「待确认」。

**无状态**：广场每轮送全量 messages，所以「追问」只是把问题作为最终文本返回，用户答完下一轮带着历史回来续写，**不需要会话存储**。

`SYSTEM_PROMPT` 只保留每轮都必须生效的定位、两道闸门、引用真实性和思考输出约束；各学科的具体要素清单放在 skill 与 readiness JSON 中按需加载。探测请求则由上文的确定性快速路径避开正常 prefill。

### 联网搜索（Tavily）

一个 builtin 工具 `web_search`，调 [Tavily](https://tavily.com) 搜索，返回网页标题/链接/摘要 + AI 汇总答案。固定走 Tavily 通道（`TAVILY_API_KEY`），独立于主对话模型切换——主对话切到 deepseek 时仍可联网。

| 工具 | 用途 | 实现 |
| --- | --- | --- |
| `web_search` | 联网搜索时效性内容（新闻、攻略、实时数据、最新动态） | POST `https://api.tavily.com/search`（body 带 `api_key` 鉴权）→ 拼成可读文本返回 |

- agent 问到「最新/现在/今天/2026」这类超出训练截止的内容时会自动调；纯知识/定义/推理类问题不会调
- 参数：`query`（必填）、`max_results`、`search_depth`（basic 浅/advanced 全）、`include_answer`（AI 汇总）、`topic`（general/news）
- `include_raw_content` 默认关（省额度），开了会带网页原文
- key 无效/缺额时分别返回 401/429 提示，不会静默失败

### 大模型切换（一个服务对接多个上游）

支持按请求切换上游 LLM：在 `profiles.json` 预设多个 profile（各自 base_url/api_key/model），广场请求里 `model` 字段填 profile 的 `name` 即路由到对应上游。可选的 `identity` 对象保存可公开的提供方与 API 渠道信息；服务端会把本轮实际 profile 的身份动态注入系统上下文，让 agent 能准确回答“你是什么模型”，无需在代码或固定提示词中写死厂商。

```json
{
  "default": "deepseek",
  "profiles": [
    {"name": "deepseek", "model": "deepseek-v4-pro", "base_url": "https://api.deepseek.com", "api_key": "${DS_API_KEY}", "identity": {"provider": "DeepSeek", "api_channel": "DeepSeek 官方 API"}, "request_overrides": {"thinking": {"type": "enabled"}}},
    {"name": "deepseek-paratera", "model": "DeepSeek-V4-Pro-0813", "base_url": "https://llmapi.paratera.com/v1", "api_key": "${PRL_API_KEY}", "native_reasoning": true},
    {"name": "qwen", "model": "Qwen3.8-Max", "base_url": "https://llmapi.paratera.com/v1", "api_key": "${PRL_API_KEY}", "native_reasoning": true},
    {"name": "kimi", "model": "Kimi-K3", "base_url": "https://llmapi.paratera.com/v1", "api_key": "${PRL_API_KEY}", "native_reasoning": true},
    {"name": "minimax", "model": "MiniMax-M3", "base_url": "https://llmapi.paratera.com/v1", "api_key": "${PRL_API_KEY}"},
    {"name": "ernie", "model": "ERNIE-5.0-Thinking-Preview", "base_url": "https://llmapi.paratera.com/v1", "api_key": "${PRL_API_KEY}", "native_reasoning": true}
  ]
}
```

- `api_key` 支持 `${ENV_VAR}` 占位符（与 `mcp_servers.json` 一致），引用环境变量避免明文落盘
- `identity` 是可公开的模型身份元数据；实际 `profile` 与 `model` 由服务端根据本轮路由补入，不读取或暴露密钥
- `request_overrides` 可为单个 profile 固定附加 provider 专属参数；`model/messages/stream/tools/tool_choice` 等核心字段不会被覆盖
- `native_reasoning=true` 表示该上游用独立 `reasoning_content` 通道返回思考内容；接新模型后应用流式请求实测，不要盲目复制
- 匹配：请求 `model` 先按 name 精确匹配，再按真实 model 名匹配，最后回退 `default`
- 无 `profiles.json` 时，回退用 `PRL_BASE_URL`/`PRL_API_KEY`/`PRL_MODEL` 组成单 profile（向后兼容，旧部署零改动）
- `GET /v1/models` 列出所有 profile 的 name，并把 `default` 对应的 profile 排在第一位；清小搭没有模型选择入口时会优先看到该项

切换用法：`dev/chat.py -M deepseek 你好` 或请求体 `"model": "deepseek"`。

## 配置（环境变量）

| 变量 | 说明 | 默认 |
| --- | --- | --- |
| `AGENT_API_KEY` | 本服务鉴权密钥（广场向导填的 credential，必须显式设置强随机值） | 无 |
| `PRL_BASE_URL` | 上游 LLM baseUrl（仅无 profiles.json 时用，兜底单 profile） | `https://llmapi.paratera.com/v1` |
| `PRL_API_KEY` | 上游 LLM key（仅无 profiles.json 时用） | 空 |
| `DS_API_KEY` | DeepSeek 官方 API key；当前默认 `deepseek` profile 使用 | 空 |
| `PRL_MODEL` | 上游模型名（仅无 profiles.json 时用） | `MiniMax-M3` |
| `PRL_TIMEOUT` | 单次上游请求超时（所有 profile 共用，还会受剩余总预算限制） | `120` |
| `MAX_TOOL_ROUNDS` | agent loop 最大轮数 | `12` |
| `MAX_TOOL_RESULT_CHARS` | 单个工具结果进入上下文前的最大字符数 | `8000` |
| `SKILLSHUB_DIR` | 外部共享 skill 库路径（如 `~/soda-skillhub/skills`），不设则只用自带 `skills/` | 空 |
| `SKILL_SCRIPT_TIMEOUT` | skill 脚本执行超时秒 | `60` |
| `SKILL_CATALOG_BUDGET` | `use_skill` 工具中短目录的最大字符数；skill 正文仍按需加载 | `2000` |
| `AMINER_TOKEN` | AMiner Token；MCP 精细查询和 `search_paper_smart` REST 主题检索共用 | 空 |
| `AMINER_QA_BASE` / `AMINER_QA_TIMEOUT` | AMiner REST 主题检索端点 / 超时秒 | 官方 QA 端点 / `40` |
| `FIRECRAWL_API_KEY` | Firecrawl MCP 的 API key（`fc-` 开头，在 https://www.firecrawl.dev/app/api-keys 获取，`mcp_servers.json` 里用 `${FIRECRAWL_API_KEY}` 引用）。不设则自动走 keyless 模式（仅 scrape/search/parse 三工具，按 IP 限流） | 空 |
| `PUBLIC_BASE_URL` | agent 产出文件的公网根 URL（拼附件下载 URL 用，如 `https://xxxx.trycloudflare.com`） | 用请求 Host 拼 |
| `ATTACH_MAX_BYTES` | 输入文件拉取大小上限（字节，边下边计，超限即断） | `52428800`（50MB） |
| `ATTACH_FETCH_TIMEOUT` | 输入文件拉取超时秒 | `30` |
| `ATTACH_ALLOW_PRIVATE` | 允许拉取内网/回环/元数据地址（SSRF 防护开关）。**公网部署不要开** | `0`（拒绝） |
| `DOCX_TEMPLATE_ENABLED` | Word 模板套用实验开关；平台跨轮回传会丢失原附件，因此默认禁用 | `0`（关） |
| `TEMPLATE_MAX_BYTES` | 启用 Word 模板时接受的单个模板大小上限 | `10485760`（10MB） |
| `DOCX_ASCII_FONT` / `DOCX_EASTASIA_FONT` | DOCX 西文 / 东亚文字默认字体 | `Times New Roman` / `SimSun` |
| `REQUEST_BUDGET` | 单次对话总预算，用于用户体验与防止工具循环失控；不是网关总时限 | `600`（代码/服务器模板）；本地 `.env.example` 预设 `300` |
| `BUDGET_RESERVE` | 剩余低于此值不再开新一轮工具调用，转收尾作答 | `30` |
| `FINAL_CALL_MIN` | 剩余低于此值时不再发起注定超时的最终上游请求 | `5` |
| `SSE_KEEPALIVE_INTERVAL` | 流式响应静默多久后发送 SSE 心跳帧 | `15` |
| `REQLOG` | 抓包日志开关：落盘平台原始请求 + 每个 SSE 帧发出时刻 | `0`（关） |
| `REQLOG_DIR` | 抓包日志目录 | `logs/requests` |
| `REQLOG_BODY_MAX` / `REQLOG_FRAME_PREVIEW` | 请求体 / 单帧预览的日志截断字符数 | `20000` / `200` |
| `REQLOG_HEADERS` | 是否记录脱敏后的请求头 | `1` |
| `READ_DIR` | agent 可读取的本地文档目录（`read_file` 工具用），可指向外部目录 | 项目下 `docs/` |
| `READ_MAX_CHARS` | 单次读取提取文本的截断上限（字符） | `50000` |
| `TAVILY_API_KEY` | Tavily 联网搜索 key（`web_search` 工具用，在 https://tavily.com 注册） | 空 |
| `TAVILY_ENDPOINT` / `TAVILY_TIMEOUT` | Tavily 搜索端点 / 超时秒 | 官方 search 端点 / `30` |

`dev/chat.py` 另外读取客户端变量 `AGENT_BASE_URL`、`AGENT_KEY` 和 `AGENT_TIMEOUT`；它们只控制调试客户端，不改变服务端的 `REQUEST_BUDGET`。`AGENT_KEY` 未设时回退到 `AGENT_API_KEY`，`AGENT_TIMEOUT` 的代码默认值为 `900`秒（本地 `.env.example` 预设 `600`秒）。

所有密钥都应放在 `.env`、systemd `EnvironmentFile` 或系统环境变量中，不写进脚本或 JSON。例如 PowerShell 持久化一个用户级变量：
```powershell
[Environment]::SetEnvironmentVariable('PRL_API_KEY','你的key','User')
```

## 运行

依赖用 [uv](https://docs.astral.sh/uv/) 管理（Python 3.12，`uv.lock` 入库）。

### 本地开发

```bash
uv sync                                        # 装依赖（含 ruff 等 dev）
cp .env.example .env                           # 填 DS_API_KEY / AGENT_API_KEY；其他 profile 再填 PRL_API_KEY
uv run uvicorn src.app:app --port 8000 --reload
```

`baseUrl` 为 `http://127.0.0.1:8000/v1`。改依赖后同步 `requirements.txt`：

```bash
uv export --frozen --no-dev --no-hashes --no-emit-project -o requirements.txt
```

### 服务器部署（公网 IP + systemd）

见 **`deploy/README.md`**（部署步骤）与 **`deploy/TESTING.md`**（测试速查）。
要点：`uv sync --frozen --no-dev`、环境变量走 `/etc/sci-writer.env`、
绑 `0.0.0.0`（云服务器走 NAT，公网 IP 不在网卡上）。

> `start.bat` / `start.sh` 里的 cloudflared 内网穿透方案**已不再使用**，
> 现在直接部署到公网 IP。脚本暂时保留，仅供无公网 IP 时临时调试。

### 不用 uv（pip 路径）

```bash
pip install -r requirements.txt
uvicorn src.app:app --host 0.0.0.0 --port 8000
```

## 自测（对照指南 §8）

```bash
BASE="http://127.0.0.1:8000/v1"
KEY="<your-agent-key>"

# 连通 + 凭证
curl -i "$BASE/models" -H "Authorization: Bearer $KEY"

# 非流式（会触发 agent loop，可能调工具）
curl -s -X POST "$BASE/chat/completions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"现在几点"}]}'

# 流式
curl -N -X POST "$BASE/chat/completions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"stream":true,"messages":[{"role":"user","content":"现在几点"}]}'
```

访问根路径 `http://127.0.0.1:8000/` 可看到当前加载的工具列表。

## 便捷调试（`dev/`）

不想每次手敲 curl，用 `dev/` 下的脚本（在项目根目录运行，前面加 `uv run`）：

```bash
uv run python dev/chat.py 现在几点         # 非流式对话
uv run python dev/chat.py -s 北京到天津多远  # 流式：工具调用过程 + 逐字输出
uv run python dev/chat.py -i             # 多轮交互，客户端自动带上历史
uv run python dev/chat.py -m 你是助手 你好  # 带 system 提示（-m 小写 = system）
uv run python dev/chat.py -M deepseek 你好 # 切上游 profile（-M 大写 = profile）
```

> ⚠️ `-m` 和 `-M` 容易记反：**小写 `-m` 是 system 消息，大写 `-M` 是切 profile**。

### 多模型首句延迟基准

服务启动后，可对日常对话、学术检索、学术写作、文献润色四个固定场景运行随机顺序测试。脚本测量响应头、首帧、首个可见反馈、首句和首个正文的延迟，并生成 JSON、CSV 与中文 Markdown 报告；密钥不会写入结果文件。

```bash
# 查看测试场景与执行矩阵，不发请求
uv run python dev/benchmark_first_feedback.py --dry-run

# 推荐正式测试：每个模型 × 场景重复 3 次并消费完整响应
uv run python dev/benchmark_first_feedback.py --repeats 3

# 指定模型或远程服务
uv run python dev/benchmark_first_feedback.py --models deepseek qwen minimax --base http://127.0.0.1:8000/v1

# 只做快速首句测量（旧服务可能在客户端断流后继续后台运行）
uv run python dev/benchmark_first_feedback.py --stop-after-first-sentence
```

默认从 `AGENT_KEY` 或 `AGENT_API_KEY` 读取本服务凭证，结果写入 `reports/benchmarks/`。正式比较建议至少重复 3 次，并在相同网络、相近时间段运行。

抓包日志查看（需服务端 `REQLOG=1`）：

```bash
uv run python dev/reqlog_view.py              # 最近 10 次，带耗时条形图
uv run python dev/reqlog_view.py --probe      # 只看疑似广场探测请求
uv run python dev/reqlog_view.py --slow 5000  # 只看超过探测 5s 红线的
uv run python dev/reqlog_view.py --body       # 打印完整请求/响应体
```

它把一次请求拆成阶段打点（解析 → 附件拉取 → 装载工具 → 上游调用 → 各 SSE 帧），
一眼看出耗时大头。这是唯一能看到平台探测实际请求体的手段。

带空格的句子用引号包起来。`dev/chat.py` 默认连接本地 `http://127.0.0.1:8000/v1`，凭证从 `AGENT_KEY` 或 `AGENT_API_KEY` 读取；可用环境变量覆盖：

```bash
export AGENT_BASE_URL=http://203.0.113.10:8000/v1     # 调服务器实例（示例地址）
export AGENT_KEY=sk-你的key
```

典型调试流程：`uv run uvicorn src.app:app --port 8000 --reload` 起服务 →
访问根路径确认 profile 与工具加载 → `uv run python dev/chat.py -s 你的问题`
看回答与工具调用链。`dev/status.py` 仍保留在仓库，但它仍按旧版单 profile 根接口解析，多 profile 配置下请以根路径 JSON 为准。

MCP 诊断脚本（直连，不经过服务）：
```bash
uv run python dev/probe_aminer.py    # 诊断 AMiner MCP 连接（列工具 + 测试调用）
```

## 扩展工具

agent 内部自主用三类工具。三种工具的接入方式如下：

- **加 builtin 工具**：在 `src/tools.py` 的 `_register_builtin()` 里仿照 `get_time` 加一个 async 函数，注册进 `tool_registry`。适合需要真实运行时数据、又不想起子进程的简单动作。
- **加 skill**：往 `skills/` 放一个 skill（见下节格式），启动时自动被发现。
- **加 MCP server**：编辑 `mcp_servers.json`，加一个 server 条目（见下节格式），重启服务。

### MCP 接入格式（`mcp_servers.json`）

**兼容性与现状**：代码层面对三种 transport 全支持——本地 stdio（拉起子进程，stdin/stdout 通信）、远程 sse、远程 streamable-http，三者统一汇进 `tool_registry`，对 agent_loop 完全透明。**当前 `mcp_servers.json` 只配了远程 server**（aminer 走 sse，firecrawl 走 streamable-http），没有用本地 stdio——因为这几个都有官方托管的 MCP server，配一条 url + key 即可用，省去本机装可执行文件/Python 包的运维成本。要接本地 stdio server（如 filesystem、sqlite 等官方 `@modelcontextprotocol/server-*`）只需在配置里加一条 `command` + `args`，无需改代码。

| transport | 类型 | 字段 | 适用 |
| --- | --- | --- | --- |
| `sse` | 远程 | `url`（+ 可选 `headers`） | 官方托管 MCP（AMiner 等），默认 transport |
| `streamable-http` | 远程 | `url` + `headers`（Bearer 等 HTTP 鉴权） | Firecrawl 等需 HTTP 鉴权的 server |
| `stdio` | 本地子进程 | `command` + `args`（+ 可选 `env`） | 本机装的 MCP server（如 filesystem/sqlite），有 `command` 时自动推断为此类型 |

顶层为 `{"mcpServers": { "<server名>": {...} }}`，与 Claude Code / Desktop 配置一致。每个 server 支持三种 transport：

```jsonc
{
  "mcpServers": {
    // sse + headers（Bearer Token 鉴权）：AMiner 学术搜索
    "aminer": {
      "transport": "sse",
      "url": "https://mcp.aminer.cn/sse",
      "headers": {
        "Authorization": "Bearer ${AMINER_TOKEN}"
      },
      "description": "AMiner 学术搜索"
    },
    // streamable-http（远程 + Bearer 鉴权）：Firecrawl 网页抓取（scrape/map/crawl/extract/search）
    "firecrawl": {
      "transport": "streamable-http",
      "url": "https://mcp.firecrawl.dev/v2/mcp",
      "headers": {"Authorization": "Bearer ${FIRECRAWL_API_KEY}"},
      "description": "Firecrawl 网页抓取（可选）"
    },
    // stdio（本地子进程）：填 command + args
    "filesystem": {
      "transport": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]
    }
  }
}
```

要点：
- **transport 类型**：`sse`（远程，默认）、`streamable-http`（远程，需要 Bearer token 等 HTTP 鉴权时推荐）、`stdio`（本地子进程）。有 `url` 时默认 sse，有 `command` 时默认 stdio。
- **`headers` 可选**：`sse` 和 `streamable-http` 都支持，用于传 `Authorization` 等 HTTP 头。值同样支持 `${ENV_VAR}` 占位符。
- **`${ENV_VAR}` 占位符**：url/headers/command/args 里的 `${AMINER_TOKEN}` 会替换成环境变量值，**避免 key 明文写配置**。未设的环境变量替换为空并告警。设环境变量（PowerShell 持久化）：
  ```powershell
  [Environment]::SetEnvironmentVariable('AMINER_TOKEN','你的AMiner令牌','User')
  ```
- **`description` 可选**，仅作注释。
- **临时禁用**某个 server：加 `"_enabled": false`。
- 启动后日志会打印 `[tools] MCP server「<名>」已连接，提供 N 个工具`，root 接口也会列出工具（命名 `mcp__<server>__<tool>`）。
- 向后兼容旧数组格式 `[{...}, ...]`，但推荐用 `mcpServers` 对象格式。

### Skill 接入格式

skill 放 `skills/` 目录（自带）或 `SKILLSHUB_DIR` 指向的外部库（共享），支持两种格式：

**单文件式**（简单，`skills/学术写作.md`）：
```markdown
---
name: 学术写作
description: 撰写或修改学术论文时使用。
---
（正文即加载到上下文的指令）
```

**目录式**（可带脚本，`skills/get-weather/SKILL.md`）：
```
get-weather/
├── SKILL.md          带 frontmatter（name/description）
└── scripts/          可选，放可执行的 Python 脚本
    └── get_weather.py
```

要点：
- frontmatter 至少有 `name`（缺失则用目录名/文件名）。`description` 建议写清触发场景，帮上游 LLM 判断何时用。
- 同名冲突（如两个 skill 都声明 `name: get-weather`）：靠前的路径优先，后者回退用目录名注册。
- 带 `scripts/` 的 skill：agent 先 `use_skill(name)` 加载 SKILL.md 指令，再用 `run_skill_script(skill, script, args)` 执行脚本拿真实数据。
- skill 脚本以当前用户权限在 skill 目录下执行，依赖（如 `requests`）需自行装好（`requirements.txt` 已含 `requests`）。

## 复用外部 skill 库（如 soda-skillhub）

共享已有 skill 库而不拷贝：设环境变量 `SKILLSHUB_DIR` 指向 skill 库根目录，加载器会扫描该路径下所有目录式/单文件 skill，连同自带 `skills/` 一起注册：

```powershell
[Environment]::SetEnvironmentVariable('SKILLSHUB_DIR','C:\Users\你\soda-skillhub\skills','User')
```
重启服务即可。自带 `skills/` 优先于外部库（同名时）。

## 参与贡献

欢迎通过 Issue 和 Pull Request 参与改进。开始前请阅读：

- [贡献指南](CONTRIBUTING.md)：开发环境、测试命令和 PR 要求；
- [安全策略](SECURITY.md)：私密报告安全漏洞；
- [社区行为准则](CODE_OF_CONDUCT.md)：协作行为约定；
- [更新日志](CHANGELOG.md)：公开版本的重要变化；
- [第三方声明](THIRD_PARTY_NOTICES.md)：随仓库分发的字体等第三方内容。

本地提交前至少运行：

```bash
uv sync --frozen
uv run python -m unittest discover -s tests -v
uv run ruff check --select E9,F63,F7,F82 .
```

请从最新 `main` 创建主题分支并通过 Pull Request 合并。不要提交真实 API key、服务器地址、用户内容、请求日志或未获授权的材料。

## 许可证

项目代码按 [Apache License 2.0](LICENSE) 发布。仓库内置字体使用 SIL Open Font License 1.1，详见[第三方声明](THIRD_PARTY_NOTICES.md)。

---

## 实现原理与概念

> 以下章节为原理性讲解，不影响日常使用。想理解工具系统怎么运转、MCP 怎么起作用、启动脚本为什么是两个进程，再往下读。

### 三类工具的注册逻辑

三类工具在 `src/tools.py` 里统一汇进全局 `tool_registry`（每项 `{name, spec, handler}`）。启动时 `init_tools()` 仍按固定顺序完整注册 handler：`_register_builtin()` → `_register_skills()` → `mcp_manager.connect_all()`；agent loop 只把当前意图相关的 schema 发给模型，需要额外能力时由轻量的 `load_toolset` 在下一轮展开，因此精简 prompt 不会删除工具执行能力。

1. **builtin 工具**：内置 Python 函数工具，启动时静态注册。每个工具就是「定义一个 `async def handler(args: dict) -> str` + `tool_registry.append({...})`」，spec 用 OpenAI function-calling 格式，handler 直接在进程内跑。当前注册 10 个：`get_time`、`run_skill_script`、`write_file`、`generate_file`、`list_files`、`list_attachments`、`read_file`、`check_readiness`、`web_search`、`search_paper_smart`。其中 `generate_file` 渲染 PDF/DOCX/PPTX/XLSX，`web_search` 走 Tavily，`search_paper_smart` 走 AMiner REST。阻塞调用（HTTP、文档渲染）统一用 `asyncio.to_thread(...)` 包，不卡事件循环；产物文件走 `_record_produced_file` 记账，由 `app.py` 结尾 `pop_produced_files()` 取出挂附件。
2. **skill 工具**：`skills/*.md` 指令文件，**不预注册成一个个独立工具**，而是启动时只注册**一个** `use_skill` 工具。`_load_skills()` 扫描 `SKILL_DIRS`（自带 `skills/` + `SKILLSHUB_DIR` 外部库），支持目录式（`<skill>/SKILL.md`，可带 `scripts/*.py`）和单文件式（`<name>.md`）两种格式，解析 frontmatter 拿 name/description，结果缓存进 `_SKILLS_CACHE`。执行 = 调 `use_skill(name)` 把该 skill 的正文 `body` 注入上下文，让模型按指令行动（不是跑代码，是塞指令）。工具 schema 只包含名称和截短描述，完整正文始终按需加载；目录总长度受 `SKILL_CATALOG_BUDGET` 限制。带 `scripts/` 的 skill 加载时会提示用 `run_skill_script` 跑脚本拿真实数据。
3. **MCP 工具**：作为 MCP 客户端连外部 MCP server，**运行时从对端动态拉取**工具列表后逐个注册——数量和内容由对端决定，代码里不写死。每个 MCP server 连上后把它暴露的所有工具逐个 append 进 `tool_registry`，工具名加前缀 `mcp__<server>__<tool>` 防与 builtin/skill 重名；MCP 的 `input_schema`/`inputSchema` 转成 OpenAI function parameters（1.x/2.x 都兼容）；handler 是捕获 `session` + 原始工具名的闭包，执行时 `session.call_tool(...)` 调对端并把返回的 text content 拼成字符串。单个 server 连接失败用 `except BaseException` 兜底（CancelledError 继承 BaseException 会穿透 `except Exception`，会拖垮整个 `connect_all`），不影响其他 server 加载。配置见 `mcp_servers.json`，支持本地 stdio / 远程 sse / 远程 streamable-http 三种 transport（详见上文「MCP 接入格式」）。

三类工具的 handler 仍完整保存在 `tool_registry`。`infer_initial_tool_groups()` 按用户意图选择首轮组，`build_tool_specs(active_names, include_loader=True)` 只发送相关 schema；漏判时模型可调用 `load_toolset` 加载 `skills`、`readiness`、`files`、`documents`、`literature_search`、`literature_details`、`web_search`、`web_pages`、`utility` 或 `all`。实际调用仍由 `execute_tool_call()` 按 name 路由。

| | builtin | skill | mcp |
| --- | --- | --- | --- |
| 注册时机 | 启动时静态 append | 启动时注册 1 个 `use_skill` 入口 | 启动时连 server 后动态 append N 个 |
| handler 形态 | 进程内 Python 函数 | 返回指令文本注入上下文 | 闭包调远端 `session.call_tool` |
| 工具数量 | 代码静态注册 10 个 | 1 个入口 + cache 里 N 个 skill | 由对端 server 决定 |
| 命名 | 裸名（如 `get_time`） | 裸名（`use_skill`） | `mcp__<server>__<tool>` |
| 单个失败影响 | 不会（同步注册） | 不会 | 单 server 崩不影响其他 |

### MCP 协议与 MCP SDK

**MCP（Model Context Protocol，模型上下文协议）** 是 Anthropic 提出的开放标准，目的是让"大模型调外部工具"这件事有个统一接口——不管工具是 AMiner 提供的还是 Firecrawl 提供的、跑在云端还是本地，agent 都用同一套协议去发现、去调用，不用每个工具写一套对接代码。类比 USB 标准（任何鼠标键盘插上都能用）或 LSP（任何编辑器都能对接任何语言服务器）。协议基于 JSON-RPC 2.0，规定了 `initialize`（握手）、`tools/list`（列工具）、`tools/call`（调工具）等 method。

**MCP SDK** 就是这个协议的官方 Python 客户端实现（`uv.lock` 当前锁定 `mcp==2.0.0`）。它干两件事：① 用某种 transport（stdio/sse/streamable-http）和 MCP server 建立一条持久会话 `ClientSession`；② 把"列出工具""调用工具"这些操作按 MCP 协议编码、通过 transport 收发，你不用管底层字节。你的代码只管 `session.call_tool(名字, 参数)`，SDK 负责编解码、传输和超时处理。

`src/tools.py` 里的 import：
```python
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client            # 本地子进程 transport
from mcp.client.sse import sse_client                # 远程 SSE transport
from mcp.client.streamable_http import streamable_http_client  # 远程 HTTP transport
from mcp.shared._httpx_utils import create_mcp_http_client
```
标准安装中 `mcp` 是 `pyproject.toml` 声明的正式依赖。代码仍用 `try` 导入做降级保护：若环境不完整导致导入失败，`_MCP_AVAILABLE = False`，`connect_all` 跳过 MCP，builtin/skill 仍可运行。

**起作用的两个阶段：**

**阶段一：启动时建会话 + 发现工具**（`MCPManager._connect_one`）
```
mcp_servers.json 里某条配置
  → 选 transport（sse/stdio/streamable-http）
  → 建 transport：read, write = await ctx.__aenter__()   （两条字节流，负责收发）
  → 建 session：session = ClientSession(read, write)
  → 握手：await session.initialize()                     （SDK 发 initialize 请求）
  → 发现工具：tools_resp = await session.list_tools()    （SDK 发 tools/list，server 回工具元信息）
  → 逐个注册：对每个工具建一个闭包 handler 存进 tool_registry
```
关键在 `list_tools`：**工具列表不是代码写死的，是运行时从 server 拉的**。这就是为什么 aminer 与 firecrawl 给出的工具数量不同，代码完全一样，只是连了不同 server。

**阶段二：实际调用工具**（`MCPManager._register_mcp_tool` 里的 handler 闭包）

当上游 LLM 决定调一个 MCP 工具时，链路如下：
```
① LLM 返回 tool_call: {name: "mcp__aminer__search_paper", arguments: {query:"CO2RR 铜催化剂"}}
② app.py agent_loop 收到，调 execute_tool_call("mcp__aminer__search_paper", {...})
③ execute_tool_call 在 tool_registry 线性查找，找到那个 handler
④ handler 是 _register_mcp_tool 里建的闭包，捕获两样东西：
     - session（启动时建好的持久会话，复用不重建）
     - mcp_tool.name（原始工具名 "search_paper"，去掉前缀）
⑤ 【MCP SDK 真正干活】result = await session.call_tool("search_paper", {...})
     SDK 把这翻译成 JSON-RPC 请求：
       {"jsonrpc":"2.0","method":"tools/call",
        "params":{"name":"search_paper","arguments":{...}}}
     通过 sse 那条 transport 发给 AMiner server，server 执行检索后返回结果
⑥ handler 从 result.content 取 text 拼成纯字符串返回
⑦ execute_tool_call 把字符串塞回 messages 当 tool 结果
⑧ 下一轮发给 LLM，LLM 拿着结果继续对话
```

**几个关键点：**
- **SDK 是协议翻译层**：代码只写 `session.call_tool(名字,参数)`，SDK 负责编码成 JSON-RPC、走 transport、收响应、解码成 Python 对象，全程不碰网络字节。
- **transport 是可插拔抽象**：不管 stdio/sse/streamable-http，上层都是同一个 `ClientSession.call_tool`。三种 transport 的 handler 代码一模一样，差别只在 `_connect_one` 建连接那几行。
- **session 持久复用**：启动时建一次，之后所有调用复用这条 session，不会每次调工具都重连。生命周期挂在 `self._contexts` 防 GC，服务退出时 `close()` 统一收掉。
- **结果统一成 text**：MCP 工具返回 `content` 列表（可能含 text/image/resource 多种类型），handler 只取 text 拼成字符串——当前 agent loop 给上游 LLM 的 tool 结果只支持文本。若某 MCP 工具返回图片，这里会丢掉（目前没处理 image 类型）。

一句话总结：MCP SDK 让这个 agent 用统一方式对接任意 MCP server——启动时 `list_tools` 拉工具清单注册成自己的工具，调用时 `call_tool` 让 SDK 走 transport 把请求按 JSON-RPC 发给远端 server 执行，业务代码全程不碰协议细节和具体 transport。

### 启动脚本原理（`start.bat` / `start.sh`）

> 两个脚本中的 `PRL_BASE_URL`/`PRL_MODEL`/`PRL_API_KEY` 只在仓库没有可用的 `profiles.json` 时作为单 profile 兜底；当前仓库存在 `profiles.json`，实际默认上游以该文件的 `default` 为准。

#### 为什么需要"两个进程"

把笔记本变成公网可访问的服务，需要两个**互相独立**的程序同时运行：

| 进程 | 程序 | 作用 |
| --- | --- | --- |
| ① 本地服务 | `uvicorn` + `src/app.py` | 在本地 `127.0.0.1:8000` 监听请求、跑 FastAPI 代码、返回 OpenAI 兼容响应 |
| ② 内网穿透 | `cloudflared` | 向 Cloudflare 申请公网域名，把流量转发到本地 8000 |

完整链路：

```
清小搭广场网关  ──HTTPS──▶  cloudflared 公网域名  ──隧道──▶  127.0.0.1:8000  ──▶  FastAPI(src/app.py)
```

#### 脚本步骤（以 start.sh 为例）

1. **检查环境**：Python、依赖、cloudflared，缺则提示装。
2. **后台起 uvicorn**：`python -m uvicorn src.app:app --port 8000 &`。
3. **等 2 秒**：让本地服务先监听上端口。
4. **前台起 cloudflared**：`cloudflared tunnel --url http://127.0.0.1:8000`，打印公网地址。
5. **轮询日志**抓出公网地址写进 `public_url.txt`。
6. **Ctrl+C 收尾**：`trap cleanup` 把 uvicorn 一并 kill 掉。

#### cloudflared quick tunnel 的特点

quick tunnel 模式：免账号、免配置，启动即得随机域名 `https://xxxx.trycloudflare.com`。代价：
- **临时域名**：每次重启都变，正式上架需改 named tunnel 拿固定域名（见 `guide/NAMED_TUNNEL_SETUP.md`）；
- **无 SLA**：仅适合联调/试聊，生产建议部署到云主机。
