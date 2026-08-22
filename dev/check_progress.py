"""验思考过程摘要（`src/progress.py`）—— 尤其是**不抛异常**这条底线。

跑法：uv run python dev/check_progress.py

为什么单独验：progress 是纯展示路径，为了好看让整轮对话崩掉不可接受
（模块文档里写着「拿不准的一律退回通用摘要，绝不抛异常」）。
而它的输入全是**模型生成的自由结构**——slots 可能整体传成 JSON 字符串、
值可能嵌一层 {"value":…}、可能是 list、可能是占位写法。
readiness 那边有 `_normalize_slots` 救，展示这边也得自己扛。

check_readiness 的摘要还要验「说人话」：报出缺哪几项、抽到了什么，
而不是原来那句干巴巴的「已抽取 4 项」。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import progress

FAILED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global FAILED
    print(f"  {'ok  ' if cond else 'FAIL'} {name}{('  ← ' + detail) if detail and not cond else ''}")
    if not cond:
        FAILED += 1


print("\n[1] check_readiness 调用摘要：列抽到的值，不是槽位 ID")
s = progress.describe_call("check_readiness", {
    "discipline": "co2rr", "task_type": "intro",
    "slots": {"A1": "Cu2O 衍生铜", "A2": "C2H4"}})
check("含学科与任务", "co2rr" in s and "intro" in s, s)
check("列出抽到的值", "Cu2O 衍生铜" in s, s)
check("不暴露槽位 ID", "A1" not in s, s)

s = progress.describe_call("check_readiness", {"discipline": "co2rr", "slots": {}})
check("空 slots → 明说未抽到", "未抽到" in s, s)

# ⚠️ 占位写法必须当成「没填」。当成有值就会报出一堆「已抽取」其实全是空壳，
# 与 readiness._EMPTY_WORDS 是同一套判据（两处各留一份，见 progress 注释）。
s = progress.describe_call("check_readiness", {
    "slots": {"A1": "未提供", "A2": "—", "A3": "[待补充]", "A4": "N/A"}})
check("占位写法识别为没填", "未抽到" in s, s)


print("\n[1b] 槽位值不被过度截断（2026-08-22 线上样本）")
# ⚠️ 用**线上真实请求**的 13 个槽位值，不是编的短样例。旧的 18/34 预算下
# 每一项都溢出，性能数据被截在数字中间（`分电流密度 219 …` 看不出是 219
# 还是 21），用户以为思考过程坏了——实际一个字没少，是展示预算太紧。
_REAL_SLOTS = {
    "A1": "Ag 单原子锚定于 Cu2O 衍生多孔铜骨架（Ag1/OD-Cu）",
    "A2": "C2H4 为主产物，同时关注 C2+ 总选择性",
    "A3a": "C2H4 FE 峰值 68.3% @ -1.05 V vs RHE",
    "A3b": "总电流密度 320 mA cm-2，C2H4 分电流密度 219 mA cm-2",
    "A4": "flow cell，气体扩散电极（GDE），1 M KOH",
    "A5": "新催化剂结构/活性位点设计（Ag 单原子）+ 机理新认识",
    "A6": "原位拉曼、原位 XAS（XANES+EXAFS）、DFT 计算 *CO 二聚能垒",
    "B1": "纯 OD-Cu、商业 Cu 纳米颗粒、物理混合 Ag+Cu2O",
    "B2": "300 mA cm-2 恒流 120 h，FE 68.3%→61.9%",
    "B3": "research article，Nature Communications，约 6000 词",
    "B4": "Ag 单原子 → 调控邻近 Cu *CO 覆盖度 → 降低 C-C 偶联能垒 → C2H4 选择性提升",
    "B5": "en",
    "X1": "Ag 负载量 0.8 wt%，孔径 50-100 nm",
}
s = progress.describe_call("check_readiness", {
    "discipline": "co2rr", "task_type": "full", "slots": _REAL_SLOTS})
# 性能数据是最不能截的：截在数字中间会让用户误判模型抽错了
check("电流密度完整（不截在数字中间）", "219 mA cm-2" in s, s)
check("FE 峰值带电位完整", "-1.05 V vs RHE" in s, s)
check("催化剂体系带括号完整", "（Ag1/OD-Cu）" in s, s)
check("稳定性数据完整", "68.3%→61.9%" in s, s)
# ⚠️ 13 项**全部**列出，不折叠。折掉任何一项都可能正好折掉抽错的那项，
# 而这一段是唯一能发现抽取错误的地方。
check("13 项全部列出", s.count("\n     · ") == 13, f"{s.count(chr(10) + '     · ')} 项")
check("条数与列出行数一致", "已抽取 13 项" in s, s)
check("不再有「未列出」的折叠说明", "未列出" not in s, s)
# 全列之后每一项都要能对上原值（抽查最靠后的几项——旧实现正是从这里开始折叠的）
check("末尾项完整（稿件语言）", "\n     · en" in s, s)
check("靠后项完整（对照组）", "纯 OD-Cu、商业 Cu 纳米颗粒、物理混合 Ag+Cu2O" in s, s)

# ⚠️ 逐项一行：槽位值自身含顿号（`原位拉曼、原位 XAS…`），用顿号当分隔符
# 时分不清哪个是分隔哪个是值的一部分。
check("逐项换行而非顿号连成一串", "\n     · " in s, s)

# 上限仍要生效——防模型把整段用户输入塞进一个槽位
_huge = progress.describe_call("check_readiness", {"slots": {"A1": "很长的值" * 100}})
check("超长值仍被截断", "…" in _huge and len(_huge) < 200, f"{len(_huge)} 字符")


print("\n[2] check_readiness 结果摘要：报出缺哪几项")
r = json.dumps({
    "ready": False, "ask_exactly_n": 2,
    "missing": [{"id": "A5", "name": "本文增量"}, {"id": "A6", "name": "机理证据"}],
    "assumptions_do_not_ask": ["测试构型为推断值", "未提供稳定性数据"],
}, ensure_ascii=False)
s = progress.describe_result("check_readiness", r)
check("报缺失项名字", "本文增量" in s and "机理证据" in s, s)
check("报条数", "2" in s, s)
check("报默认值条数", "2 项" in s, s)

r = json.dumps({"ready": True, "assumptions_do_not_ask": [],
                "fallback_discipline": True}, ensure_ascii=False)
s = progress.describe_result("check_readiness", r)
check("齐备时说可以动笔", "可以动笔" in s, s)
# ⚠️ fallback_discipline 是 True/None 不是学科名，拼进去会显示「走 True 兜底」
check("兜底表告警不显示 True", "True" not in s, s)
check("兜底表有告警", "general" in s or "兜底" in s or "通用门槛" in s, s)

# assumptions 很长时不能盖过判定结论
r = json.dumps({"ready": True,
                "assumptions_do_not_ask": [f"第{i}条假设" * 10 for i in range(6)]},
               ensure_ascii=False)
s = progress.describe_result("check_readiness", r)
check("长 assumptions 被截断", len(s) < 400, f"{len(s)} 字符")
check("仍报出总条数", "6 项" in s, s)


print("\n[3] ⚠️ 底线：任何畸形输入都不抛异常")
weird_args = [
    {"slots": '{"A1": "字符串形态的 JSON"}'},   # 整体传成字符串
    {"slots": {"A1": {"value": "嵌一层"}}},     # 值嵌 value
    {"slots": {"A1": ["列表", "值"]}},          # 值是 list
    {"slots": {"A1": None}},                    # None
    {"slots": "不是 JSON 的字符串"},
    {"slots": 12345},
    {"slots": [1, 2, 3]},
    {},
    {"discipline": None, "task_type": None, "slots": None},
]
for i, a in enumerate(weird_args):
    try:
        out = progress.describe_call("check_readiness", a)
        check(f"畸形参数 #{i + 1} 不抛异常", isinstance(out, str) and bool(out))
    except Exception as e:  # noqa: BLE001 —— 正在验的就是「不该抛」
        check(f"畸形参数 #{i + 1} 不抛异常", False, f"{type(e).__name__}: {e}")

check("值嵌 value 时取到内层",
      "嵌一层" in progress.describe_call("check_readiness", {"slots": {"A1": {"value": "嵌一层"}}}))
check("字符串形态的 slots 能救回",
      "字符串形态" in progress.describe_call("check_readiness", {"slots": '{"A1": "字符串形态的 JSON"}'}))

weird_results = [
    '{"ready": true}',
    '{"ready": false, "missing": "不是列表"}',
    '{"ready": false, "missing": [null, 1, "字符串"]}',
    '{"ready": false, "missing": [{}]}',
    '{"ready": null, "assumptions_do_not_ask": "不是列表"}',
    '{"ready": true, "assumptions_do_not_ask": [null, 123]}',
    "", "不是 JSON", "{截断的 JSON",
]
for i, r in enumerate(weird_results):
    try:
        out = progress.describe_result("check_readiness", r)
        check(f"畸形返回 #{i + 1} 不抛异常", isinstance(out, str))
    except Exception as e:  # noqa: BLE001
        check(f"畸形返回 #{i + 1} 不抛异常", False, f"{type(e).__name__}: {e}")


print("\n[4] 回归：其它工具的摘要没被改坏")
check("检索文献", "检索文献" in progress.describe_call(
    "search_paper_smart", {"query": "CO2 reduction"}))
check("生成文档", "生成文档" in progress.describe_call(
    "generate_file", {"format": "docx", "lang": "en"}))
check("命中统计", "命中" in progress.describe_result(
    "search_paper_smart", "命中约 985 篇，返回 8 条"))
check("行首列表标记被转义",
      "\u200b" in progress.describe_result("x", "1. 第一条\n2. 第二条"))

# 伪流式：**只切本地拼接的工具摘要**（见 progress.py 同名注释块）。
# ⚠️ 它不会让内容真的逐渐产生（切出来的帧仍在同一毫秒内发出），
# 目的是让按帧重绘的前端渲染出逐字推进的观感。这里能验的只有
# 「切得对不对、有没有丢字」，**验不了前端观感**——那只能真的打开看。
print("\n[伪流式：按字符切本地摘要]")
_frame = progress.frame_call("check_readiness", {
    "discipline": "co2rr", "task_type": "full", "slots": _REAL_SLOTS})
_p = progress.split_pseudo_stream(_frame)
check("大摘要被切成多帧", len(_p) > 100, f"{len(_p)} 帧")
# ⚠️ 最要紧的一条：只切位置，不动内容。少一个字都是丢字。
check("拼接后逐字符无损", "".join(_p) == _frame)

# 打字机要的是**均匀**的字符速率——按行切时 `en` 2 字符、机理证据 122 字符，
# 差 60 倍，观感依旧一顿一顿。按字符切之后每帧应当基本等大。
_sizes = {len(x) for x in _p}
check("帧大小均匀（不再随行长波动）", max(_sizes) <= 4, f"帧大小集合 {sorted(_sizes)}")

# ⚠️ 换行不该落在一帧开头——前端会先插空行再补内容，视觉抖动。
# 例外是**第一帧**：frame_call 刻意以 `\n\n` 开头做分隔，那是内容本身的
# 一部分（前一条摘要与本条之间的空行），不是切分制造的。
check("换行不落在帧首（首帧除外）",
      not any(x.startswith("\n") for x in _p[1:]),
      str([x for x in _p[1:] if x.startswith("\n")][:3]))
# ⚠️ 零宽转义必须与它保护的行首标记留在同一帧，否则前端拼接后转义失效
_esc = progress.frame_result("search_paper_smart", "1. 第一篇\n2. 第二篇")
_pe = progress.split_pseudo_stream(_esc)
check("拼接后逐字符无损（含零宽）", "".join(_pe) == _esc)
check("零宽不落在帧首", not any(x.startswith("​") for x in _pe))

check("短摘要原样返回", progress.split_pseudo_stream("好") == ["好"])
check("空串返回空列表", progress.split_pseudo_stream("") == [])

# ⚠️ **模型生成的推理不参与切分**，它本来就是真流式的。
# 这个函数已删除，断言它不存在，防止有人「优化」时又把模型输出也切一遍。
print("\n[模型推理不被切分]")
check("split_think_frames 已删除", not hasattr(progress, "split_think_frames"))
check("split_frame_lines 已删除（改为按字符切）",
      not hasattr(progress, "split_frame_lines"))

print()
if FAILED:
    print(f"✗ {FAILED} 项失败")
    sys.exit(1)
print("✓ 全部通过")
