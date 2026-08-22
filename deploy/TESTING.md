# 测试速查

三套环境的命令不同，别混用：

| 环境 | 绑定 | 端口 | 用途 |
| --- | --- | --- | --- |
| 本地 Windows 开发 | 127.0.0.1 | 8000 | 日常写代码 |
| 服务器个人沙箱 | 127.0.0.1 | 8001+ | 各自测试，走 SSH 隧道 |
| 服务器 `/opt` 部署 | 0.0.0.0 | 8000 | systemd 管，接广场用 |

---

## 1. 启动服务

```bash
# 本地开发（自动读 .env）
uv run uvicorn src.app:app --port 8000

# 改代码自动重启 —— 测试阶段最常用
uv run uvicorn src.app:app --port 8000 --reload

# 服务器个人沙箱（绑本机，配隧道用）
uv run uvicorn src.app:app --host 127.0.0.1 --port 8001

# 服务器 /opt 部署
sudo systemctl restart sci-writer
sudo systemctl status sci-writer
```

个人沙箱建议放 tmux 里，断开 SSH 不会掉：

```bash
tmux new -s dev
# 里面跑 uvicorn，Ctrl+B 然后 D 脱离
tmux attach -t dev    # 回来
```

---

## 2. 项目自带调试脚本（比 curl 省事）

```bash
uv run python dev/status.py                  # 服务状态 + 已加载工具清单
uv run python dev/chat.py 你好               # 非流式对话
uv run python dev/chat.py -s 你好            # 流式，能看 reasoning / 工具调用过程
uv run python dev/chat.py -M deepseek 你好   # 切上游 profile
uv run python dev/chat.py -m "你是科研助手" 分析这组数据   # 带 system 消息

uv run python dev/probe_aminer.py            # AMiner MCP 连通性
```

> ⚠️ `chat.py` 的参数容易记反：**`-m` 小写 = system 消息**，**`-M` 大写 = 切上游 profile**。

连非默认端口：

```bash
AGENT_BASE_URL=http://127.0.0.1:8001 AGENT_KEY=sk-ljq-dev \
  uv run python dev/chat.py -s 你好
```

---

## 3. 接入契约自测（对照开发者指南 §8）

```bash
BASE="http://127.0.0.1:8000/v1"
KEY="sk-your-key"

# ① 连通 + 凭证（期望 200）
curl -i "$BASE/models" -H "Authorization: Bearer $KEY"

# ② 凭证失败（期望 401）
curl -i "$BASE/models" -H "Authorization: Bearer wrong"

# ③ 非流式（期望含 choices[0].message.content）
curl -s -X POST "$BASE/chat/completions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"你好"}]}'

# ④ 流式（期望多帧 + 结尾 data: [DONE]）
curl -N -X POST "$BASE/chat/completions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"stream":true,"max_tokens":1,"messages":[{"role":"user","content":"你好"}]}'
```

④ 就是广场探测实际发的请求（`stream:true, max_tokens:1`）。
**它必须 5 秒内返回**，否则接入向导第 2 步「发起最小对话」红叉（指南 §7.1 / §11）。

四项全过再去填向导。

自测清单：

- [ ] `GET /models` 返回 200；错误凭证返回 401
- [ ] 非流式响应含 `choices[0].message.content` 与 `usage`
- [ ] 流式：首帧 role、中间 content 增量、stop 帧 `finish_reason:"stop"`、结尾 `data: [DONE]`
- [ ] `finish_reason` 只用 5 个白名单值
- [ ] 最小对话 5 秒内返回

---

## 4. 验证超时预算生效

网关单次对话上限 **120s**（指南 §5.2），服务内部按 `REQUEST_BUDGET`（默认 110s）自我约束。

```bash
# 计时 —— 应始终 < 110s
time curl -s -X POST "$BASE/chat/completions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"搜索最新的CO2还原催化剂进展，画一张性能对比图，然后看图检查"}]}' \
  -o /dev/null

# 流式看是否触发截断
uv run python dev/chat.py -s "搜索最新进展并画图分析"
```

流式输出里出现 **`时间预算将尽，正在整理已有结果…`** 就是截断生效了。

频繁出现说明工具链太长或上游太慢，可以：

- 降 `MAX_TOOL_ROUNDS`
- 降 `SKILL_SCRIPT_TIMEOUT` / `ATTACH_FETCH_TIMEOUT`
- 换更快的上游 profile

各工具超时须显著小于总预算。当前最重的单项是附件拉取（`ATTACH_FETCH_TIMEOUT=30s`）。

---

## 5. 文件产物

```bash
# 触发产物
uv run python dev/chat.py -s "画一张正弦曲线图"

# 看产出
ls -lt files/ | head

# 验证下载路由（不鉴权，符合对端要求）
curl -I "http://127.0.0.1:8000/files/<文件名>"

# 检查 attachments 四个必填字段（fileUrl/fileName/fileType/mimeType）
curl -s -X POST "$BASE/chat/completions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"生成一个测试md文件"}]}' \
  | python -c "import sys,json; a=json.load(sys.stdin).get('x_soda',{}).get('attachments',[]); print(json.dumps(a,ensure_ascii=False,indent=2))"
```

---

## 6. SSH 隧道（服务器个人沙箱）

个人实例绑 `127.0.0.1`，公网访问不到，通过隧道从本地测。
好处：不用为每人开防火墙端口，且多一层 SSH 认证（个人 `AGENT_API_KEY` 往往是弱值）。

### 命令拆解

```
ssh -L 8001:127.0.0.1:8001 ljq@服务器IP
       │    │         │
       │    │         └─ ③ 服务器上的目标端口
       │    └─────────── ② 目标地址（服务器视角的 localhost，不是你电脑）
       └──────────────── ① 你本地要监听的端口
```

数据流向：

```
你的电脑                          服务器
curl 127.0.0.1:8001
      │
      ↓
 ssh 客户端 ═══[加密隧道]═══►  sshd
                                 │
                                 ↓ 服务器内部发起连接
                            127.0.0.1:8001（uvicorn）
```

### 常用形式

```bash
# 后台开，关终端不断（日常用这个）
ssh -fN -L 8001:127.0.0.1:8001 ljq@服务器IP

# 前台开，Ctrl+C 断开（想随时看到断没断）
ssh -N -L 8001:127.0.0.1:8001 ljq@服务器IP

# 带交互式会话（隧道随会话存活，关窗口即断）
ssh -L 8001:127.0.0.1:8001 ljq@服务器IP

# 三人端口一次全转
ssh -fN -L 8001:127.0.0.1:8001 -L 8002:127.0.0.1:8002 -L 8003:127.0.0.1:8003 ljq@服务器IP

# 本地端口冲突时换一个（本地 9001 → 服务器 8001）
ssh -fN -L 9001:127.0.0.1:8001 ljq@服务器IP
```

### 管理

```bash
ps aux | grep "8001:127.0.0.1:8001"      # 确认还活着
pkill -f "8001:127.0.0.1:8001"           # 关闭
```

Windows PowerShell：

```powershell
Get-Process ssh
netstat -ano | Select-String ":8001"

Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" |
  Where-Object CommandLine -like '*8001:127.0.0.1:8001*' |
  ForEach-Object { Stop-Process -Id $_.ProcessId }
```

### 写进 SSH 配置省事

`~/.ssh/config`：

```
Host sciwriter
    HostName 服务器IP
    User ljq
    LocalForward 8001 127.0.0.1:8001
    ServerAliveInterval 30
```

之后只需 `ssh sciwriter`。

### 断了自动重连

`-f` 防的是"关终端"，防不了网络切换、笔记本休眠、服务器踢连接。
**麻烦的是它经常不报错**——进程还在，但连接已死，curl 一直卡着。这时 `pkill` 后重开。

要自愈用 autossh：

```bash
sudo apt install autossh

autossh -M 0 -fN \
  -o "ServerAliveInterval 30" \
  -o "ServerAliveExitOnForwardFailure yes" \
  -L 8001:127.0.0.1:8001 ljq@服务器IP
```

- `-M 0` 关掉 autossh 自带监控端口，改用 ServerAlive 机制
- `ServerAliveExitOnForwardFailure yes` 转发建不起来时直接退出，不留假连接

### ⚠️ 隧道测不了广场

隧道只对你自己的机器有效，清小搭的服务器无法通过它访问你的实例。

- **本地 curl 自测** → 隧道，随便测，三人可并行
- **广场探测 / 试聊** → 必须公网可达，用 `/opt` 那个 8000 的实例，**三人轮流**

---

## 7. 日志排查

```bash
sudo journalctl -u sci-writer -f                    # 实时
sudo journalctl -u sci-writer -n 100 --no-pager     # 最近 100 行
sudo journalctl -u sci-writer --since "10 min ago"

sudo journalctl -u sci-writer | grep -E "预算|超时|异常|error"
sudo journalctl -u sci-writer | grep "\[profiles\]"   # 确认 key 加载
```

启动时看到 `[profiles] 警告：环境变量 PRL_API_KEY 未设置` = key 没配上。
看到 `[env] 已加载 .../.env` = 本地 `.env` 生效了（服务器上不该出现这行）。

### 7.1 抓包日志：看清广场探测实际发了什么

journalctl 只有我们自己 print 的东西，**看不到平台发来的请求体**。
要看请求原文和每个 SSE 帧的发出时刻，开 `REQLOG`：

```bash
# 服务器：改 /etc/sci-writer.env 里 REQLOG=1，然后
sudo systemctl restart sci-writer

# 本地：
REQLOG=1 uv run uvicorn src.app:app --port 8000
```

日志落在 `logs/requests/YYYY-MM-DD.jsonl`（已 gitignore）。用自带脚本看：

```bash
uv run python dev/reqlog_view.py              # 最近 10 次，带耗时条形图
uv run python dev/reqlog_view.py --probe      # 只看疑似探测请求
uv run python dev/reqlog_view.py --slow 5000  # 只看超过探测 5s 红线的
uv run python dev/reqlog_view.py --body       # 打印完整请求/响应体
```

输出里每行是一个阶段打点，`(+xxx)` 是相对上一阶段的增量，条形图一眼看出
耗时大头。典型的一次探测：

```
      3.0ms (+    3.0)      parsed {'stream': True, 'params': {'max_tokens': 1}}
      3.0ms (+    0.0)      attachments_normalized
      4.2ms (+    1.2)      tools_built {'n_tools': 30}
   6516.5ms (+ 6512.3) ███  upstream_call_done {'prompt_tokens': 7027, 'cached_tokens': 6912}
```

即：本地处理约 4ms，**6.5s 全在上游那一次调用**，且 `cached_tokens` 已命中
6912 仍然慢 —— 印证了 CLAUDE.md 里「prompt 缓存救不了探测超时」的结论。

⚠️ 日志含用户对话内容，排查完把 `REQLOG` 改回 `0` 并 restart。
`Authorization` 等敏感头已自动脱敏（只留前后 4 字符）。

---

## 8. 依赖管理

```bash
uv sync                              # 本地（含 dev 依赖）
uv sync --frozen --no-dev            # 服务器，严格按 lock
uv add <包名>                        # 加依赖，自动更新 pyproject + lock
uv lock --upgrade-package <包名>     # 升级单个
uv lock --check                      # 校验 lock 与 pyproject 是否同步

# 改完依赖后同步 requirements.txt（保持两条安装路径版本一致）
uv export --frozen --no-dev --no-hashes --no-emit-project -o requirements.txt
```

---

## 9. 三人协作

```bash
git checkout -b <你的分支>
git push -u origin <你的分支>

git fetch origin && git log --oneline origin/ljq -5     # 看别人进度
git rebase origin/ljq                                    # 同步
```

端口分配见本文开头的表。共享 key（`PRL_API_KEY` 等）建议放组可读文件：

```bash
set -a; . /etc/sci-writer/shared.env; set +a
uv run uvicorn src.app:app --host 127.0.0.1 --port 8001
```

`.env` 不会覆盖已存在的环境变量（`override=False`），所以顺序不冲突。

---

## 常见故障对照

| 现象 | 大概率原因 |
| --- | --- |
| 启动报 `profile 缺 api_key` | `PRL_API_KEY` 没配 |
| 探测「连通性」红叉 | 端口没开 / 云厂商安全组没放行 / 响应 >5s |
| 探测「凭证」红叉 | `AGENT_API_KEY` 与向导填的不一致 |
| 探测「最小对话」红叉 | 上游首 token >5s，或响应非 OpenAI 结构 |
| 对话在广场超时失败 | 单轮 >120s，看是否触发预算截断 |
| 附件下不了 | `PUBLIC_BASE_URL` 没设或填错 |
| PDF 里中文显示方框 | 字体没加载，检查 `src/assets/` |
| 隧道 curl 卡住不报错 | 隧道死了，`pkill` 后重开 |
| 端口被占 | `ss -ltnp \| grep 8001` 查谁占着 |
