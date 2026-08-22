"""给 uvicorn 日志加上新加坡时间（UTC+8）时间戳。

原始输出没有任何时间信息，排查时无法把一行日志对上具体时刻：

    INFO:     192.0.2.23:52132 - "POST /v1/chat/completions HTTP/1.1" 200 OK

加上之后：

    2026-08-21 14:32:07 +0800 INFO     192.0.2.23:52132 - "POST /v1/chat/completions HTTP/1.1" 200 OK

## 为什么固定 UTC+8 而不用本机时区

服务器是云主机，系统时区通常是 UTC；开发机在本地时区。同一份日志在两处
渲染出不同时刻，对时会出错。这里**固定东八区**（新加坡/北京同为 UTC+8，
且均不使用夏令时，全年恒定 +08:00），使日志时刻与团队实际作息一致，
且服务器与开发机输出可直接比对。

⚠️ 不依赖 `TZ` 环境变量、不调 `time.tzset()`（Windows 上没有该函数），
也不改进程全局时区——只影响日志格式化，不影响 `Deadline` 等业务逻辑。
`Deadline` 用的是单调钟，本来就与挂钟时区无关。

## 为什么用 logging 配置而不是 `--log-config` 文件

systemd 里 uvicorn 是当作 CLI 二进制起的（见 deploy/sci-writer.service），
再加一个 yaml/json 文件意味着部署时多一份要同步的产物。改成在
`src/app.py` import 时调用 `setup_logging()`，三条启动路径——systemd 的
uvicorn CLI、本地 `uv run uvicorn`、`python -m src.app`——全都覆盖到，
且不用给任何一条加参数。

## ⚠️ 时序：走 CLI 时我们**永远是后到的那个**

这是本模块唯一的难点，前两版都栽在这里：

    Config.__init__(log_config=LOGGING_CONFIG)   # 默认参数，定义时即绑定
        └── 末尾直接调用 self.configure_logging()  # dictConfig 在此跑完
    ...然后才 import "src.app"                    # 我们的代码在这一步才运行

也就是说，`setup_logging()` 执行时 handler 与 formatter **已经实例化完毕**。
两条走不通的路，别再试：

1. **改 `LOGGING_CONFIG` 字典** —— 它不会被再读一次（默认参数已绑定旧对象）
2. **只改 formatter 类** —— 影响不到已经建好的实例

真正有效的是**就地改活着的 formatter 实例**（`_retrofit_existing_handlers`）。

## ⚠️ 不能把 formatter 换成标准 `logging.Formatter`

`%(levelprefix)s`、`%(status_code)s` **不是 record 上的属性**，而是 uvicorn
的 formatter 在自己的 `formatMessage()` 里现场塞进去的。换成标准 Formatter
会每行都炸 `KeyError: 'levelprefix'`（已实测）。所以只覆盖 `formatTime`
并在 fmt 前面拼 `%(asctime)s`，其余全部留给 uvicorn 原本的类。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

# 新加坡 / 北京：全年恒定 UTC+8，无夏令时。
SGT = timezone(timedelta(hours=8), "SGT")

# 时间在前，等宽的 levelname 在后，尽量贴近 uvicorn 原来的观感。
# levelname 占 8 位是 uvicorn 默认 `%(levelprefix)s` 的宽度（"INFO:" + 5 空格）。
_FMT = "%(asctime)s %(levelname)-8s %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S %z"


def _sgt_format_time(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
    """`logging.Formatter.formatTime` 的替代实现，按东八区渲染。

    独立成函数（而不是只做类方法）是为了能绑到**已经存在的 formatter 实例**
    上——见 `_retrofit_existing_handlers`，那里必须保留 uvicorn 原类的
    着色逻辑，只换时间这一件事。

    默认实现走 `time.localtime`，取进程所在时区（服务器上是 UTC），
    正是要绕开的。
    """
    dt = datetime.fromtimestamp(record.created, tz=SGT)
    return dt.strftime(datefmt or _DATEFMT)


class SGTFormatter(logging.Formatter):
    """把 record 的时间按东八区渲染。用于兜底路径（非 uvicorn 启动）。"""

    formatTime = _sgt_format_time


def _patch_uvicorn_classes() -> bool:
    """给 uvicorn 的两个 formatter **类**注入东八区 formatTime。

    只负责「时间怎么渲染」这半件事，**不管 fmt 字符串**——拼 `%(asctime)s`
    交给 `_retrofit_existing_handlers` 对实例做。两边分工不能混：若在这里
    包 `__init__` 去改 fmt，`--reload` 重建 formatter 时会和 retrofit 叠加，
    出现两个时间戳。

    这一步是为了覆盖**日后**才实例化的 formatter（`--reload` 子进程、
    `uvicorn.run()` 路径），它们建好后 fmt 由 retrofit 再补。

    返回是否成功。uvicorn 未安装或内部结构变动时返回 False。
    """
    try:
        from uvicorn.logging import AccessFormatter, DefaultFormatter
    except Exception:  # noqa: BLE001 —— 纯展示路径，绝不能因为日志格式让服务起不来
        return False

    for cls in (DefaultFormatter, AccessFormatter):
        cls.formatTime = _sgt_format_time  # type: ignore[method-assign]
    return True


# uvicorn 装好 handler 的那几个 logger。`uvicorn` 是父 logger（启动那几行
# "Started server process" 走它），`uvicorn.access` 是 HTTP 访问行。
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def _retrofit_existing_handlers() -> bool:
    """给**已经装好**的 uvicorn handler 换上带东八区时间的 formatter。

    ⚠️ 这才是走 uvicorn CLI 时唯一有效的时机。前面两版都失败在同一个原因上：

        Config.__init__ 的签名是 `log_config=LOGGING_CONFIG`（默认参数在
        函数定义时就绑定），且 `__init__` **末尾直接调用 configure_logging()**
        ——而 CLI 是「先建 Config，再 import app」。也就是说我们的代码
        运行时，dictConfig 已经跑完，handler 和 formatter 全部实例化完毕。

    改 LOGGING_CONFIG 字典（第一版）和改 Formatter 类（第二版）都太晚了：
    前者根本没被再读一次，后者影响不到已经建好的实例。
    **能改的只有那些活着的 handler 对象本身。**

    做法是保留每个 handler 现有 formatter 的 `_fmt`（里面有 uvicorn 的
    levelprefix / status_code 等着色字段，重写会丢掉颜色和对齐），
    只在最前面拼上 `%(asctime)s`，并换成本模块的 SGTFormatter。
    """
    found = False
    for name in _UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            old = handler.formatter
            if old is None:
                # 没有 formatter 的 handler 用默认渲染，直接给一个我们的。
                handler.setFormatter(SGTFormatter(_FMT, _DATEFMT))
                found = True
                continue
            fmt = getattr(old, "_fmt", None)
            # 已经带过时间戳就跳过（重复调用 / 父子 logger 共享 handler）
            if fmt and "%(asctime)s" in fmt:
                found = True
                continue
            new_fmt = f"%(asctime)s {fmt}" if fmt else _FMT
            # ⚠️ 不能换成普通 Formatter。`%(levelprefix)s` / `%(status_code)s`
            # **不是 record 上的属性**，而是 uvicorn 的 formatter 在自己的
            # `formatMessage()` 里现场塞进 record 的。用标准 Formatter 渲染
            # 会 KeyError: 'levelprefix'（已实测，每行日志都炸一个 traceback）。
            #
            # 所以就地改**这个实例**：只换 formatTime（时间→东八区）和
            # _fmt/_style（前面拼上 asctime），其余行为——着色、levelprefix
            # 的生成——全部留给它原本的类。
            old.formatTime = _sgt_format_time.__get__(old, type(old))
            old._fmt = new_fmt
            old._style._fmt = new_fmt
            old.datefmt = _DATEFMT
            found = True
    return found


def setup_logging() -> None:
    """装好东八区日志格式。import src.app 时自动调用，重复调用无副作用。"""
    # 1) 改类：覆盖走 `uvicorn.run()`（python -m src.app）等尚未实例化的路径，
    #    也让 --reload 子进程重建 formatter 时拿到正确的行为。
    _patch_uvicorn_classes()

    # 2) 改已存在的 handler：覆盖 uvicorn CLI 路径（systemd 用的就是这条）。
    patched = _retrofit_existing_handlers()

    # 3) 兜底：进程根本不是由 uvicorn 启动（测试直接 import），
    #    给 root logger 配一个同样格式的 handler。
    #    已有 handler 时不重复添加，避免每行日志打两遍。
    if not patched:
        root = logging.getLogger()
        if not root.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(SGTFormatter(_FMT, _DATEFMT))
            root.addHandler(handler)
            root.setLevel(logging.INFO)
