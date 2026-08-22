# 服务器部署（Ubuntu 24.04 + 公网 IP，无域名）

面向已有公网 IP 的服务器，**不使用 cloudflared 内网穿透**。
本地 Windows 开发仍可用根目录的 `start.bat` / `start.sh`（带隧道），两者互不影响。

> 部署完成后的日常测试命令见 **[TESTING.md](TESTING.md)**：启动、契约自测、
> 超时预算验证、SSH 隧道、日志排查、故障对照表。

## 为什么是 HTTP 而不是 HTTPS

无域名 → Let's Encrypt 签不了证书（它只签域名不签 IP），公开 CA 也不给普通用户签 IP 证书。
好在清小搭不强制 HTTPS：

- 开发者指南 §1 最小契约第 1 条：「协议：**HTTP**/HTTPS」
- §10 官方参考实现结尾：「部署后 `baseUrl` 填 `http://<host>:8000/v1`」
- §9.1 平台自己的 mock 也是 `http://<admin_host>:8088/...`

代价是流量明文，`AGENT_API_KEY` 会裸传，所以那个 key 必须强随机（见 env 模板）。
将来买了域名，加 caddy 反代即可升级 HTTPS，本文档其余部分不用改。

---

## 部署步骤

### 1. 系统准备

```bash
sudo apt update
sudo apt install -y git curl
```

> Ubuntu 24.04 自带 Python 3.12，正好满足 `requires-python`。但系统 Python 有 PEP 668
> 保护，直接 `pip install` 会报 `externally-managed-environment`，**必须建虚拟环境**。
> 下面用 uv 管理，它会自己处理虚拟环境，不碰系统 Python。

### 2. 建用户与目录

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin sciwriter
sudo mkdir -p /opt/sci-writer
sudo chown sciwriter:sciwriter /opt/sci-writer
```

### 3. 装 uv

```bash
sudo -u sciwriter curl -LsSf https://astral.sh/uv/install.sh | sudo -u sciwriter sh
# uv 装到 ~sciwriter/.local/bin/uv
```

### 4. 拉代码 + 同步依赖

```bash
sudo -u sciwriter git clone <你的仓库地址> /opt/sci-writer
cd /opt/sci-writer

# --frozen：严格按 uv.lock 安装，版本与开发机完全一致；
#           若 lock 与 pyproject.toml 不同步会直接报错而不是悄悄改版本。
# --no-dev：不装 dev 依赖组（ruff 等），生产环境不需要。
sudo -u sciwriter ~sciwriter/.local/bin/uv sync --frozen --no-dev
```

uv 会自动建 `/opt/sci-writer/.venv`（Python 3.12，按 `.python-version`），
systemd unit 里的 `/opt/sci-writer/.venv/bin/uvicorn` 就是它产出的。

### 5. 配置环境变量

```bash
sudo cp deploy/sci-writer.env.example /etc/sci-writer.env
sudo chmod 600 /etc/sci-writer.env
sudo nano /etc/sci-writer.env
```

至少填三项：

| 变量 | 说明 |
| --- | --- |
| `AGENT_API_KEY` | 强随机，`python3 -c "import secrets; print('sk-'+secrets.token_urlsafe(32))"` |
| `PUBLIC_BASE_URL` | `http://你的公网IP:8000`，附件下载 URL 靠它拼 |
| `PRL_API_KEY` | 上游 LLM 密钥 |

### 6. 装 systemd 服务

```bash
sudo cp deploy/sci-writer.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sci-writer
sudo systemctl status sci-writer
```

看日志：

```bash
journalctl -u sci-writer -f
```

### 7. 防火墙

```bash
sudo ufw allow OpenSSH
sudo ufw allow 8000/tcp
sudo ufw enable
```

云服务器还要在**厂商控制台的安全组**里放行 8000（阿里云/腾讯云/AWS 都有这一层，
只配 ufw 不够，这是最常见的「本机 curl 通、公网不通」原因）。

### 8. 自测

在服务器本机：

```bash
curl -i http://127.0.0.1:8000/v1/models -H "Authorization: Bearer $AGENT_API_KEY"
```

从**外网**（自己电脑）：

```bash
BASE="http://你的公网IP:8000/v1"
KEY="你的AGENT_API_KEY"

# 1) 连通 + 凭证（期望 200；错误 key 应为 401）
curl -i "$BASE/models" -H "Authorization: Bearer $KEY"

# 2) 流式（期望多帧 data: 且以 data: [DONE] 结尾）
curl -N -X POST "$BASE/chat/completions" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"stream":true,"max_tokens":1,"messages":[{"role":"user","content":"你好"}]}'
```

两条都过，就可以去广场向导填 `baseUrl = http://你的公网IP:8000/v1`。

---

## 时间预算（重要）

清小搭网关单次对话超时 **120 秒**（开发者指南 §5.2），超时直接判本次对话失败。
服务内部按 `REQUEST_BUDGET`（默认 110s）自我约束：

- 计时从进入 `/v1/chat/completions` 就开始，包含附件拉取
- 每次上游调用的超时取 `min(PRL_TIMEOUT, 剩余预算)`
- 每个工具调用同样卡在剩余预算内，慢工具（读图/文生图）不会吃掉整个预算
- 剩余不足 `BUDGET_RESERVE`（默认 20s）时停止开新一轮，改为让模型基于已有结果收尾

所以 `MAX_TOOL_ROUNDS=8` 现在是**上限而非实际轮数**——实际能跑几轮由预算决定。

若日志里频繁出现「时间预算将尽」，说明上游太慢或工具链太长，可以：

- 降 `MAX_TOOL_ROUNDS`
- 降 `SKILL_SCRIPT_TIMEOUT` / `ATTACH_FETCH_TIMEOUT`
- 或换更快的上游 profile

### 探测阶段的 5 秒约束

指南 §7.1 / §11：接入向导第 2 步的探测，单项超 5s 判红叉。
探测发的是 `stream:true, max_tokens:1` 的最小对话，会走完整 agent loop。
**若上游首 token 延迟 > 5s，接入会失败**。若遇到，考虑识别探测请求走快速路径
（这块目前未实现，见项目 TODO）。

---

## 更新部署

```bash
cd /opt/sci-writer
sudo -u sciwriter git pull
sudo -u sciwriter ~sciwriter/.local/bin/uv sync --frozen --no-dev
sudo systemctl restart sci-writer
```

## 依赖版本管理（uv）

依赖在 `pyproject.toml` 声明，精确版本锁在 `uv.lock`（**必须入库**）。

| 场景 | 命令 |
| --- | --- |
| 首次安装 / 更新部署 | `uv sync --frozen --no-dev` |
| 本地开发（含 ruff 等） | `uv sync` |
| 加一个依赖 | `uv add <包名>` — 自动更新 pyproject + lock |
| 升级某个依赖 | `uv lock --upgrade-package <包名>` |
| 全部升级 | `uv lock --upgrade` |
| 跑脚本 | `uv run python dev/status.py` — 自动用项目环境，无需手动 activate |

生产环境务必带 `--frozen`：它保证严格按 lock 安装，lock 与 pyproject 不一致时直接报错，
而不是悄悄解析出一组新版本——这正是「本地能跑、服务器出错」的常见来源。
