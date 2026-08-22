"""
文档生成渲染器：把结构化内容渲染成二进制文件字节。

供 tools.generate_file 工具调用，产出 pdf/docx/pptx/xlsx，再走 write_file 同款
「写盘 → 记 _PRODUCED_FILES → 挂 x_soda.attachments」管道（见 tools.py）。

PDF 中文用打包进仓库的 Noto Sans CJK SC（src/assets/）。
  - Regular + Bold 两个 OTF；Bold 让标题与 **加粗** 真正加粗。
  - 无真斜体；本项目也不解析 *italic*（单星号是化学吸附态记号，见 _INLINE_RE）。
docx/pptx/xlsx 不需自带字体，写中文由打开软件渲染。

四种渲染器均接受「最小 Markdown / 结构化数据」，返回 bytes：
  render_pdf(markdown)            markdown 字符串
  render_docx(markdown)          markdown 字符串（数学公式支持 $...$ / $$...$$）
  render_pptx(slides)            [{title, bullets:[str], notes?}]
  render_xlsx(sheets)           [{name?, rows:[[cell]]}]
"""
from __future__ import annotations

import io
import os
import re
from functools import lru_cache
from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "assets"
# 用 TTF（由 Noto Sans CJK SC OTF 转换而来）：fpdf2 对 TTF 子集化会正确生成
# ToUnicode CMap，文本可被复制/提取；OTF(CFF) 子集化会丢 ToUnicode 导致提取乱码。
NOTO_REG = ASSETS / "NotoSansCJKsc-Regular.ttf"
NOTO_BOLD = ASSETS / "NotoSansCJKsc-Bold.ttf"
NOTO_NAME = "NotoSansCJKsc"


# --------------------------------------------------------------------------- #
# 学术排版规范化（仅 docx，见模块文档）
#
# 三条变换，都只动字符与 run 属性，不改词句——属于渲染层的确定性规则，
# 不交给模型做（「记得输出全角引号」是概率性的，实测靠不住）。
#
#   1. 中文 → 全角弯引号 “” ‘’
#   2. 英文 → 半角弯引号 + 所有格 ' → ’
#   3. Unicode 上下标（CO₂、cm⁻²）→ Word 原生上下标 run
#   4. 显式 LaTeX 数学公式（$...$ / $$...$$）→ Word 原生 OMML 公式对象
#
# 第 3、4 条是刻意并存的两条路径：普通化学式/单位仍走文字 run，只有显式加了
# 数学定界符的内容才变成公式对象。不要把 CO₂、cm⁻² 自动猜成数学公式。
#
# ⚠️ 只作用于 render_docx。render_pdf/pptx/xlsx 保持原样，所以同一份 markdown
# 生成的 docx 有弯引号、pdf 是直引号——已确认可接受（docx 是主交付形态）。
# --------------------------------------------------------------------------- #
_CJK_RE = re.compile(r"[一-鿿]")
# 判定语言时只数「有意义的字符」：CJK + ASCII 字母。数字、标点、空格不计入，
# 否则一篇公式和数据密集的中文稿会被大量数字稀释成「英文」。
_LANG_COUNT_RE = re.compile(r"[一-鿿]|[A-Za-z]")
# CJK 占比超过它即判中文。取 0.08 而非 0.5：中文学术稿混大量英文术语、化学式、
# 仪器型号是常态；反过来纯英文稿的 CJK 占比几乎是 0，不会误判。
#
# 0.08 是量出来的，不是拍的。实测几类真实句子的 CJK 占比：
#   术语最密的中文句（「本文用 flow cell 测试了 Faradaic efficiency…」）  0.149
#   中文重术语句（in-situ Raman / operando XAS / Cu(100) facet）        0.157
#   英文正文夹一句中文注释                                              0.007
#   英文正文夹一个中文短语（「见图一」）                                 0.043
# 初版取 0.15 正好压在中文那一侧的下沿（0.149 判成了英文）。0.08 落在
# 0.043 与 0.149 之间的空档里，两侧各留约一倍余量。
#
# ⚠️ 中英混排本来就无法靠字符占比可靠区分——这是 lang 参数存在的理由。
# 模型刚写完正文，显式传 zh/en 永远比这里的统计准。
_ZH_THRESHOLD = 0.08
# 参考文献条目：行首 [1] / 1. / (1)。中文论文的参考文献常整条是英文，
# 若跟着全篇判中文会把英文标题里的引号改成全角——这是唯一值得开的逐行例外。
_REF_LINE_RE = re.compile(r"^\s*(?:\[\d+\]|\(\d+\)|\d+[.、])\s")


def detect_lang(markdown: str) -> str:
    """整篇判一次语言，返回 'zh' / 'en'。

    整篇一个风格是排版规范的基本要求：逐段判会让同一份文档里引号风格分裂，
    比全判错更难看。
    """
    chars = _LANG_COUNT_RE.findall(markdown or "")
    if not chars:
        return "en"
    cjk = sum(1 for c in chars if _CJK_RE.match(c))
    return "zh" if cjk / len(chars) >= _ZH_THRESHOLD else "en"


def _line_is_english(line: str) -> bool:
    """整行几乎不含中文 → 该行按英文规则处理（引号风格 + 字体宽度）。

    ⚠️ 早先这里只认「参考文献行」（行首 [1] / 1.），把普通英文句子漏了：
    中文文档里插一句 `The "tandem effect" and Faraday's law` 会被当中文行，
    结果引号被排成全角（英文句里看着突兀）。所有格撇号现已由 `_curl_quotes`
    跨语言保护，不再依赖这个逐行语言判定。

    判据放宽成「整行 CJK 占比 < 5%」，不再要求它是文献条目。文献行本来
    就满足这条，是它的子集。阈值比 detect_lang 的 0.08 更严：单行样本小，
    夹一个中文词就该算中文行，宁可保守。
    """
    chars = _LANG_COUNT_RE.findall(line)
    if not chars:
        return False
    cjk = sum(1 for c in chars if _CJK_RE.match(c))
    return cjk / len(chars) < 0.05


# 中英文用的是同一批 Unicode 码位（U+201C/201D/2018/2019），区别只在字体渲染
# 的宽度——所以两种语言的替换目标其实相同，真正的差异是英文多一条所有格规则。
_LDQUO, _RDQUO, _LSQUO, _RSQUO = "“", "”", "‘", "’"

# ⚠️ 「中文用全角弯引号」在**字符层面无法实现**，必须靠字体。
#
# 这四个码位的 East Asian Width 属性是 **A（Ambiguous，歧义宽度）**——按定义，
# 宽度不由字符决定，而由渲染时用的字体决定。真正 Fullwidth 的引号码位只有
# U+FF02 之类的**直**引号，没有全角弯引号，所以「换个更宽的码位」这条路不存在。
#
# Word 给每个 run 存三个字体槽：w:ascii（西文）、w:hAnsi（高位西文）、
# w:eastAsia（东亚）。遇到歧义宽度字符时查 eastAsia 槽：
#
#   eastAsia="SimSun"  → 用中文字体渲染 → 引号全角 ✅
#   eastAsia 缺失      → 退回西文字体   → 引号半角窄形 ❌
#
# 而 python-docx 的 `run.font.name = X` **只写 ascii + hAnsi 两个槽**
# （已实测确认），eastAsia 永远是空的——正是从 PDF/网页/EndNote 粘贴文献标题
# 进 Word 时常见的那种残缺 run。所以必须绕过 font.name 直接补 w:eastAsia。
#
# 字体名可用环境变量覆盖。默认中文宋体 + 西文 Times New Roman——中文期刊投稿
# 与英文期刊排版的通行组合。字体在阅读端不存在时 Word 会自行回退，不报错，
# 但全角效果可能失效——这是选具体字体名的固有代价。
DOCX_EASTASIA_FONT = os.environ.get("DOCX_EASTASIA_FONT", "SimSun")
DOCX_ASCII_FONT = os.environ.get("DOCX_ASCII_FONT", "Times New Roman")
# 中文文档的东亚语言上下文，决定歧义宽度字符走哪个字体槽
_EA_LANG_ZH = "zh-CN"


def _set_run_fonts(run, east_asia: str | None = None,
                   ascii_font: str | None = None,
                   ea_lang: str | None = None) -> None:
    """给一个 run 显式钉死三个字体槽（ascii / hAnsi / eastAsia）。

    三槽都写，是因为只写 eastAsia 会留下「中文宋体、西文随文档默认」的
    半吊子状态；而中英混排的学术稿里，西文字体不确定同样难看。

    ea_lang 传了（中文文档）额外做两件事：

      w:hint="eastAsia"  ← **决定性的那个**。歧义宽度字符（引号）走 ascii 槽
                            还是 eastAsia 槽，由它说了算。没有它，前面把
                            eastAsia 填成 SimSun 也没用，Word 照走 Times。
      w:lang w:eastAsia  ← 语言上下文，影响拼写检查/断行等，顺带钉一致。
    """
    from docx.oxml.ns import qn

    # 裸 run 的 rPr 是 None（实测），get_or_add_* 会按需建出 rPr 与 rFonts，
    # 不能假设它们已存在。
    rpr = run._element.get_or_add_rPr()
    rf = rpr.get_or_add_rFonts()
    rf.set(qn("w:eastAsia"), east_asia or DOCX_EASTASIA_FONT)
    ascii_name = ascii_font or DOCX_ASCII_FONT
    rf.set(qn("w:ascii"), ascii_name)
    rf.set(qn("w:hAnsi"), ascii_name)
    if ea_lang:
        rf.set(qn("w:hint"), "eastAsia")
        el = rpr.find(qn("w:lang"))
        if el is None:
            el = rpr.makeelement(qn("w:lang"), {})
            rpr.append(el)
        el.set(qn("w:eastAsia"), ea_lang)


def _set_doc_defaults(doc, east_asia: str | None = None,
                      ascii_font: str | None = None) -> None:
    """把字体钉进 styles.xml 的 docDefaults —— **全文档兜底**。

    ⚠️ 这一层比逐 run 设置更根本，是中文字体「同一行里都不一致」的真正病根。
    python-docx 默认模板的 docDefaults 长这样：

        <w:rFonts w:asciiTheme="minorHAnsi" w:eastAsiaTheme="minorEastAsia" .../>

    全是**主题引用**而非具体字体名，而默认主题里 minorEastAsia 通常是**空的**。
    于是每个汉字都走 Word 自己的「字体回退」——回退结果取决于该字符在当前西文
    字体里有无字形、系统装了哪些中文字体，所以**同一行不同汉字落到不同字体上**。

    解法：删掉 *Theme 属性（留着会与具体字体名冲突，Word 优先认 theme），
    换成写死的字体名。这样即使某个 run 漏设，也有确定的兜底。

    ⚠️ 同时要改 `w:lang` 的 eastAsia —— 见 _set_east_asian_lang，
    光有字体不够，弯引号照样是半角。
    """
    from docx.oxml.ns import qn

    ea = east_asia or DOCX_EASTASIA_FONT
    an = ascii_font or DOCX_ASCII_FONT
    dd = doc.styles.element.find(qn("w:docDefaults"))
    if dd is None:
        return
    rpr_default = dd.find(qn("w:rPrDefault"))
    if rpr_default is None:
        return
    rpr = rpr_default.find(qn("w:rPr"))
    if rpr is None:
        return
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        return
    _rewrite_rfonts(rf, ea, an)

    # 各级标题样式**自带一份主题字体**（Heading N 里是 majorEastAsia），
    # 优先级高于 docDefaults。逐 run 设置本已盖过它们，但样式里留着主题引用，
    # 用户在 Word 里改标题或新起一段时又会退回不确定的回退字体——一并清掉。
    for st in doc.styles:
        el = getattr(st, "element", None)
        if el is None:
            continue
        srpr = el.find(qn("w:rPr"))
        if srpr is None:
            continue
        srf = srpr.find(qn("w:rFonts"))
        if srf is not None:
            _rewrite_rfonts(srf, ea, an)


def _set_east_asian_lang(doc, lang_code: str = "zh-CN") -> None:
    """把 docDefaults 的 `w:lang w:eastAsia` 改成中文。

    ⚠️ **更正**：曾以为这是全角引号的决定性开关，实测**不是**。只设 zh-CN
    而不设 `w:hint`，引号仍然是半角（已验证）。真正决定歧义宽度字符走哪个
    字体槽的是 `w:rFonts` 上的 **`w:hint="eastAsia"`**，见 _set_run_fonts。

    本函数保留：语言上下文影响拼写检查、断行、以及用户后续在 Word 里编辑时
    新输入字符的字体归属，设成 zh-CN 仍然是对的，只是**不足以**产生全角。

    排查记录（免得下次再绕）：U+201C 在 SimSun 里的字形宽度实测是 1.00 em
    （与汉字同宽），所以「引号窄」一定意味着它**没走 SimSun**，
    而不是 SimSun 里的引号本身就窄。
    """
    from docx.oxml.ns import qn

    dd = doc.styles.element.find(qn("w:docDefaults"))
    if dd is None:
        return
    rpr_default = dd.find(qn("w:rPrDefault"))
    if rpr_default is None:
        return
    rpr = rpr_default.find(qn("w:rPr"))
    if rpr is None:
        return
    el = rpr.find(qn("w:lang"))
    if el is None:
        el = rpr.makeelement(qn("w:lang"), {})
        rpr.append(el)
    el.set(qn("w:eastAsia"), lang_code)


def _blacken_heading_colors(doc) -> None:
    """把各级标题样式的字色改成黑色 —— 学术稿件不用彩色标题。

    ⚠️ 病根在 python-docx 的默认模板，不在我们的代码。它自带的 styles.xml
    里各级标题都引用 Office 主题的 accent1（蓝）：

        Heading1  <w:color w:val="365F91" w:themeColor="accent1" w:themeShade="BF"/>
        Heading2  <w:color w:val="4F81BD" w:themeColor="accent1"/>
        Heading3  <w:color w:val="4F81BD" w:themeColor="accent1"/>
        Title     <w:color w:val="17365D" w:themeColor="text2"  w:themeShade="BF"/>

    这也解释了「**部分**小标题是蓝色」的观感：H1 是深蓝 365F91，
    H2/H3 是亮蓝 4F81BD，H7/H9 反而是灰黑 404040——本来就不是一个色，
    所以看上去只有一部分发蓝。

    ⚠️ **必须连 `w:themeColor` / `w:themeTint` / `w:themeShade` 一起删。**
    与 _rewrite_rfonts 里的 *Theme 属性同一个坑：主题引用和具体色值并存时
    **Word 优先认主题**，只把 `w:val` 改成 000000 而留着 themeColor，
    在 Word 里打开依然是蓝的（XML 看着已经是黑的，渲染却不是——
    又一个「XML 断言不足以验收渲染」的例子）。

    覆盖所有 style（不只 Heading N）：Title / Subtitle / 各级 TOC 标题
    同样引用主题色。段落正文本来就是自动色（黑），不受影响。

    保留超链接样式的蓝色——那是功能性配色，学术稿件里也惯例如此。
    """
    from docx.oxml.ns import qn

    for st in doc.styles:
        el = getattr(st, "element", None)
        if el is None:
            continue
        # 超链接保持原样：蓝色 + 下划线是它的语义，不是装饰
        if (st.style_id or "") in _KEEP_COLOR_STYLES:
            continue
        rpr = el.find(qn("w:rPr"))
        if rpr is None:
            continue
        color = rpr.find(qn("w:color"))
        if color is None:
            continue
        for attr in ("themeColor", "themeTint", "themeShade"):
            key = qn(f"w:{attr}")
            if color.get(key) is not None:
                del color.attrib[key]
        color.set(qn("w:val"), "000000")


# 这些样式的颜色是**功能性**的，不该被 _blacken_heading_colors 一刀切成黑色。
_KEEP_COLOR_STYLES = {"Hyperlink", "FollowedHyperlink"}


def _rewrite_rfonts(rf, east_asia: str, ascii_font: str) -> None:
    """把一个 w:rFonts 元素上的主题引用换成写死的字体名。

    ⚠️ 必须先删 *Theme 属性：它们与具体字体名并存时 Word 优先认 theme，
    只 set 名字不删 theme 等于没改。
    """
    from docx.oxml.ns import qn

    for attr in ("asciiTheme", "eastAsiaTheme", "hAnsiTheme", "cstheme"):
        key = qn(f"w:{attr}")
        if rf.get(key) is not None:
            del rf.attrib[key]
    rf.set(qn("w:ascii"), ascii_font)
    rf.set(qn("w:hAnsi"), ascii_font)
    rf.set(qn("w:eastAsia"), east_asia)
    rf.set(qn("w:cs"), ascii_font)


# 撇号（不是引号）的三种形态，必须在成对配对**之前**认出来并锁定，
# 否则状态机会把它们当成开/闭单引号，配对随之整行错位。
#   1. 词内：don't、it's            —— 两侧都是字母
#   2. 复数所有格：researchers'      —— 前面是字母，后面是词边界
#   3. 数字后：5'-end、角分符 12'    —— 前面是数字，本项目真实存在，**保持原样**
# 同时接住模型已经误写成左弯引号的形式（Maxwell‘s），统一纠正为右撇号。
_APOS_INWORD_RE = re.compile(r"(?<=[A-Za-z])['‘](?=[A-Za-z])")
_APOS_PLURAL_RE = re.compile(r"(?<=[A-Za-z])['‘](?![A-Za-z])")
_APOS_AFTER_DIGIT_RE = re.compile(r"(?<=\d)['‘]")

# 占位符：锁定后先替换成私有区码位，等配对跑完再换回。用私有区（U+E000+）
# 是因为正文里绝不会出现，不会误伤。
_PH_APOS = "\ue000"    # → ’（所有格/缩写）
_PH_PRIME = "\ue001"   # → '（数字后的撇号，原样保留）


def _curl_quotes(text: str, lang: str) -> str:
    """直引号 → 弯引号。用状态机配对，不是正则替换。

    双引号与单引号各维护一个「下一个该出开引号还是闭引号」的标志，交替吐出。
    跨行不保持状态——段落是引号的天然边界，跨段配对反而更容易错。

    ⚠️ 拉丁单词中的撇号必须**先锁定再配对**，即使整段被判定为中文。复数所有格
    （researchers'）与闭合单引号
    （'quoted'）在字符层面完全一样，若交给状态机，它不但会把撇号排成开引号
    （researchers‘），还会让这一行后续的单引号配对全部错位。
    """
    # lang 保留在接口中供调用链表达当前段落语言；两种语言使用相同弯引号码位，
    # 宽度差异由后续字体槽决定，撇号保护本身必须跨语言生效。
    # 中文学术段落经常嵌入 Maxwell's / Faraday's 等英文术语，撇号识别不能依赖
    # 整行语言。这里只匹配 ASCII 拉丁字母邻接位置，不会碰中文成对单引号。
    text = _APOS_AFTER_DIGIT_RE.sub(_PH_PRIME, text)   # 5'-end：保持原样
    text = _APOS_INWORD_RE.sub(_PH_APOS, text)         # don't / Faraday's
    text = _APOS_PLURAL_RE.sub(_PH_APOS, text)         # researchers'

    out = []
    dq_open = True   # 下一个 " 是开引号
    sq_open = True   # 下一个 ' 是开引号
    for ch in text:
        if ch == '"':
            out.append(_LDQUO if dq_open else _RDQUO)
            dq_open = not dq_open
        elif ch == "'":
            out.append(_LSQUO if sq_open else _RSQUO)
            sq_open = not sq_open
        else:
            out.append(ch)
    return "".join(out).replace(_PH_APOS, _RSQUO).replace(_PH_PRIME, "'")


def normalize_quotes(text: str, lang: str) -> str:
    """按语言规范化一行里的引号。"""
    return _curl_quotes(text, lang)


# Unicode 上下标 → (ASCII 字符, 是否上标)。学术文稿里 CO₂ / H₂O / cm⁻² 遍地都是，
# 而这些字符在 Word 里字体覆盖差、显示不一致，转成原生上下标才稳定。
_SUB_MAP = {
    "₀": "0", "₁": "1", "₂": "2", "₃": "3", "₄": "4",
    "₅": "5", "₆": "6", "₇": "7", "₈": "8", "₉": "9",
    "₊": "+", "₋": "-", "₌": "=", "₍": "(", "₎": ")",
    "ₐ": "a", "ₑ": "e", "ₒ": "o", "ₓ": "x", "ₕ": "h",
    "ₖ": "k", "ₗ": "l", "ₘ": "m", "ₙ": "n", "ₚ": "p",
    "ₛ": "s", "ₜ": "t",
}
_SUP_MAP = {
    "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
    "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
    "⁺": "+", "⁻": "-", "⁼": "=", "⁽": "(", "⁾": ")",
    "ⁿ": "n", "ⁱ": "i",
}


# 必须走西文字体的科学符号 —— 与上下标同理，但病因不同，见下。
#
# ⚠️ 这批字符的 East Asian Width 也是 **A（Ambiguous）**，和弯引号完全同类：
#
#   U+00B0 °  在 SimSun = 1.000 em（与汉字同宽）  在 Times = 0.400 em
#   U+00B1 ±  在 SimSun = 1.000 em                 在 Times = 0.549 em
#   U+00D7 ×  在 SimSun = 1.000 em                 在 Times = 0.564 em
#
# （已用 fontTools 量出，量法见「全角引号」一节。）
#
# 于是中文稿里 `25 °C` 的 ° 会跟着 run 上的 w:hint="eastAsia" 走进宋体，
# 排成一个占满一个汉字宽的大圆圈——而 GB/T 3101 与所有英文期刊都要求
# 单位符号用西文正体。引号要全角是对的，度符号要全角是错的，**但两者在
# 字符属性上无法区分**，所以只能显式列出这批「即使在中文行里也走西文」的字符。
#
# 为什么不能靠改 w:lang 或文档默认字体解决：hint 是逐 run 的开关，
# 同一个 run 里不可能一半走 eastAsia 一半走 ascii —— 必须切成独立 run。
#
# 收录范围限「排版上属于西文正体的科学符号」：度/正负/乘号/角分秒/Å/µ 等。
#
# 希腊字母（α/β/Δ/λ/Ω…）**也收**，与上面同一个病因：
#
#   α  在 SimSun = 1.000 em（与汉字同宽）  在 Times = 0.524 em
#   Δ  在 SimSun = 1.000 em                在 Times = 0.643 em
#   Ω  在 SimSun = 1.000 em                在 Times = 0.743 em
#
# ⚠️ 这里更正一条早先写错的判断：原注释说「宋体的希腊字母本就是半角设计，
# 交给 hint 无害」——实测是错的，宋体把希腊字母全做成了 1.000 em 全角，
# 于是 ΔG、λ = 532 nm 里的希腊字母会比相邻拉丁字母宽近一倍，行内忽宽忽窄。
# 判断来源仍是量字形，不是看渲染截图猜。
#
# 学术排版里希腊字母是**数学变量**，与拉丁变量同属西文正体/斜体体系
# （IUPAC、GB/T 3101 均如此），本就不该按 CJK 全角排。
#
# 也不含 ℃（U+2103）——它在 Times 里是 1.024 em 的合成字形，
# 反而比 `°C` 两字符难看，由 _normalize_line 拆开处理。
_GREEK = (
    "αβγδεζηθικλμνξοπρςστυφχψω"      # 小写
    "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ"      # 大写
    "ϵϑϰϕϱϖ"                          # 数学常用变体（varepsilon/vartheta/varphi…）
)
_LATIN_SYMBOLS = set("°±×÷′″‰µÅ−" + _GREEK)
_CURLY_QUOTE_PAIRS = (("“", "”"), ("‘", "’"))


def _latin_quote_indices(text: str) -> tuple[set[int], set[int]]:
    """返回应走西文字体的弯引号位置，以及所有已配对弯引号的位置。

    同一批 U+2018/U+2019/U+201C/U+201D 既可充当中文全角引号，也可充当英文
    半角引号/撇号，区别只能结合上下文与字体槽判断：

    - 纯拉丁内容的一对引号走西文，例如 ``“Maxwell’s equations”``；
    - 含中文内容的一对引号保留东亚字体，例如 ``“麦克斯韦方程组”``；
    - 拉丁单词内部或词尾的撇号走西文，例如 ``Maxwell’s``、``researchers’``。

    paired 单独返回，是为了避免把 ``‘中文 Maxwell’`` 的闭引号误认成英文词尾
    撇号，造成一对中文引号一宽一窄。
    """
    latin: set[int] = set()
    paired: set[int] = set()

    for opening, closing in _CURLY_QUOTE_PAIRS:
        cursor = 0
        while (start := text.find(opening, cursor)) >= 0:
            # 单引号包围的英文可能自带撇号：‘Maxwell’s equations’。在下一个
            # 开引号之前取**最后一个**闭引号，才不会把词内 ’ 当成配对终点。
            next_opening = text.find(opening, start + 1)
            search_end = next_opening if next_opening >= 0 else len(text)
            end = text.rfind(closing, start + 1, search_end)
            if end >= 0:
                paired.update((start, end))
                inner = text[start + 1:end]
                if re.search(r"[A-Za-z0-9]", inner) and not _CJK_RE.search(inner):
                    latin.update((start, end))
                cursor = end + 1
            else:
                cursor = start + 1

    for index, char in enumerate(text):
        if char not in "‘’":
            continue
        prev_is_latin = index > 0 and text[index - 1].isascii() and text[index - 1].isalnum()
        next_is_latin = (
            index + 1 < len(text)
            and text[index + 1].isascii()
            and text[index + 1].isalnum()
        )
        if prev_is_latin and (
            next_is_latin or (char == "’" and index not in paired)
        ):
            latin.add(index)

    return latin, paired


def split_latin_symbols(text: str) -> list[tuple[str, bool]]:
    """把文本切成 [(片段, 是否强制西文)]，供中文行拆 run 用。

    不只拆科学符号，还拆 ASCII 拉丁片段及其上下文中的弯引号。这样中文段落中的
    ``Maxwell’s equations`` 会整体成为无 ``w:hint="eastAsia"`` 的西文 run，
    而中文成对引号仍保留东亚 hint。连续同类字符合并成一段，减少 run 数量。
    """
    quote_latin, _ = _latin_quote_indices(text)
    force_latin = [
        (
            (char.isascii() and not char.isspace())
            or char in _LATIN_SYMBOLS
            or index in quote_latin
        )
        for index, char in enumerate(text)
    ]

    # 英文词组中间的空格跟随两侧西文，避免 ``Maxwell’s equations`` 被无意义地
    # 拆成三个 run；中英文边界处的空格至少有一侧不是西文，因此仍留在中文 run。
    for index, char in enumerate(text):
        if not char.isspace():
            continue
        left = index - 1
        while left >= 0 and text[left].isspace():
            left -= 1
        right = index + 1
        while right < len(text) and text[right].isspace():
            right += 1
        if left >= 0 and right < len(text) and force_latin[left] and force_latin[right]:
            force_latin[index] = True

    out: list[tuple[str, bool]] = []
    buf: list[str] = []
    latin = False

    def flush():
        if buf:
            out.append(("".join(buf), latin))
            buf.clear()

    for ch, k in zip(text, force_latin):
        if k != latin:
            flush()
            latin = k
        buf.append(ch)
    flush()
    return out


def split_scripts(text: str) -> list[tuple[str, str]]:
    """把文本切成 [(片段, 类型)]，类型 ∈ {'', 'sup', 'sub'}。

    连续的同类上/下标字符合并成一段（cm⁻² 的 ⁻² 是一段，不是两段），
    并映射回 ASCII 交给 Word 自己排上下标。
    """
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    kind = ""

    def flush():
        if buf:
            out.append(("".join(buf), kind))
            buf.clear()

    for ch in text:
        if ch in _SUP_MAP:
            k, mapped = "sup", _SUP_MAP[ch]
        elif ch in _SUB_MAP:
            k, mapped = "sub", _SUB_MAP[ch]
        else:
            k, mapped = "", ch
        if k != kind:
            flush()
            kind = k
        buf.append(mapped)
    flush()
    return out


# --------------------------------------------------------------------------- #
# 行内 Markdown 解析（docx run 切分用）
# --------------------------------------------------------------------------- #
# ⚠️ **只认 `**bold**`，不认 `*italic*`。** 这不是「少支持一种语法」，
# 而是必须如此——单星号在本项目的稿件里是**化学吸附态记号**，不是强调：
#
#     *CO / *OCCO / *H / *COOH        吸附在催化剂表面的中间体（电催化通用写法）
#
# 旧正则 `\*(.+?)\*` 会把任意两个星号配成一对，于是
# 「modulate *CO coverage … the *CO-*CO dimerization」被解析成
# 「modulate 〔CO coverage … the 〕CO-*CO dimerization」——
# **星号被吃掉、中间整段变斜体**。实测产出的 docx 里 437 个 run 有 66 个是
# 这么来的，而且丢字符比丢格式严重得多：`*CO` 变成 `CO`，吸附态记号没了，
# 化学含义直接改变，用户还很难发现。
#
# 学术排版本身也不需要 `*italic*`：需要斜体的场合（物理量符号、拉丁学名、
# et al.）在 markdown 源里本就少见，而误伤化学记号的代价是确定发生的。
# 加粗保留——`**` 成对出现，与化学记号不冲突。
_INLINE_RE = re.compile(r"\*\*(.+?)\*\*")

# Word 公式存储格式。mathml2omml 输出带 m: 前缀但不带根节点 namespace，
# 插进 python-docx 前必须补上这一条声明。
_OMML_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"


class FormulaConversionError(ValueError):
    """显式标记的 LaTeX 公式无法转换为 OMML。"""


def _is_escaped(text: str, pos: int) -> bool:
    """text[pos] 前有奇数个反斜杠时视为被转义。"""
    slashes = 0
    pos -= 1
    while pos >= 0 and text[pos] == "\\":
        slashes += 1
        pos -= 1
    return slashes % 2 == 1


def _find_inline_math_close(text: str, start: int) -> int | None:
    """找 `$...$` 的合法闭合符，采用 Pandoc 风格的空白/数字边界约束。

    约束的目的不是完整复刻 Markdown 数学语法，而是避免把
    ``价格为 $100，到 $200`` 误判为公式：闭合 `$` 前不能是空白，后不能是数字。
    """
    i = start + 1
    while i < len(text):
        if text[i] != "$" or _is_escaped(text, i):
            i += 1
            continue
        if i + 1 < len(text) and text[i + 1] == "$":
            i += 2
            continue
        before = text[i - 1] if i > start + 1 else ""
        after = text[i + 1] if i + 1 < len(text) else ""
        if before and not before.isspace() and not after.isdigit():
            return i
        i += 1
    return None


def _split_math_spans(text: str) -> list[tuple[str, str]]:
    """切成 ``text`` / ``code`` / ``math`` 片段。

    只认显式 `$...$`，不猜测 CO₂、E_a 或 ΔG 是否为公式。未闭合或不满足
    Markdown 数学边界的 `$` 原样保留，确保货币文本和旧稿不被误伤。
    """
    parts: list[tuple[str, str]] = []
    plain: list[str] = []

    def flush_plain() -> None:
        if plain:
            parts.append(("text", "".join(plain)))
            plain.clear()

    i = 0
    while i < len(text):
        if text[i] == "`":
            end = text.find("`", i + 1)
            if end >= 0:
                flush_plain()
                parts.append(("code", text[i:end + 1]))
                i = end + 1
                continue

        if (text[i] == "$" and not _is_escaped(text, i)
                and not (i + 1 < len(text) and text[i + 1] == "$")):
            after_open = text[i + 1] if i + 1 < len(text) else ""
            if after_open and not after_open.isspace():
                end = _find_inline_math_close(text, i)
                if end is not None:
                    flush_plain()
                    parts.append(("math", text[i + 1:end]))
                    i = end + 1
                    continue

        plain.append(text[i])
        i += 1

    flush_plain()
    return parts


@lru_cache(maxsize=512)
def _latex_to_omml_xml(latex: str, display: bool = False) -> str:
    """LaTeX → MathML → OMML 字符串；缓存重复公式的确定性转换结果。"""
    source = (latex or "").strip()
    if not source:
        raise FormulaConversionError("公式内容不能为空")

    try:
        import latex2mathml.converter
        import mathml2omml

        mathml = latex2mathml.converter.convert(
            source, display="block" if display else "inline")
        omml = mathml2omml.convert(mathml)
    except Exception as exc:  # 对外统一成可理解的公式错误
        preview = source if len(source) <= 80 else source[:77] + "..."
        raise FormulaConversionError(f"LaTeX 公式无法转换为 Word 公式：{preview}") from exc

    if not isinstance(omml, str) or re.match(r"\s*<m:oMath(?:\s|>)", omml) is None:
        raise FormulaConversionError("公式转换器没有返回有效的 m:oMath 节点")
    return omml


def _latex_to_omml_element(latex: str, display: bool = False):
    """返回可安全插入 python-docx 段落的全新 ``m:oMath`` 元素。"""
    from docx.oxml import parse_xml

    xml = _latex_to_omml_xml(latex, display=display)
    xml = xml.replace("<m:oMath", f'<m:oMath xmlns:m="{_OMML_NS}"', 1)
    try:
        return parse_xml(xml)
    except Exception as exc:  # 不把损坏 XML 写进 docx 包
        raise FormulaConversionError("转换后的 OMML 不是合法 XML") from exc


def _split_inline(text: str) -> list[tuple[str, bool, bool]]:
    """把一段文本按 **bold** 切成 [(片段, bold, italic)]。

    与直接 add_run 分开，是因为上下标要在此基础上**再切一层**：**CO₂** 会变成
    三个 run，每个都必须继承 bold=True。两阶段切分是为了让格式属性传下去。

    italic 恒为 False（见 _INLINE_RE 处的说明）：单星号是化学吸附态记号，
    不是强调语法。返回值仍保留三元组形状，调用方不必改。
    """
    parts: list[tuple[str, bool, bool]] = []
    pos = 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > pos:
            parts.append((text[pos:m.start()], False, False))
        parts.append((m.group(1), True, False))
        pos = m.end()
    if pos < len(text):
        parts.append((text[pos:], False, False))
    return parts


def _add_text_runs(paragraph, text: str, scripts: bool = True,
                   fonts: bool = True, ea_lang: str | None = None) -> None:
    """把普通文本按 **bold** + Unicode 上下标拆成多个 run。

    scripts=False 用于代码块/行内代码：原样输出，不做上下标转换。
    fonts=True 给每个 run 钉死字体三槽（见 _set_run_fonts）——中文靠 eastAsia
    槽才会按全角渲染弯引号，西文靠 ascii/hAnsi 保持 Times New Roman。
    """
    for frag, bold, italic in _split_inline(text):
        pieces = split_scripts(frag) if scripts else [(frag, "")]
        for piece, kind in pieces:
            if not piece:
                continue
            # 第三层切分：中文行里的英文片段、弯撇号和 ° ± × 等歧义宽度符号
            # 必须再切出来单独成 run，因为 w:hint 是 run 级开关，同一个 run
            # 无法一半走宋体一半走 Times。
            # 英文行（ea_lang=None）本来就没有 hint，不用切，省下无谓的 run。
            subs = (split_latin_symbols(piece) if (fonts and ea_lang)
                    else [(piece, False)])
            for sub, force_latin in subs:
                if not sub:
                    continue
                run = paragraph.add_run(sub)
                if bold:
                    run.bold = True
                if italic:
                    run.italic = True
                if kind == "sup":
                    run.font.superscript = True
                elif kind == "sub":
                    run.font.subscript = True
                if fonts:
                    # force_latin 的片段不给 ea_lang → 不写 w:hint="eastAsia"，
                    # 于是歧义宽度字符退回 ascii 槽（Times New Roman），恢复半角。
                    _set_run_fonts(run, ea_lang=None if force_latin else ea_lang)


def _add_inline(paragraph, text: str, scripts: bool = True,
                fonts: bool = True, ea_lang: str | None = None) -> None:
    """写入普通 Markdown 文本、Unicode 上下标及显式 `$...$` OMML 公式。

    公式扫描在 Unicode 上下标转换之前进行，因此两条路径互斥且可混排：
    ``CO₂ 的能量满足 $E=mc^2$`` 中 CO₂ 仍是普通 Word 下标 run，只有 E=mc²
    是 Word 公式对象。代码片段中的 `$...$` 原样保留。
    """
    if not scripts:
        _add_text_runs(paragraph, text, scripts=False, fonts=fonts, ea_lang=ea_lang)
        return

    for kind, fragment in _split_math_spans(text):
        if kind == "math":
            paragraph._p.append(_latex_to_omml_element(fragment, display=False))
        else:
            _add_text_runs(
                paragraph,
                fragment,
                scripts=(kind != "code"),
                fonts=fonts,
                ea_lang=ea_lang,
            )


# --------------------------------------------------------------------------- #
# PDF
# --------------------------------------------------------------------------- #
# pt → mm 换算。Noto Sans CJK SC 的真实行高 = (ascent 1160 - descent 288)/em 1000
# = 1.448 倍字号（已用 fontTools 量出）。行高必须 ≥ 此值，否则自动换行时
# 下一行的字形顶会压到上一行底上，视觉重叠。这里取 1.5 倍标准行距，留一点呼吸空间。
PT_TO_MM = 0.3528
LINE_HEIGHT = 1.5  # 倍字号，> 字体自然行高 1.448，保证换行不重叠


def _lh(size: float) -> float:
    """字号 → 行高（mm），write() 的第一个参数。"""
    return size * LINE_HEIGHT * PT_TO_MM


def _pdf_emit(pdf, text: str, size: float, base_bold: bool = False) -> None:
    """写一行带 inline **bold** 的文本到 PDF。

    用 write() 逐段切换 set_font，避开 fpdf2 的 markdown=True 在 CJK+bold 组合下
    "Not enough horizontal space" 的 bug。write() 自带自动换行与跨页。
    """
    h = _lh(size)
    base_style = "B" if base_bold else ""
    bold_style = "BI" if base_bold else "B"
    # 与 docx 侧共用 _INLINE_RE：只认 **bold**，单星号是化学吸附态记号（*CO），
    # 不做斜体处理——见 _INLINE_RE 处的说明。
    pos = 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > pos:
            pdf.set_font(NOTO_NAME, style=base_style, size=size)
            pdf.write(h, text[pos:m.start()])
        pdf.set_font(NOTO_NAME, style=bold_style, size=size)
        pdf.write(h, m.group(1))
        pos = m.end()
    if pos < len(text):
        pdf.set_font(NOTO_NAME, style=base_style, size=size)
        pdf.write(h, text[pos:])
    # 关键：write() 把光标留在最后一行上（单行 write 后 y 完全不变，
    # 多行只推进 (行数-1)*h），不会自动跳到下一行。必须 ln(整行高) 把光标
    # 移出当前行，否则下一段会压到这一段上。再加一点段后留白。
    pdf.ln(h + 1.5)


def render_pdf(markdown: str) -> bytes:
    """Markdown → PDF 字节。支持 #/##/### 标题、-/* 无序列表、**bold**（不支持 *italic*，见 _INLINE_RE）。"""
    from fpdf import FPDF

    pdf = FPDF()
    # 注册四个 style：R/B 用真字体，I/BI 复用（无真斜体，只为 markdown 不崩）
    pdf.add_font(NOTO_NAME, "", str(NOTO_REG))
    if NOTO_BOLD.exists():
        pdf.add_font(NOTO_NAME, "B", str(NOTO_BOLD))
        pdf.add_font(NOTO_NAME, "BI", str(NOTO_BOLD))
    pdf.add_font(NOTO_NAME, "I", str(NOTO_REG))
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    for raw in markdown.split("\n"):
        s = raw.rstrip()
        if not s.strip():
            pdf.ln(_lh(11) * 0.5)  # 空行：半行高的段间距
            continue
        if s.startswith("### "):
            pdf.set_font(NOTO_NAME, style="B", size=12)
            pdf.write(_lh(12), s[4:])
            pdf.ln(_lh(12) + 1)   # 移出当前行 + 段后留白
        elif s.startswith("## "):
            pdf.set_font(NOTO_NAME, style="B", size=14)
            pdf.write(_lh(14), s[3:])
            pdf.ln(_lh(14) + 1.5)
        elif s.startswith("# "):
            pdf.set_font(NOTO_NAME, style="B", size=18)
            pdf.write(_lh(18), s[2:])
            pdf.ln(_lh(18) + 2)
        elif s.startswith(("- ", "* ")):
            _pdf_emit(pdf, "• " + s[2:], 11)
        else:
            # 有序列表 "1. xxx" 原样保留数字；普通段落处理 inline bold
            _pdf_emit(pdf, s, 11)
    return bytes(pdf.output())


# --------------------------------------------------------------------------- #
# DOCX
# --------------------------------------------------------------------------- #
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")


# 兼容用合成字形 → 拆成常规字符序列。这些码位是为 CJK 编码往返兼容保留的，
# 排版上不该直接用：℃ 在 Times 里宽 1.024 em（比一个汉字还宽），在宋体里更是
# 整整一格，两边都难看；GB/T 3101 与各刊要求也都是 `°C` 两字符写法。
# 拆开后 ° 会被 split_latin_symbols 接手走西文，C 是普通 ASCII 字母，自然正确。
_COMPAT_CHARS = {
    "℃": "°C",   # ℃
    "℉": "°F",   # ℉
    "㎡": "m²",   # ㎡ → 再由 split_scripts 转成原生上标
    "㎜": "mm",
    "㎝": "cm",
    "㎞": "km",
}
_COMPAT_RE = re.compile("[" + "".join(_COMPAT_CHARS) + "]")


def _expand_compat(text: str) -> str:
    """把 ℃ 之类的兼容合成字符拆成常规序列。"""
    return _COMPAT_RE.sub(lambda m: _COMPAT_CHARS[m.group(0)], text)


def _normalize_line(line: str, lang: str) -> str:
    """对一行做引号规范化 + 兼容字符展开，代码与公式原样保留。

    代码里的引号绝不能转——`d = {"k": 1}` 变成弯引号就不是合法代码了。
    ℃ 的展开同样跳过代码段：代码里出现它多半是字符串字面量，改了会变语义。
    LaTeX 公式也必须跳过，否则引号、兼容字符或反斜杠命令可能在转换前被改写。
    """
    def norm(seg: str) -> str:
        return _expand_compat(normalize_quotes(seg, lang))

    out: list[str] = []
    for kind, fragment in _split_math_spans(line):
        if kind == "text":
            out.append(norm(fragment))
        elif kind == "math":
            # _split_math_spans 为调用方去掉定界符；这里还要交给 _add_inline
            # 再扫描一次，所以必须补回，不能把公式静默降级成普通文字。
            out.append(f"${fragment}$")
        else:
            out.append(fragment)
    return "".join(out)


# dotx（Word 模板）与 docx 的包结构完全相同，只有 [Content_Types].xml 里
# 主文档部件的 content-type 不同。python-docx 按 content-type 判类型，
# 遇到 template 型直接抛 ValueError，所以改掉这一个字符串即可当普通 docx 打开。
_CT_TEMPLATE_MAIN = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml")
_CT_DOCUMENT_MAIN = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml")
# 启用宏的两种（dotm/docm）同理，一并归一化，省得用户传了 dotm 就用不了。
_CT_TEMPLATE_MACRO = (
    "application/vnd.ms-word.template.macroEnabledTemplate.main+xml")
_CT_DOCUMENT_MACRO = (
    "application/vnd.ms-word.document.macroEnabled.main+xml")


def _dotx_to_docx_bytes(data: bytes) -> bytes:
    """把 dotx/dotm 的包改成 docx 的 content-type，其余原样复制。

    只重写 `[Content_Types].xml` 一个条目，styles/theme/settings 全部保持不动
    ——模板的价值就在那些部件里。

    出任何问题都原样返回：调用方会拿去给 python-docx 打开，
    真不合法那里会报错，这里不该抢先抛。
    """
    import zipfile

    try:
        src = io.BytesIO(data)
        with zipfile.ZipFile(src) as zin:
            names = zin.namelist()
            if "[Content_Types].xml" not in names:
                return data
            ct = zin.read("[Content_Types].xml").decode("utf-8")
            if _CT_TEMPLATE_MAIN not in ct and _CT_TEMPLATE_MACRO not in ct:
                return data  # 本来就是 docx，不用改
            ct = ct.replace(_CT_TEMPLATE_MAIN, _CT_DOCUMENT_MAIN)
            ct = ct.replace(_CT_TEMPLATE_MACRO, _CT_DOCUMENT_MACRO)
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    payload = ct.encode("utf-8") if item.filename == "[Content_Types].xml" \
                        else zin.read(item.filename)
                    zout.writestr(item, payload)
        return out.getvalue()
    except Exception:  # noqa: BLE001 —— 模板不合法就原样返回，交给 python-docx 报错
        return data


def _clear_body(doc) -> None:
    """清空模板自带的示例正文，但**保留 `<w:sectPr>`**。

    ⚠️ sectPr 必须留：页边距、纸张大小、页眉页脚引用、分栏全在里面，
    删掉等于把模板最有价值的页面设置一起丢了——那正是用户传模板的目的之一。
    它是 body 的最后一个子元素。

    只删段落与表格；书签、批注等其余元素也一并清掉，避免模板里的残留
    （如「在此处键入标题」占位符）混进成稿。
    """
    from docx.oxml.ns import qn

    body = doc.element.body
    for child in list(body):
        if child.tag == qn("w:sectPr"):
            continue
        body.remove(child)


# 中文版 Word 存出来的模板里，标题样式名可能是「标题 1」而不是 "Heading 1"。
# python-docx 的 add_heading 走的是英文名，找不到会抛 KeyError，
# 所以需要一层按名字找样式的兜底。
_HEADING_ALIASES = {
    1: ("Heading 1", "标题 1", "标题1", "Heading1"),
    2: ("Heading 2", "标题 2", "标题2", "Heading2"),
    3: ("Heading 3", "标题 3", "标题3", "Heading3"),
}
_LIST_ALIASES = ("List Bullet", "列表段落", "List Paragraph", "ListBullet")


def _find_style(doc, names: tuple[str, ...]) -> str | None:
    """在文档样式表里按候选名找第一个存在的样式，返回样式名。"""
    available = set()
    for st in doc.styles:
        try:
            available.add(st.name)
        except Exception:  # noqa: BLE001,S112 —— 个别样式取名失败不影响其余匹配
            continue
    for n in names:
        if n in available:
            return n
    return None


def _add_heading(doc, level: int):
    """加一个标题段落，样式名找不到时逐级降级，绝不抛异常。

    ⚠️ 直接 `doc.add_heading(level=n)` 在**中文版 Word 存的模板**上会
    KeyError（样式叫「标题 1」）。而生成文件是本服务的主交付形态，
    为一个样式名让整篇稿子失败不可接受——降级成普通段落也比报错强。
    """
    name = _find_style(doc, _HEADING_ALIASES.get(level, ()))
    if name:
        try:
            return doc.add_paragraph(style=name)
        except Exception:  # noqa: BLE001,S110 —— 样式用不了就往下降级
            pass
    try:
        return doc.add_heading(level=level)
    except Exception:  # noqa: BLE001 —— 见本函数文档：宁可丢样式也不能丢内容
        return doc.add_paragraph()  # 最后兜底：无样式段落，至少内容不丢


def _add_list_paragraph(doc):
    """加一个项目符号段落，样式缺失时退回普通段落。理由同 _add_heading。"""
    name = _find_style(doc, _LIST_ALIASES)
    if name:
        try:
            return doc.add_paragraph(style=name)
        except Exception:  # noqa: BLE001,S110 —— 同 _add_heading，降级成普通段落
            pass
    return doc.add_paragraph()


def _single_line_display_math(line: str) -> str | None:
    """识别整行 ``$$...$$``；正文中的双美元符号不参与公式解析。"""
    stripped = line.strip()
    if len(stripped) >= 4 and stripped.startswith("$$") and stripped.endswith("$$"):
        return stripped[2:-2].strip()
    return None


def _add_display_math(doc, latex: str):
    """添加居中的 Word 原生独立公式段落（m:oMathPara）。"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER

    math_para = OxmlElement("m:oMathPara")
    math_para_pr = OxmlElement("m:oMathParaPr")
    jc = OxmlElement("m:jc")
    jc.set(qn("m:val"), "center")
    math_para_pr.append(jc)
    math_para.append(math_para_pr)
    math_para.append(_latex_to_omml_element(latex, display=True))
    p._p.append(math_para)
    return p


def render_docx(markdown: str, lang: str = "auto",
                template: bytes | None = None) -> bytes:
    """Markdown → DOCX 字节。

    支持 #/##/### 标题、-/* 列表、行内 bold（不支持斜体），以及 Word 原生公式：
    ``$...$`` 为行内 OMML，单独一行的 ``$$...$$`` 或由两行 ``$$`` 包围的内容
    为居中独立 OMML 公式。

    附带学术排版规范化（见本模块「学术排版规范化」一节）：按 lang 决定引号风格，
    Unicode 上下标转 Word 原生上下标。Unicode 化学式/单位与 OMML 是两条独立路径：
    未放进数学定界符的 CO₂、cm⁻² 永远不会被自动转换成公式对象。

    lang: 'auto' 按全文 CJK 占比判定；'zh'/'en' 显式指定。
          显式优先，因为调用方（模型）刚写完这篇，比字符统计更清楚它是什么语言。

    template: 用户上传的 docx/dotx 原始字节。给了就以它为基底——继承其
          styles、主题、页面设置、页眉页脚，正文清空后填我们的内容。
          ⚠️ 给了模板时**不再改字体和标题颜色**：那两步是为了修 python-docx
          默认模板的缺陷（主题字体为空、标题主题蓝），而用户的模板是他自己
          选定的排版，覆盖掉就等于没套模板。
    """
    import docx

    markdown = markdown or ""
    doc_lang = lang if lang in ("zh", "en") else detect_lang(markdown)

    using_template = False
    if template:
        try:
            doc = docx.Document(io.BytesIO(_dotx_to_docx_bytes(template)))
            _clear_body(doc)
            using_template = True
        except Exception:  # noqa: BLE001 —— 模板坏了也要出稿，见下
            # 模板损坏/不是 Word 文件 → 退回默认模板，不让整篇稿子失败。
            doc = docx.Document()
    else:
        doc = docx.Document()

    if not using_template:
        # 先钉文档级默认字体。逐 run 设置是保险，这一层才是根治「同一行中文字体
        # 不一致」的地方——默认模板用的是主题引用且 minorEastAsia 为空。
        _set_doc_defaults(doc)
        # 默认模板的各级标题是 Office 主题蓝（accent1），学术稿件要黑色。
        _blacken_heading_colors(doc)
    # 中文文档还要把东亚语言上下文切成 zh-CN，否则歧义宽度的弯引号会被当西文
    # 处理、走 ascii 槽，渲染成半角窄引号（见 _set_east_asian_lang）。
    # 英文文档保持 en-US：那里的弯引号本来就该是半角。
    ea_lang = _EA_LANG_ZH if doc_lang == "zh" else None
    if ea_lang:
        _set_east_asian_lang(doc, ea_lang)

    # 套模板时不逐 run 钉字体：那是为了修默认模板「主题字体为空 → 同一行汉字
    # 落到不同字体」的缺陷，而模板里的字体是用户自己选的，钉死就等于没套模板。
    # 上下标/引号规范化仍然照做——那是排版正确性，与模板选什么字体无关。
    set_fonts = not using_template

    in_fence = False  # 是否在 ``` 围栏代码块内
    in_display_math = False
    display_math_lines: list[str] = []
    for raw in markdown.split("\n"):
        s = raw.rstrip()

        # 独立公式块内部只寻找单独一行的闭合 $$；内容不做引号、Unicode 或
        # Markdown 处理，原样送给 LaTeX 转换器。
        if in_display_math:
            if s.strip() == "$$":
                _add_display_math(doc, "\n".join(display_math_lines))
                display_math_lines.clear()
                in_display_math = False
            else:
                display_math_lines.append(raw)
            continue

        # 围栏开合行：切状态，本身不输出
        if _FENCE_RE.match(s):
            in_fence = not in_fence
            continue

        # 代码块内：整行原样，不转引号、不转上下标、不解析 markdown
        if in_fence:
            run = doc.add_paragraph().add_run(raw)
            if set_fonts:
                _set_run_fonts(run, ea_lang=ea_lang)
            continue

        if s.strip() == "$$":
            in_display_math = True
            display_math_lines.clear()
            continue

        single_display = _single_line_display_math(s)
        if single_display is not None:
            _add_display_math(doc, single_display)
            continue

        if not s.strip():
            continue

        # 整行没有中文 → 按英文行处理。这里主要换引号的字体归属：不给它
        # hint=eastAsia，
        # 否则中文稿里插的英文句子引号会被排成全角，看着突兀。
        line_lang = "en" if (doc_lang == "zh" and _line_is_english(s)) else doc_lang
        s = _normalize_line(s, line_lang)
        # ea_lang 只跟随**本行**语言，不跟随全文
        line_ea = ea_lang if line_lang == "zh" else None

        # 标题/列表一律走 _add_heading / _add_list_paragraph 而不是直接
        # add_heading(style="List Bullet")——用户模板里样式名可能是中文
        # （「标题 1」），硬用英文名会 KeyError，见 _add_heading 文档。
        if s.startswith("### "):
            _add_inline(_add_heading(doc, 3), s[4:], ea_lang=line_ea, fonts=set_fonts)
        elif s.startswith("## "):
            _add_inline(_add_heading(doc, 2), s[3:], ea_lang=line_ea, fonts=set_fonts)
        elif s.startswith("# "):
            # 标题也要走片段化——标题里出现 CO₂ 极常见，
            # 原来直接把整行塞进 add_heading 时上下标不会被处理。
            _add_inline(_add_heading(doc, 1), s[2:], ea_lang=line_ea, fonts=set_fonts)
        elif s.startswith(("- ", "* ")):
            _add_inline(_add_list_paragraph(doc), s[2:], ea_lang=line_ea, fonts=set_fonts)
        else:
            p = doc.add_paragraph()
            _add_inline(p, s, ea_lang=line_ea, fonts=set_fonts)

    if in_display_math:
        raise FormulaConversionError("独立公式缺少闭合的 $$ 定界符")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# PPTX
# --------------------------------------------------------------------------- #
def render_pptx(slides: list) -> bytes:
    """[{title, bullets:[str], notes?}] → PPTX 字节。每页一张，标题 + bullet 列表。"""
    from pptx import Presentation
    from pptx.util import Inches, Pt

    prs = Presentation()
    blank = prs.slide_layouts[6]  # 空白版式，手动放文本框，最可控
    for sl in slides or []:
        slide = prs.slides.add_slide(blank)
        title = (sl.get("title") or "").strip() or "（无标题）"
        tb = slide.shapes.add_textbox(Inches(0.5), Inches(0.4), Inches(9), Inches(1))
        tf = tb.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        run = p.add_run()
        run.text = title
        run.font.size = Pt(28)
        run.font.bold = True

        bullets = sl.get("bullets") or []
        body = slide.shapes.add_textbox(Inches(0.6), Inches(1.6), Inches(8.6), Inches(5.4))
        btf = body.text_frame
        btf.word_wrap = True
        first = True
        for b in bullets:
            bp = btf.paragraphs[0] if first else btf.add_paragraph()
            first = False
            br = bp.add_run()
            br.text = "• " + str(b)
            br.font.size = Pt(18)

        notes = (sl.get("notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# XLSX
# --------------------------------------------------------------------------- #
_NUM_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_BAD_SHEET_CHARS = re.compile(r"[\\/\?\*\[\]:]")


def _cell(c):
    """单个 cell → 尽量转数字，否则字符串。"""
    if c is None:
        return None
    if isinstance(c, bool):
        return c
    s = str(c).strip()
    if _NUM_RE.match(s):
        try:
            return int(s)
        except ValueError:
            return s
    if _FLOAT_RE.match(s):
        try:
            return float(s)
        except ValueError:
            return s
    return s


def render_xlsx(sheets: list) -> bytes:
    """[{name?, rows:[[cell,...]]}] → XLSX 字节。每项一个 sheet。"""
    import openpyxl

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for i, sh in enumerate(sheets or []):
        raw_name = (sh.get("name") or f"Sheet{i + 1}").strip()
        # sheet 名 ≤31 字符且不能含特殊字符
        name = _BAD_SHEET_CHARS.sub("_", raw_name)[:31] or f"Sheet{i + 1}"
        ws = wb.create_sheet(title=name)
        for row in sh.get("rows") or []:
            ws.append([_cell(c) for c in row])
    if not wb.sheetnames:
        wb.create_sheet("Sheet1")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
