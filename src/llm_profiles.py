"""
上游 LLM 多 profile 管理：从 profiles.json 读取预设，按请求 model 字段选对应上游。

支持「一个服务对接多个上游模型」：广场请求里 model=deepseek / model=qwen / ... 时，
路由到不同 base_url + key + 模型名。凭证存本地 profiles.json（不入库），也支持用
${ENV_VAR} 占位符引用环境变量避免明文落盘。

profiles.json 格式：
{
  "profiles": [
    {"name": "minimax", "model": "MiniMax-M3",    "base_url": "https://llmapi.paratera.com/v1", "api_key": "${PRL_API_KEY}"},
    {"name": "deepseek", "model": "deepseek-v4-pro", "base_url": "https://api.deepseek.com",
     "api_key": "${DS_API_KEY}",
     "identity": {"provider": "DeepSeek", "api_channel": "DeepSeek 官方 API"},
     "request_overrides": {"thinking": {"type": "enabled"}}}
  ],
  "default": "deepseek"
}
- 匹配规则：请求 model 先按 name 精确匹配，再按 model 名匹配，最后回退 default。
- api_key 支持 ${ENV_VAR} 占位符（与 mcp_servers.json 一致），未设环境变量替换为空并告警。
- identity 是用于回答模型身份问题的配置元数据；服务端会按本轮实际 profile 动态注入。
- request_overrides 是可信本地配置，会附加到该 profile 的每次上游请求；核心路由字段不可覆盖。
- native_reasoning 声明「该上游把思维链放在 reasoning_content 字段」。带 thinking 开关的
  profile 不必重复声明（app.py 会一并识别）；用于**默认就开着思考模式、不接受 thinking
  参数**的上游，如 paratera 托管的 DeepSeek——实测它不带任何参数也回 reasoning_content。
  漏声明的后果是服务端按单通道去切一条本来就只有正文的流，正文会被缓冲住。

向后兼容：无 profiles.json 时，用环境变量 PRL_BASE_URL/PRL_API_KEY/PRL_MODEL 组成单
profile，行为与改造前一致。
"""
from __future__ import annotations

import os
import re
import json
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
PROFILES_FILE = BASE_DIR / "profiles.json"

# 用环境变量兜底的单 profile（无 profiles.json 时用），与旧版行为一致
_ENV_BASE_URL = os.environ.get("PRL_BASE_URL", "https://llmapi.paratera.com/v1")
_ENV_API_KEY = os.environ.get("PRL_API_KEY", "")
_ENV_MODEL = os.environ.get("PRL_MODEL", "MiniMax-M3")
# 120 而非 60：单次上游调用实测能跑到 48.7s（长上下文 prefill），写长正文的
# 收尾调用只会更久。注意实际生效值是 min(这个值, Deadline 剩余预算)，所以
# 调大它不会让请求失控——真正的总闸是 app.py 的 REQUEST_BUDGET。
_ENV_TIMEOUT = float(os.environ.get("PRL_TIMEOUT", "120"))

# 上游请求超时（所有 profile 共用）
TIMEOUT = _ENV_TIMEOUT


@dataclass
class Profile:
    name: str          # profile 名，也作为对外的 model id（请求里 model=这个）
    model: str         # 真正传给上游的模型名
    base_url: str      # 上游 baseUrl
    api_key: str       # 上游 key（已展开 ${ENV}）
    identity: dict = field(default_factory=dict)  # 可公开的模型身份元数据，不含凭证
    request_overrides: dict = field(default_factory=dict)  # profile 固定附加的请求参数
    # 上游是否把思维链放在独立的 reasoning_content 字段里（与 content 同级）。
    # 影响服务端如何分流思考/正文：为真时不再靠模型自写标记去切（见 app.py 的
    # profile_thinking_enabled / thinksplit.make_splitter）。
    # ⚠️ 与 request_overrides.thinking 是**两件事**：有的上游默认就开着思考模式、
    # 不需要我们发参数（实测 paratera 的 DeepSeek-V4-Pro-0813 即如此）。
    native_reasoning: bool = False


def _expand(value: str) -> str:
    """把 ${ENV_VAR} 占位符替换成环境变量值。未设则替换为空并告警。"""
    if not isinstance(value, str):
        return value

    def _sub(m):
        var = m.group(1)
        v = os.environ.get(var)
        if v is None:
            print(f"[profiles] 警告：环境变量 {var} 未设置，profiles.json 里的 ${{{var}}} 替换为空")
            return ""
        return v

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", _sub, value)


def _load_raw() -> dict | None:
    """读 profiles.json，不存在返回 None。"""
    if not PROFILES_FILE.exists():
        return None
    try:
        return json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[profiles] profiles.json 解析失败：{e}，回退到环境变量单 profile")
        return None


_PROFILES: list[Profile] = []
_PROFILES_BY_NAME: dict[str, Profile] = {}
_DEFAULT: Profile | None = None


def _init():
    """加载所有 profile。无 profiles.json 时用环境变量组单 profile。"""
    global _PROFILES, _PROFILES_BY_NAME, _DEFAULT
    raw = _load_raw()
    if raw is None:
        # 向后兼容：环境变量单 profile
        p = Profile(name=_ENV_MODEL, model=_ENV_MODEL, base_url=_ENV_BASE_URL, api_key=_ENV_API_KEY)
        _PROFILES = [p]
        _PROFILES_BY_NAME = {p.name: p}
        _DEFAULT = p
        print(f"[profiles] 无 profiles.json，使用环境变量单 profile：{p.name} @ {p.base_url}")
        return

    items = raw.get("profiles") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        print("[profiles] profiles.json 无有效 profiles，回退环境变量单 profile")
        p = Profile(name=_ENV_MODEL, model=_ENV_MODEL, base_url=_ENV_BASE_URL, api_key=_ENV_API_KEY)
        _PROFILES = [p]; _PROFILES_BY_NAME = {p.name: p}; _DEFAULT = p
        return

    for it in items:
        if not isinstance(it, dict):
            continue
        name = (it.get("name") or "").strip()
        if not name:
            continue
        identity = it.get("identity") or {}
        if not isinstance(identity, dict):
            print(f"[profiles] profile「{name}」的 identity 不是对象，已忽略")
            identity = {}
        request_overrides = it.get("request_overrides") or {}
        if not isinstance(request_overrides, dict):
            print(f"[profiles] profile「{name}」的 request_overrides 不是对象，已忽略")
            request_overrides = {}
        p = Profile(
            name=name,
            model=(it.get("model") or name).strip(),
            base_url=(it.get("base_url") or "").strip().rstrip("/"),
            api_key=_expand(it.get("api_key") or ""),
            identity=identity,
            request_overrides=request_overrides,
            native_reasoning=bool(it.get("native_reasoning", False)),
        )
        if not p.base_url:
            print(f"[profiles] profile「{name}」缺 base_url，跳过")
            continue
        _PROFILES.append(p)
        _PROFILES_BY_NAME[name] = p

    default_name = (raw.get("default") or "").strip() if isinstance(raw, dict) else ""
    _DEFAULT = _PROFILES_BY_NAME.get(default_name) if default_name else (_PROFILES[0] if _PROFILES else None)

    if _DEFAULT is None:
        # 全都没配成，回退环境变量
        p = Profile(name=_ENV_MODEL, model=_ENV_MODEL, base_url=_ENV_BASE_URL, api_key=_ENV_API_KEY)
        _PROFILES = [p]; _PROFILES_BY_NAME = {p.name: p}; _DEFAULT = p

    print(f"[profiles] 已加载 {len(_PROFILES)} 个 profile：{[p.name for p in _PROFILES]}，默认 {_DEFAULT.name}")


_init()


def list_models() -> list[str]:
    """所有可用 profile 的 model id，默认 profile 始终排第一。

    清小搭没有模型选择入口，接入时可能把 ``/v1/models`` 的第一项保存为后续
    请求的 ``model``。因此返回顺序必须表达服务端默认值，不能依赖 profiles.json
    中列表的物理排列。
    """
    names = [p.name for p in _PROFILES]
    if _DEFAULT is None or _DEFAULT.name not in names:
        return names
    return [_DEFAULT.name, *(name for name in names if name != _DEFAULT.name)]


def get_profile(model: str | None) -> Profile:
    """按请求 model 字段解析 profile。无命中回退 default。

    匹配顺序：name 精确 → model 名精确 → default。
    """
    if model:
        if model in _PROFILES_BY_NAME:
            return _PROFILES_BY_NAME[model]
        for p in _PROFILES:
            if p.model == model:
                return p
        # ⚠️ 回退是**静默**的，排查时极具误导性：请求里写着 model=glm，
        # 日志 parsed 却标 model=deepseek，看起来像日志记错了。打一行出来，
        # 免得下次又对着两个不一致的 model 名猜半天。
        # 不抛异常——广场那头传什么 model 名不由我们控制，为此拒服务不值当。
        print(f"[profiles] 警告：未知 model={model!r}，回退到默认 profile "
              f"{_DEFAULT.name!r}（可选：{', '.join(_PROFILES_BY_NAME)}）")
    return _DEFAULT  # type: ignore[return-value]
