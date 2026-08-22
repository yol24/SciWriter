---
name: LaTeX写作
description: 用 LaTeX 撰写或修改论文时使用——文档类与模板选择、导言区配置、数学排版、图表与交叉引用、参考文献、常见编译错误排查。用户提到 LaTeX、TeX、要 .tex 源码、要把稿子转成 LaTeX、或给的附件是 .tex 文件时加载。仅写 Markdown/Word 时不要加载。
---

# LaTeX 写作 skill

你已加载「LaTeX 写作」指令。以下是撰写与修改 LaTeX 稿件的规范。
写作内容本身（结构、语体、各章节写法）以「学术写作」skill 为准，
本 skill 只管**用 LaTeX 正确地把内容排出来**。

## 先确认三件事

1. **投稿目标**——有模板（期刊/学位论文）就用模板的 `.cls`，
   没有模板再考虑标准文档类。不要自创格式对抗模板
2. **编译引擎**——模板或中文内容决定：
   - 纯英文 + 常规数学 → pdfLaTeX
   - **中文一律 XeLaTeX**（`ctex` 宏包）或 LuaLaTeX，pdfLaTeX 编不了中文
   - 模板说明书写明引擎时以说明为准
3. **用户要什么**——完整可编译的 `.tex`、还是只要某个片段
   （一段、一个表格、一个公式）。只要片段就别包 `\documentclass` 壳

## 文档骨架

```latex
\documentclass[12pt, a4paper]{article}   % 期刊有模板时换 \documentclass{模板名}
\usepackage[UTF8]{ctex}                  % 中文必加（XeLaTeX）；纯英文稿删掉这行
\usepackage{amsmath, amssymb, bm}        % 数学
\usepackage{graphicx}                    % 插图
\usepackage{booktabs}                    % 三线表
\usepackage{xcolor}                      % 颜色（hyperref 混色语法依赖它，见下）
\usepackage[colorlinks=true, linkcolor=blue, citecolor=green, urlcolor=blue]{hyperref}

\title{...}\author{...}\date{...}

\begin{document}
\maketitle
\begin{abstract}...\end{abstract}
\section{引言}
...
\end{document}
```

⚠️ **hyperref 的颜色参数只用纯色名**（`blue`/`red`/`green` 等 19 个基础色）。
`blue!70!black` 这类混色写法属于 `xcolor`，`hyperref` 默认只加载基础版 `color`，
不认混色——会连报几十个 `Undefined color` 编译错误（清小搭实测踩过）。

要点：

- **宏包按需加载**，不要把记得名字的全塞进导言区；
  `hyperref` 一般放最后（与多数宏包有加载顺序要求）
- 学位论文用学校官方模板，**不要**用 article 手搓封面和声明页
- 期刊投稿：从期刊官网下模板，`elsarticle`（Elsevier）、
  `IEEEtran`（IEEE）、`revtex`（APS）等

## 数学排版

这是 LaTeX 的核心价值，也是最常错的地方：

- 行内公式 `$...$`，独立公式 `\[...\]` 或 `equation` 环境。
  **不要用 `$$...$$`**（amsmath 已弃用，间距处理不对）
- 重要公式才编号（`equation`），被引用是编号的唯一理由；
  一串推导用 `align`，只有最后一行编号：`\nonumber` 或 `\notag`
- **多字母物理量必须整体斜体一次**：`$FE$` 而不是 `$F E$`；
  单位、缩写、化学式、文字说明用直立体：
  - 单位：`$\mathrm{mA\,cm^{-2}}$` 或 `\si{mA.cm^{-2}}`（siunitx）
  - 化学式：`\mathrm{CO_2}`（下标 2 是组成，不是变量）
  - 文字下标：`$E_{\mathrm{onset}}$` 而不是 `$E_{onset}$`
    （onset 会被排成 o·n·s·e·t 五个变量相乘）
- 向量/矩阵加粗用 `\bm{}`（bm 宏包），`\mathbf{}` 对希腊字母无效
- 长公式拆行用 `align` 或 `multline`，二元运算符放行**首**
  （`+`/`-` 带到下一行开头），不从运算符后断开
- `\left(...\right)` 会按内容自动调高度，但**跨行会失效**；
  定界符尺寸固定场景用 `\bigl \bigr` 系列手动控制
- 微分号直立体 `\mathrm{d}x`，函数名用 `\sin \cos \ln \max`
  而不是 `$sin$`（后者排成 s·i·n）

## 图表

- 图：`\includegraphics[width=0.8\linewidth]{figs/xxx.pdf}`
  用 `\linewidth` 而不是写死厘米数；矢量图优先 PDF/SVG 转 PDF，
  截图/照片才用 JPG/PNG
- 表：**三线表**是学术默认，用 `booktabs`：

  ```latex
  \begin{table}[htbp]
    \centering
    \caption{催化剂性能对比}
    \label{tab:performance}
    \toprule
    催化剂 & 电位 (V vs. RHE) & FE (\%) \\
    \midrule
    Cu foil & $-0.9$ & 62.3 \\
    Cu/NC  & $-0.8$ & 92.3 \\
    \bottomrule
  \end{table}
  ```

  不要竖线（`|`），不要 `hline` 凑三线表
- 浮动体 `[htbp]` 全给，让 LaTeX 自己找位置；
  **永远不要用 `[H]`` 强制定位**（除非模板强制），更不要把
  `\caption` 放在表格上方写成图注位置
- **图注在图下，表注在表上**，期刊普遍如此

## 交叉引用

- `\label` 紧跟在 `\caption` 之后（表格放在 `\caption` 与内容之间会错号），
  引用用 `\ref`（图/表/节号）和 `\eqref`（公式，自动带括号）
- label 命名带类型前缀：`fig:xxx`、`tab:xxx`、`eq:xxx`、`sec:xxx`
- 交叉引用需要编译两遍才收敛，**"?? 出现在 PDF 里 = 再编译一遍**，
  不是内容错了

## 参考文献

- 用 `biblatex` 或 `natbib` + `.bib` 文献库，**不要手写
  `\bibitem` 列表**（改动一处全要重排）
- 引用命令看模板要求：数字制 `\cite{}`，作者-年份制
  `\citep{}` / `\citet{}`（natbib）
- `.bib` 条目必须真实可查。**绝不编造 bibkey 之外的内容**——
  顺手生成一条「看起来像真的」期刊卷期页码，比缺引用严重得多。
  不确定就留占位并在文末说明，或用检索工具核实
- DOI/页码缺就空着，**不要填 `0` 或编一个**

## 中文稿专项

- `\usepackage[UTF8]{ctex}` + XeLaTeX；字体、行距、首行缩进
  交给 ctex 处理，不要手动 `\setlength{\parindent}{2em}` 之类微调
  除非模板缺失
- 中文标点用全角；中西文混排时 ctex 自动加间距，不要手动敲空格
- 学位论文章节 `% 1.1` 层级深，用 `ctexbook` + 学校模板

## 常见编译错误速查

| 报错关键词 | 原因与解法 |
| --- | --- |
| `Undefined control sequence` | 宏包没加载（命令来自哪个宏包去查）或命令拼错 |
| `Missing $ inserted` | 数学命令出现在正文模式，检查 `_` `^` `&` `%` 是否裸用；`%` 是注释符，百分数写 `\%` |
| `Runaway argument` | 某个 `{` 或 `\begin{...}` 没闭合 |
| `Float too large` | 图/表超出版心，缩 `width` 或拆分 |
| `Label(s) may have changed` | 提示再编译一遍，正常现象 |
| `Undefined color 'x!y!z'` | 混色语法要 `xcolor`，hyperref 默认只带 `color`；加 `\usepackage{xcolor}` 或改用纯色名 |
| 中文显示方块/乱码 | 没用 XeLaTeX，或编码不是 UTF-8 |

**改错原则：一次只改一处再编译**。LaTeX 报错有连锁性，
第一个错误后面往往全是被它带出来的。

## 输出要求

- **默认返回 `.tex` 源码文本**（Markdown 代码块包裹），
  并说明用什么引擎编译（XeLaTeX/pdfLaTeX）
- 用户要文件时：`.tex` 本质是文本，`generate_file` 以 `.tex` 后缀写出即可；
  同时提醒用户 `.tex` 需在本地/Overleaf 编译成 PDF，
  **本服务不产出编译后的 PDF**
- 篇幅超过一屏的完整骨架，建议同时生成 `.tex` 文件方便用户直接下载
- 片段任务（只要一个公式/表格）直接给片段，不要套 `\documentclass` 壳
- 不确定模板、引擎要求时先问，别猜着写一版让用户白编译
