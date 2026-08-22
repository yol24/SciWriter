"""写作信息齐备度判定 —— 确定性规则，不含 LLM。

分工（这是本模块存在的理由）：

  抽取 = LLM 干的活。用户说「FE 七成」「选择性 0.7」「法拉第效率约 70%」，
         正则必挂，只有模型能把自由文本填进固定槽位。
  判定 = 本模块干的活。给定填好的槽位，A 层缺任一 → 不写。
         这一步必须确定性——纯提示词判「齐不齐」每次结果会飘，
         有时热心开写，有时把 C 层细节也拿来追问，没法审计、没法迭代阈值。

判据外置在 `config/readiness_<学科>.json`，改判据不改代码。
新增学科 = 加一个 json + 在 DISCIPLINES 里登记。

未登记的学科退到 `general` 兜底表（学科无关的通用门槛），而不是直接放行——
放行意味着闸门对该学科静默失效，与本模块存在的理由相悖。

判定用的槽位来自**两张表合并**：

  学科表（readiness_<学科>.json）  —— 研究内容：讲了什么、证据在哪
  产出表（readiness_output.json）  —— 成稿形态：语言 / 排版格式 / 模板 / 风格样本

分开的理由见产出表的 `_comment`：产出四项与学科零相关，塞进每张学科表意味着
加一个学科就抄一遍（稿件语言此前正是这样在三张表里重复的）。合并时**学科表优先**，
同名槽位不会被产出表覆盖。

对外只有一个函数：
  check(discipline, task_type, slots) -> dict
"""
from __future__ import annotations

import json
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"

# 已登记的学科判据表。加学科时在这里加一行。
DISCIPLINES = {
    "co2rr": "readiness_co2rr.json",
    "pcct": "readiness_pcct.json",
    "general": "readiness_general.json",
}

# 未登记学科的兜底判据表。
#
# ⚠️ 这条是补一个**静默失效**：原先 load_rules() 返回 None 时 check() 直接
# ready=True 放行——不报错、不告警，模型照样编一个研究体系往下写，
# 而闸门一存在的全部理由就是拦住这件事。「未登记」本不该等于「不用问」。
#
# 兜底表只问学科无关的通用门槛（研究对象/增量/核心结果/证据清单），
# 不含任何领域术语；专用表存在时永远优先用专用表，本表不参与竞争。
_FALLBACK_DISCIPLINE = "general"

# 产出形态判据表。**不登记进 DISCIPLINES**——它不是一个可选学科，
# 而是恒定与学科表合并的另一半（见模块文档）。
_OUTPUT_RULES_FILE = "readiness_output.json"

# 追加到 instruction 末尾，说明 output_plan 该怎么用。
#
# ⚠️ 必须显式说「不要写进信息卡」：output_plan 恒定 4 条且长得像待确认项，
# 不拦一句的话，模型会把它和 missing 拼成一张 4+N 项的信息卡——正是
# assumptions 改名前那个「1 项膨胀成 10 项」的老毛病。
# 它的正确去处是闸门二的产出计划，与大纲一起呈现。
_OUTPUT_PLAN_INSTRUCTION = (
    "\n`output_plan` 是**成稿形态**（语言/格式/模板/风格），"
    "**不要列进信息卡、不要逐条问**。"
    "它的用途是在闸门二连同大纲一起呈现给用户确认——"
    "source=default 的项要标明是系统默认值，让用户有机会改。"
)

_CACHE: dict[str, dict] = {}


def load_rules(discipline: str) -> dict | None:
    """读某学科的判据表（带缓存）。未登记的学科返回 None。"""
    key = (discipline or "").strip().lower()
    if key not in DISCIPLINES:
        return None
    if key in _CACHE:
        return _CACHE[key]
    path = CONFIG_DIR / DISCIPLINES[key]
    if not path.exists():
        return None
    try:
        rules = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    _CACHE[key] = rules
    return rules


def list_disciplines() -> list[str]:
    return sorted(DISCIPLINES.keys())


def load_output_rules() -> dict:
    """读产出形态判据表（带缓存）。**读不到时返回空表，不报错**。

    产出四项全是 soft，缺了最坏是排版不合预期；而学科表缺了才是真拦不住编造。
    所以本表不可用时应当让判定照常进行（退化成没有产出槽），
    而不是把整个闸门拖垮——与 _apply_override「配置写错不能让工具注册不上」同理。
    """
    key = "__output__"
    if key in _CACHE:
        return _CACHE[key]
    path = CONFIG_DIR / _OUTPUT_RULES_FILE
    try:
        rules = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rules, dict):
            rules = {}
    except Exception:  # noqa: BLE001 —— 见本函数文档：产出表不可用应降级，不拖垮闸门
        rules = {}
    _CACHE[key] = rules
    return rules


def _merged_slots(rules: dict, output_rules: dict) -> dict:
    """学科表槽位 + 产出表槽位。**学科表优先**。

    优先级不是随手定的：迁移期内某张学科表可能还留着自己的 B5/G7（稿件语言），
    此时该沿用它自己的措辞与 tasks 配置，而不是被产出表悄悄换掉。
    等三张表的 B5/G7 都删干净后，这条优先级就不再有实际分歧。
    """
    merged = dict(output_rules.get("slots") or {})
    merged.update(rules.get("slots") or {})
    return merged


def _lang_slot_ids(slots_spec: dict) -> set[str]:
    """找出「决定 generate_file lang」的槽位 ID（可能同时存在 O1 与遗留的 B5/G7）。"""
    return {sid for sid, spec in slots_spec.items()
            if isinstance(spec, dict) and spec.get("affects") == "generate_file 的 lang 参数"}


def _conflict_notes(output_rules: dict, slots: dict) -> list[str]:
    """产出槽之间的格式冲突 → 追加进 assumptions（说明「已忽略什么」），不追问。

    典型：要 .tex 却传了 Word 模板。render_docx 的模板是 Word 样式部件，
    LaTeX 要的是 \\documentclass + 期刊 cls，两者不通用，现在会被静默忽略——
    静默正是问题所在，所以在这里显式说出来。

    ⚠️ 纯展示性判定，任何异常都吞掉：为了一句提示让整条闸门降级不划算。
    """
    notes: list[str] = []
    try:
        specs = output_rules.get("slots") or {}
        disabled = {sid for sid, sp in specs.items()
                    if isinstance(sp, dict) and sp.get("disabled")}
        for rule in (output_rules.get("conflicts") or []):
            when = rule.get("when") or {}
            # 涉及已停用槽位的冲突规则整条跳过——那个槽根本不会被填，
            # 规则要么恒不成立、要么会拿陈旧语义误导模型。
            # ⚠️ 用 removesuffix 而不是 rstrip："O3_filled".rstrip("_filled") 会把
            # 尾部所有属于该字符集的字符一起吃掉，槽位 ID 以 d/e/f/i/l 结尾时出错。
            if any(k.removesuffix("_filled") in disabled for k in when):
                continue
            ok = True
            for key, expect in when.items():
                if key.endswith("_filled"):
                    sid = key[: -len("_filled")]
                    if _is_filled(slots.get(sid)) is not bool(expect):
                        ok = False
                        break
                else:
                    val = slots.get(key)
                    if not isinstance(val, str):
                        ok = False
                        break
                    wanted = expect if isinstance(expect, list) else [expect]
                    if val.strip().lower().lstrip(".") not in [
                            str(w).lower() for w in wanted]:
                        ok = False
                        break
            if ok and when and rule.get("note"):
                notes.append(rule["note"])
    except Exception:  # noqa: BLE001 —— 纯展示性判定，为一句提示让闸门降级不划算
        return notes
    return notes


# 模型「填了但等于没填」的各种写法。抽取时它常把「用户没说」写成这些词，
# 而不是老老实实传 null——当成有值就会放行一个空槽位。
_EMPTY_WORDS = {
    "null", "none", "n/a", "na", "nan", "-", "--", "—", "——", "?", "??",
    "未知", "未提供", "未说明", "未提及", "无", "没有", "不详", "待补充", "待确认",
    "unknown", "not provided", "not specified", "tbd",
}


def _is_filled(v) -> bool:
    """槽位算不算「有值」。空串/空列表/None/各种占位写法都算没有。"""
    if v is None or isinstance(v, bool):
        return False
    if isinstance(v, str):
        s = v.strip().strip("[]【】()（）").strip()
        return bool(s) and s.lower() not in _EMPTY_WORDS
    if isinstance(v, (list, tuple, set)):
        # 数组里全是占位词也算没填（如 ["未提供"]）
        return any(_is_filled(x) for x in v)
    if isinstance(v, dict):
        return any(_is_filled(x) for x in v.values())
    if isinstance(v, (int, float)):
        return True
    return bool(v)


def _normalize_slots(raw) -> dict:
    """把模型传来的 slots 规整成 {槽位ID: 值}。

    LLM 抽取的形状不总是规范，实际见过/可预期的偏差：
      - 整个 slots 传成 JSON 字符串而不是对象
      - 键用了小写或带空格（"a3a" / " A1 "）
      - 值嵌一层 {"value": ...}（有些模型爱这么包）
    这些都能救回来，救不回来的丢弃而不是抛异常——判定失败要降级，不能崩。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        key = k.strip().replace(" ", "")
        # 槽位 ID 统一成 A1/A3a/B2 这种大写字母 + 数字 + 可选小写后缀
        if len(key) >= 2 and key[0].isalpha():
            key = key[0].upper() + key[1:]
        if isinstance(v, dict) and set(v.keys()) & {"value", "val", "内容"}:
            v = v.get("value") or v.get("val") or v.get("内容")
        out[key] = v
    return out


def _degraded(reason: str) -> dict:
    """降级结果：判定本身出了问题时，退回「全当没抽到，直接出信息卡」。

    这条路径必须存在——抽取/判定偶发失败时若抛异常，agent loop 会把
    traceback 当工具结果塞回上下文，模型多半会自行脑补一个判定继续写，
    整条闸门静默失效。宁可多问用户一轮，也不能悄悄放行。
    """
    # ⚠️ 问句保持**学科无关**。这里原本写死了「催化剂体系、峰值 FE…」等
    # CO2RR 专用项——降级路径是所有学科共用的，写死专用问句会让别的方向
    # 被问一堆不相干的东西，模型往往就顺着这些问题编一个电催化设定。
    return {
        "ready": False,
        "instruction": (
            f"判定未能正常完成（{reason}）。请直接向用户出一张信息卡，"
            "把写作所需的关键信息逐条问清：研究对象、本文要解决的问题与增量、"
            "核心结果（含具体数值与单位）、支撑结论的证据来自哪些方法、"
            "以及稿件用中文还是英文。"
            "不要在信息不明的情况下开写，也不要编造数值。"
        ),
        "ask_exactly_n": 5,
        "missing": [],
        "assumptions_do_not_ask": [],
        # 降级路径也给这个字段（空表）。缺字段比空字段危险——模型看不到它时
        # 往往自行脑补一份产出计划，而降级的前提正是「什么都没判准」。
        "output_plan": [],
        "auto_fill": [],
        "never_fill": [
            "任何未由用户提供的实验数值、测量结果或统计量",
            "任何未由用户提供的图谱峰位、归属与由此得出的结论",
            "参考文献（严禁编造）",
            "用户未声明做过的实验、计算或调查及其结果",
        ],
        "max_questions": 5,
        "degraded": True,
    }


def check(discipline: str, task_type: str, slots: dict) -> dict:
    """判定信息是否齐备。**任何情况下都不抛异常**——失败走 _degraded 降级。

    discipline: 学科 key（如 co2rr）。未登记时退到 general 兜底表按通用门槛判，
                **不再直接放行**（放行等于闸门对该学科静默失效）。
    task_type : full/abstract/intro/results/discussion/methods/polish
    slots     : {"A1": "Cu2O 衍生多孔 Cu", "A3a": "FE 70% @ -1.1V", "A6": [], ...}
                由 LLM 抽取填入；没抽到的传 null 或干脆不传。
                ⚠️ A6（机理证据）传空列表 [] 表示「用户明确说没做」，
                不传/传 null 表示「还不知道」——两者语义不同，前者不算缺。

    返回：
      {"ready": bool,
       "instruction": "...",                    # 祈使句，直接告诉模型下一步做什么
       "ask_exactly_n": int,                    # 信息卡该列几项，多一项都算过度追问
       "missing": [{"id","name","ask","options"?}],      # A 层缺失 → 要问
       "assumptions_do_not_ask": ["...", ...],  # B 层缺失 → 标进正文，**不要问**
       "output_plan": [{"id","name","value","source",...}],  # 成稿形态 → 闸门二呈现
       "auto_fill": [...],                      # C 层：模型可填但要打【待核实】
       "never_fill": [...],                     # 铁律：绝不可填
       "max_questions": int}

    output_plan 与前三者的区别：missing/assumptions 说的是**内容**（正文里写什么、
    哪些要标待核实），output_plan 说的是**交付物形态**（语言/格式/模板/风格）。
    它不进信息卡，而是在闸门二连同大纲一起给用户过目——见 _output_plan 文档。

    ⚠️ 字段名带 _do_not_ask 后缀是刻意的：早先叫 assumptions 时，
    模型把它当成待确认清单，把 1 项追问膨胀成 10 项。给 LLM 看的数据结构，
    字段名本身就是提示词。
    """
    try:
        return _check_inner(discipline, task_type, slots)
    except Exception as e:  # 判定绝不能把异常抛给 agent loop，见 _degraded
        return _degraded(f"{type(e).__name__}: {e}")


def _output_plan(output_rules: dict, slots: dict, task: str) -> list[dict]:
    """产出形态槽（O1~O4）→ 一张「成稿会长什么样」的计划表。

    ⚠️ **刻意不混进 assumptions_do_not_ask**，这是本函数存在的理由。
    产出四项恒定 4 条、且多数时候全取默认值；混进去会把一张本该 6 条的
    assumptions 表撑到 10 条，重演「模型把 assumptions 读成待办清单」那个老毛病
    （见 check() 文档：字段名本身就是提示词）。分成独立字段后语义也更准：
    assumptions 说的是「正文里要标注的内容假设」，本表说的是「交付物的形态」，
    两者给用户看的方式完全不同——前者写进正文，后者进闸门二的产出计划。

    每项形如：
      {"id","name","value","source":"user|default","note","affects"}
    source=user 表示用户明说过，default 表示取的默认值——**闸门二呈现时
    必须把这个区分显示出来**，否则用户不知道哪些是自己定的、哪些是系统替他定的。
    """
    plan: list[dict] = []
    for sid, spec in (output_rules.get("slots") or {}).items():
        if not isinstance(spec, dict):
            continue
        # 判据表里标了 disabled 的槽整条摘掉——不给用户看一个当前用不了的选项。
        # 停用某项功能时改 json 即可，不动代码（见 readiness_output.json 的
        # _disabled_comment）。
        if spec.get("disabled"):
            continue
        if task not in (spec.get("tasks") or []):
            continue
        val = slots.get(sid)
        filled = _is_filled(val)
        item = {
            "id": sid,
            "name": spec.get("name", sid),
            "value": val if filled else spec.get("default"),
            "source": "user" if filled else "default",
            "affects": spec.get("affects", ""),
        }
        if not filled and spec.get("assumption"):
            item["note"] = spec["assumption"]
        if spec.get("critical"):
            item["critical"] = spec["critical"]
        if spec.get("options"):
            item["options"] = spec["options"]
        plan.append(item)
    return plan


def _check_inner(discipline: str, task_type: str, slots: dict) -> dict:
    """check() 的实现体。可以抛异常，由 check() 兜住降级。"""
    rules = load_rules(discipline)
    fellback = False
    if rules is None:
        # 未登记学科 → 退到通用兜底表，而不是直接放行。
        # 放行等于闸门对该学科静默失效（见 _FALLBACK_DISCIPLINE 处注释）。
        rules = load_rules(_FALLBACK_DISCIPLINE)
        fellback = True
    if rules is None:
        # 兜底表本身也读不到（文件缺失/JSON 损坏）→ 退回「全当没抽到」。
        # 与 _degraded 同一原则：宁可多问用户一轮，也不能悄悄放行。
        return _degraded(f"判据表缺失：{discipline} 与兜底表 {_FALLBACK_DISCIPLINE} 均不可用")

    # 产出形态槽（语言/格式/模板/风格）与学科表合并。恒定加载，与学科无关。
    output_rules = load_output_rules()
    slots_spec = _merged_slots(rules, output_rules)

    task = (task_type or "full").strip().lower()
    slots = _normalize_slots(slots)
    known_tasks = rules.get("task_types") or {}
    if task not in known_tasks:
        task = "full"

    # 润色类任务只需要原文，不套用性能槽位
    if task == "polish":
        has_src = _is_filled(slots.get("原文") or slots.get("source_text"))
        # 产出形态仍要定：润色同样产出 docx/tex，排版规范照样按语言与格式分叉。
        # 但四项都是 soft，缺了只标假设、不拦人。
        return {
            "ready": has_src,
            "instruction": (
                ("可以润色。" if has_src else
                 "缺待润色的原文，请用户贴原文或上传附件，不要自己造一段来改。")
                + _OUTPUT_PLAN_INSTRUCTION),
            "ask_exactly_n": 0 if has_src else 1,
            "missing": [] if has_src else [
                {"id": "SRC", "name": "待润色的原文", "ask": "请把要润色的原文贴给我，或作为附件上传"}],
            "assumptions_do_not_ask": _conflict_notes(output_rules, slots),
            "output_plan": _output_plan(output_rules, slots, "polish"),
            "auto_fill": rules.get("auto_fill", []),
            "never_fill": rules.get("never_fill", []),
            "max_questions": rules.get("max_questions", 5),
            "fallback_discipline": fellback or None,
        }

    missing: list[dict] = []
    assumptions: list[str] = []

    output_slot_ids = set(output_rules.get("slots") or {})

    for sid, spec in slots_spec.items():
        # 产出形态槽走 output_plan，不进 missing/assumptions —— 见 _output_plan 文档。
        # ⚠️ 判据是「该 ID 只由产出表提供」：学科表若仍留着同 ID 的槽（迁移未完成），
        # _merged_slots 已让学科表胜出，那份仍按原有的 soft/hard 语义走下面的老路径。
        if sid in output_slot_ids and sid not in (rules.get("slots") or {}):
            continue
        # 该槽位对当前任务类型是否适用（仅写引言不需要电流密度等）
        if task not in (spec.get("tasks") or []):
            continue
        # A6 语义特例：显式空列表 = 用户说「都没做」，算已填
        val = slots.get(sid)
        filled = _is_filled(val) or (spec.get("allow_none") and isinstance(val, list))
        if filled:
            continue

        level = spec.get("level", "hard")
        if level == "hard":
            item = {"id": sid, "name": spec.get("name", sid), "ask": spec.get("ask", "")}
            if spec.get("options"):
                item["options"] = spec["options"]
            if spec.get("critical"):
                item["critical"] = spec["critical"]
            missing.append(item)
        elif level == "soft":
            note = spec.get("assumption") or f"{spec.get('name', sid)}未提供"
            assumptions.append(note)

    # 产出槽之间的格式冲突（如要 .tex 却传了 Word 模板）→ 说明「已忽略什么」，不追问
    assumptions += _conflict_notes(output_rules, slots)

    # 硬门槛项超过 max_questions 时截断——一次问完，别挤牙膏
    max_q = rules.get("max_questions", 5)
    overflow = []
    if len(missing) > max_q:
        overflow = missing[max_q:]
        missing = missing[:max_q]
        assumptions.append(
            f"另有 {len(overflow)} 项未确认（{', '.join(o['name'] for o in overflow)}），"
            "本轮未问，写作时留占位符")

    # instruction 用祈使句直接告诉模型该问几项——只回数据的话，模型会把
    # assumptions（本是「已替你决定好的默认值」）也读成待确认项，
    # 实测把 1 项追问膨胀成 10 项。判定结果必须自带执行指令。
    if missing:
        ids = "、".join(f"【{m['id']}】{m['name']}" for m in missing)
        instruction = (
            f"信息不齐。信息卡**只列这 {len(missing)} 项待确认**：{ids}。"
            f"assumptions 里的 {len(assumptions)} 条是已替用户决定好的默认值，"
            "**不是待问项**——可以作为「已填/推测」列出让用户过目，"
            "但绝不要写成问题、不要加「请补」「请确认」。"
            "信息卡之外不要附正文草稿。"
        )
    else:
        # ⚠️ **不要在这里写「闸门一通过（信息齐备）」这类可以被原样转述的判定句。**
        # 实测（2026-08-22，deepseek 官方 API）模型会把这句抄进**回复正文的第一句**：
        #   「闸门一已通过（信息齐备）。闸门二：你给了素材但没说怎么组织，我先出提纲」
        # 判定过程属于思考，不该出现在给用户的成品里。改系统提示词压了两轮都没压住
        # （从第 0 字符挪到第 18 字符而已）——与 assumptions → assumptions_do_not_ask
        # 那次同一个道理：**提示词是背景，工具返回值是眼前的事实**，
        # 模型照着返回值的措辞写。所以这里只讲「要做什么」，不给可转述的判定句。
        instruction = (
            "可以动笔。⚠️ 判定过程（是否齐备、走到第几道闸门）属于你的思考，"
            "**一个字都不要写进给用户的正文**，正文第一句就是成品本身。"
            "assumptions 里的每一条都要在正文相应位置"
            "按假设标注（用【待核实：xxx】），并汇总进文末「待核实清单」。"
            "不要再向用户确认这些项。"
            "⚠️ **信息齐 ≠ 可以直接写全文**：用户已给大纲/明确顺序、"
            "或让你扩写已有草稿 → 直接写；否则先呈现「大纲 + 产出计划」并停下等确认。"
        )

    instruction += _OUTPUT_PLAN_INSTRUCTION

    return {
        "ready": not missing,
        "instruction": instruction,
        "ask_exactly_n": len(missing),
        "missing": missing,
        "assumptions_do_not_ask": assumptions,
        "output_plan": _output_plan(output_rules, slots, task),
        "auto_fill": rules.get("auto_fill", []),
        "never_fill": rules.get("never_fill", []),
        "max_questions": max_q,
        # 走了兜底表时明说。不标的话，用户与后续排查都看不出这篇是按通用门槛
        # 判的、还是按某个专用学科判的——两者该问的东西差别很大。
        "fallback_discipline": fellback or None,
    }
