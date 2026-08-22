"""
开发调试用：快速和本地 agent 对话，不用手敲 curl。

用法：
  python dev/chat.py 你好                          # 非流式
  python dev/chat.py -s 你好                         # 流式（看逐字 + reasoning 工具调用过程）
  python dev/chat.py -i                            # 多轮交互（自动带历史，见下）
  python dev/chat.py -i 帮我写CO2RR引言              # 多轮，且先发这一句
  python dev/chat.py -is …                         # 开关型短选项可聚合（= -i -s）
  python dev/chat.py "北京到天津多远"                # 带空格用引号
  python dev/chat.py -m 系统提示词 你好              # 带 system 消息
  python dev/chat.py -M deepseek 你好              # 切上游（profiles.json 里的 profile 名）
  python dev/chat.py --base http://1.2.3.4:8001/v1 -s 你好   # 打服务器实例
  python dev/chat.py -t 600 -s 长任务…               # 放宽客户端超时

多轮模式（-i）：
  不带 -i 时每次运行只发一条消息、收完就退出，**下一次运行不记得上一次**。
  而本服务的两道闸门（信息不全→追问、逻辑不清→出提纲）天生要多轮：模型问了
  问题你得能回答，出了提纲你得能说「就按这个写」。-i 把历史攒在客户端，
  每轮连同历史一起发（服务端本身无状态，每轮都要全量 messages）。

  输入**连按两次回车**发送，所以可以直接粘贴多行素材（论文段落、数据表）。
  /reset 清空历史（保留 system）、/history 看轮数、exit 或 Ctrl-C 退出。

环境：
  默认连 http://127.0.0.1:8000，credential 取 .env 里的 AGENT_API_KEY。
  可用环境变量覆盖：AGENT_BASE_URL / AGENT_KEY / AGENT_TIMEOUT
  这三个也可以写在项目根的 .env 里（本脚本会读，override=False）。
  优先级：命令行参数 --base/--key/-t > 真实环境变量 > .env > 内置默认值。

  注意 credential 有两个名字：客户端读 AGENT_KEY，缺省时回落到服务端的
  AGENT_API_KEY——所以 .env 里只配 AGENT_API_KEY 就够，不必重复写一遍。

超时说明：
  默认 600s，**不是** 120s。早先写死 120 是照着「网关 120s 是总耗时上限」
  的旧理解来的；实际那 120s 是 socket 读超时（每收到一帧归零），带检索的
  长任务实测能正常跑到 171s。写死 120 会让这类请求被**客户端自己**掐断，
  报 ReadTimeout，看起来像服务超时，其实是本脚本放弃得太早。

  为什么是 600 而不是 300：实测「检索 + 写引言 + 生成 docx」这一条完整链路
  到写完正文就已 237s，收尾调用再花 20~40s，单节任务约需 270~290s——300s
  余量不足 50s。而写全文/写完再润色的工具轮数和正文长度都会翻倍。
  **客户端超时设长几乎没有代价**：它只是「愿意等多久」的上限，请求早结束
  就早返回，不会因为设 600 就真等 600。真正约束时长的是服务端的
  REQUEST_BUDGET 与网关读超时。设短反而会把本来能成功的请求人为判死，
  还伪装成 ReadTimeout 误导排查方向。
"""
import sys
import json
import os
from pathlib import Path

import requests

# Windows cmd 默认 GBK，强制 stdout 用 utf-8，避免中文/emoji 崩溃
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# 读项目根的 .env，这样 AGENT_TIMEOUT 等可以写在 .env 里统一管理。
# override=False：真实环境变量优先，与 app.py 的加载策略一致。
try:
    from dotenv import load_dotenv

    _env_file = Path(__file__).resolve().parent.parent / ".env"
    if _env_file.exists():
        load_dotenv(_env_file, override=False)
except ImportError:
    pass  # 没装 python-dotenv 就只用系统环境变量

BASE = os.environ.get("AGENT_BASE_URL", "http://127.0.0.1:8000/v1")
# ⚠️ 名字映射：`.env` 里服务端的密钥叫 AGENT_API_KEY，客户端这边叫 AGENT_KEY。
# 不做这个回落的话，用户在 .env 里看到 AGENT_API_KEY、以为配了就能用，
# 实际客户端读不到——又是一个「写了不生效」的坑。
# 本地测试打的就是自己的服务，两者本就该是同一个值。
KEY = (os.environ.get("AGENT_KEY")
       or os.environ.get("AGENT_API_KEY")
       or "sk-your-key")
# 客户端超时。900s：必须 > 服务端 REQUEST_BUDGET（现为 600），否则客户端先
# 放弃，永远看不到完整结果，还会伪装成 ReadTimeout 把排查方向带偏。
# 设长几乎没有代价（只是「愿意等多久」的上限，早结束就早返回）。
TIMEOUT = float(os.environ.get("AGENT_TIMEOUT", "900"))


# 不带值的开关型短选项，可以聚合成 -is / -si。带值的（-m/-M/-b/-k/-t）不参与
# 聚合——它们要吃下一个参数，混在一起会让「哪个选项拿走了值」变得不明确。
_FLAG_CHARS = "sih"


def _expand_clusters(argv):
    """把 -is 拆成 -i -s。

    没有这一步的话 `-is` 会走到 else 分支被当成消息内容发给 agent——
    和早先 `--help` 被当成消息一样的坑（那次实测返回 502）。
    只拆全部由开关字符组成的那种，`-t600` 这类不动（它不是聚合，是紧跟值）。
    """
    out = []
    for a in argv:
        if (len(a) > 2 and a[0] == "-" and a[1] != "-"
                and all(c in _FLAG_CHARS for c in a[1:])):
            out.extend("-" + c for c in a[1:])
        else:
            out.append(a)
    return out


def parse_args(argv):
    argv = _expand_clusters(argv)
    stream = False
    system = None
    model = None
    base = BASE
    key = KEY
    timeout = TIMEOUT
    interactive_mode = False
    msgs = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-s", "--stream"):
            stream = True
        elif a in ("-i", "--interactive"):
            interactive_mode = True
            stream = True  # 多轮基本都想看逐字输出与工具调用过程，默认开流式
        elif a in ("-m", "--system"):
            system = argv[i + 1]
            i += 1
        elif a in ("-M", "--model"):
            model = argv[i + 1]
            i += 1
        elif a in ("-b", "--base"):
            # 容忍带/不带 /v1 与结尾斜杠：--base http://1.2.3.4:8001 也能用
            base = argv[i + 1].rstrip("/")
            if not base.endswith("/v1"):
                base += "/v1"
            i += 1
        elif a in ("-k", "--key"):
            key = argv[i + 1]
            i += 1
        elif a in ("-t", "--timeout"):
            timeout = float(argv[i + 1])
            i += 1
        elif a in ("-h", "--help"):
            # 早先没有 help 分支，--help 会被当成消息发给 agent（实测返回 502）
            print(__doc__)
            sys.exit(0)
        else:
            msgs.append(a)
        i += 1
    return (stream, system, model, base, key, timeout,
            interactive_mode, " ".join(msgs))


def _print_attachments(atts):
    if not atts:
        return
    print(f"\n— attachments ({len(atts)}) —")
    for a in atts:
        print(f"  {a.get('fileName')}  [{a.get('fileType')}/{a.get('mimeType')}]  "
              f"{a.get('fileSize')}B")
        print(f"    {a.get('fileUrl')}")


def send(messages, *, stream, model, base, key, timeout) -> str | None:
    """发一轮请求，打印回复，**返回回复正文**。

    返回值是 -i 交互模式的关键：拿到正文才能塞回 messages 当历史。
    失败返回 None（调用方据此决定是否把这轮记进历史）。
    """
    payload = {"messages": messages, "stream": stream}
    if model:
        payload["model"] = model  # 选 profiles.json 里的 profile 名，切上游
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    if not stream:
        r = requests.post(f"{base}/chat/completions", headers=headers,
                          json=payload, timeout=timeout)
        if r.status_code != 200:
            print(f"[{r.status_code}] {r.text}")
            return None
        data = r.json()
        answer = data["choices"][0]["message"]["content"]
        print(answer)
        if data.get("usage"):
            print(f"\n— usage: {data['usage']}")
        _print_attachments((data.get("x_soda") or {}).get("attachments") or [])
        return answer

    # 流式
    r = requests.post(f"{base}/chat/completions", headers=headers, json=payload,
                      stream=True, timeout=timeout)
    if r.status_code != 200:
        print(f"[{r.status_code}] {r.text}")
        return None
    parts = []
    for line in r.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if chunk.get("error"):
            print(f"\n[error] {chunk['error']}")
            continue
        choices = chunk.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        if delta.get("reasoning"):
            print(f"  [思考] {delta['reasoning']}")
        if delta.get("content"):
            parts.append(delta["content"])
            print(delta["content"], end="", flush=True)
        # stop 帧带 attachments，打印
        if choices[0].get("finish_reason") == "stop":
            _print_attachments((chunk.get("x_soda") or {}).get("attachments") or [])
    print()
    return "".join(parts)


def interactive(messages, *, stream, model, base, key, timeout):
    """多轮对话循环。历史自动累积，Ctrl-C / Ctrl-D / `exit` 退出。

    为什么需要它：本服务的两道闸门（信息不全→追问、逻辑不清→出提纲）**天生要
    多轮**——模型问了问题，单轮模式下你没法回答；出了提纲，你没法说「就按这个
    写」。服务端本身是无状态的（每轮送全量 messages），缺的只是客户端这边把
    历史攒起来。

    输入以空行结束提交，所以可以粘贴多行素材（论文段落、实验数据表）。
    """
    print("多轮模式。输入内容后**连按两次回车**发送；exit / Ctrl-C 退出。")
    print("(输入 /reset 清空历史，/history 看当前轮数)\n")
    while True:
        try:
            lines = []
            while True:
                prompt = "> " if not lines else "  "
                line = input(prompt)
                if line == "" and lines:
                    break          # 空行且已有内容 → 提交
                if line == "" :
                    continue       # 开头的空行忽略
                lines.append(line)
            user = "\n".join(lines).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n(退出)")
            return

        if not user:
            continue
        if user in ("exit", "quit", "/exit", "/quit"):
            print("(退出)")
            return
        if user == "/reset":
            # 保留 system 消息，其余清空
            del messages[1 if messages and messages[0]["role"] == "system" else 0:]
            print("(历史已清空)\n")
            continue
        if user == "/history":
            print(f"(当前 {len(messages)} 条消息)\n")
            continue

        messages.append({"role": "user", "content": user})
        print()
        try:
            answer = send(messages, stream=stream, model=model, base=base,
                          key=key, timeout=timeout)
        except requests.RequestException as e:
            print(f"\n[请求失败] {type(e).__name__}: {e}")
            messages.pop()          # 这轮没成，别留在历史里
            print()
            continue
        if answer is None:
            messages.pop()          # 同上：HTTP 非 200
            print()
            continue
        # 关键：把回复塞回历史，下一轮带着它一起发，服务端才能续上文
        messages.append({"role": "assistant", "content": answer})
        print()


def main():
    (stream, system, model, base, key, timeout,
     interactive_mode, user) = parse_args(sys.argv[1:])
    if not user and not interactive_mode:
        print(__doc__)
        return

    messages = []
    if system:
        messages.append({"role": "system", "content": system})

    print(f"→ {base}  (timeout {timeout:g}s)", file=sys.stderr)

    if interactive_mode:
        # -i 带首条消息时，先把它发出去，之后进入循环
        if user:
            messages.append({"role": "user", "content": user})
            print()
            answer = send(messages, stream=stream, model=model, base=base,
                          key=key, timeout=timeout)
            if answer is not None:
                messages.append({"role": "assistant", "content": answer})
            print()
        interactive(messages, stream=stream, model=model, base=base,
                    key=key, timeout=timeout)
        return

    messages.append({"role": "user", "content": user})
    if stream:
        print("(流式)\n")
    send(messages, stream=stream, model=model, base=base, key=key, timeout=timeout)


if __name__ == "__main__":
    main()
