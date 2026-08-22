"""
开发调试用：看本地 agent 状态与已加载工具。

用法： python dev/status.py
"""
import os
import requests

# Windows cmd 默认 GBK，强制 stdout 用 utf-8，避免中文/emoji 崩溃
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE = os.environ.get("AGENT_BASE_URL", "http://127.0.0.1:8000")
KEY = os.environ.get("AGENT_KEY", "sk-your-key")


def main():
    try:
        r = requests.get(f"{BASE}/", timeout=3)
    except requests.RequestException as e:
        print(f"❌ 服务未运行或连不上 {BASE}：{e}")
        print("   提示：先双击 start.bat / bash start.sh 启动服务。")
        return

    if r.status_code != 200:
        print(f"❌ 根路径返回 {r.status_code}：{r.text}")
        return

    d = r.json()
    print(f"✅ 服务在线 {BASE}")
    print(f"   协议: {d.get('protocol')}")
    llm = d.get("llm", {})
    print(f"   LLM : {llm.get('model')}  key_set={llm.get('key_set')}  base={llm.get('base_url')}")
    tools = d.get("tools", [])
    print(f"   工具 ({len(tools)}):")
    builtin = [t for t in tools if not t.startswith("mcp__")]
    mcp = [t for t in tools if t.startswith("mcp__")]
    if builtin:
        print("     builtin/skill:")
        for t in builtin:
            print(f"       - {t}")
    if mcp:
        print("     mcp:")
        for t in mcp:
            print(f"       - {t}")
    if not tools:
        print("     (无工具)")

    # 顺便验一下凭证
    r2 = requests.get(f"{BASE}/v1/models", headers={"Authorization": f"Bearer {KEY}"}, timeout=3)
    print(f"   凭证校验(/v1/models): {'✅' if r2.status_code==200 else '❌ '+str(r2.status_code)}")


if __name__ == "__main__":
    main()
