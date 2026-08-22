"""
测试 AMiner MCP 连接（streamable-http transport + Bearer Token）
验证：连接 → initialize → list_tools → 调用示例工具
"""
import asyncio
import os
import sys

# 从 Windows 用户级环境变量读取 token（跨 shell 兼容）
token = None
try:
    import subprocess
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "[Environment]::GetEnvironmentVariable('AMINER_TOKEN','User')"],
        capture_output=True, text=True, timeout=5
    )
    token = result.stdout.strip()
except Exception:
    pass

if not token:
    token = os.environ.get("AMINER_TOKEN", "")

if not token:
    print("❌ 未找到 AMINER_TOKEN（用户级环境变量为空）")
    print("   请运行: [Environment]::SetEnvironmentVariable('AMINER_TOKEN','你的token','User')")
    sys.exit(1)

print(f"✅ AMINER_TOKEN 已获取 ({len(token)} chars)")

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

MCP_SERVER_URL = "https://mcp.aminer.cn/mcp"


async def main():
    headers = {"Authorization": f"Bearer {token}"}
    http_client = create_mcp_http_client(headers=headers)

    print(f"\n📡 正在连接 {MCP_SERVER_URL} (streamable-http + Bearer Token) ...")
    try:
        async with streamable_http_client(url=MCP_SERVER_URL, http_client=http_client) as (read, write):
            async with ClientSession(read, write) as session:
                print("   连接成功，正在 initialize...")
                await session.initialize()
                print("   ✅ initialize 成功")

                # 列出工具
                tools = await session.list_tools()
                print(f"\n📋 AMiner MCP 提供 {len(tools.tools)} 个工具：")
                for i, t in enumerate(tools.tools, 1):
                    desc = (t.description or "(无描述)")[:80]
                    print(f"   {i:2d}. {t.name}")
                    print(f"       {desc}")

                # 测试调用：搜索一篇论文
                print("\n🔍 测试调用 search_paper(title=\"LLM\", page=0, size=3) ...")
                result = await session.call_tool("search_paper", {
                    "title": "LLM",
                    "page": 0,
                    "size": 3,
                })
                text = ""
                for c in (result.content or []):
                    if hasattr(c, "text"):
                        text += c.text
                    elif isinstance(c, dict) and "text" in c:
                        text += c["text"]
                preview = text[:500] + ("..." if len(text) > 500 else "")
                print(f"   ✅ 返回 {len(text)} 字符：")
                print(f"   {preview}")

                print("\n🎉 AMiner MCP 接入验证全部通过！")

    except Exception as e:
        print(f"\n❌ 连接失败: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

asyncio.run(main())
