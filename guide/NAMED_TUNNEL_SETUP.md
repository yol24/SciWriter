# Named Tunnel 固定域名配置指引

> 目标：给 MyAgent 一个**固定的公网 HTTPS 域名**（如 `https://agent.你的域名.xyz`），
> 供清小搭广场正式接入。地址不随重启变化。
>
> 前提：你得拥有一个 **DNS 托管在 Cloudflare 上的域名**。本文前半段解决"搞到域名"，
> 后半段是 named tunnel 的 5 步（AI 会带你跑，你只需做第 1 步浏览器授权）。

---

## 第一部分：搞到一个 Cloudflare 托管的域名

### 方式 1（推荐，最省事）：直接在 Cloudflare 注册域名

1. 注册 / 登录 Cloudflare（免费）：https://dash.cloudflare.com
2. 左侧 **Registrar → Register Domain**，搜索一个便宜的域名，如 `xxx.xyz` / `xxx.top`
   （`.xyz` 一般 ¥7-15/年）。
3. 购买。**DNS 自动托管在 Cloudflare**，无需改 NS，named tunnel 直接能用。
4. 记下你的域名（如 `myagent.xyz`），回来告诉 AI。

### 方式 2：在别处买域名，再托管到 Cloudflare（DNS 迁移）

适合你已经在阿里云 / 腾讯云 / Namecheap / Porkbun 有域名的情况。

1. 在任意注册商买一个域名。
2. 登录 Cloudflare → **Add a Site** → 输入你的域名 → 选 **Free** 套餐。
3. Cloudflare 会给你 **两个 Nameserver**（形如 `xxx.ns.cloudflare.com`）。
4. 回到你的域名注册商，把 NS 改成 Cloudflare 给的那两个。
5. 等 NS 生效（几分钟 ~ 数小时）。Cloudflare 面板上站点状态变成 **Active** 即可。
6. 告诉 AI 你的域名。

> 方式 2 多一步改 NS，但能复用已有域名。新买建议走方式 1。

---

## 第二部分：Named Tunnel 5 步（你做第 1 步，AI 跑其余）

拿到域名后，AI 会按以下流程操作（这里先记录原理，便于你理解）：

| 步骤 | 命令 | 谁做 | 作用 |
| --- | --- | --- | --- |
| 1 | `cloudflared tunnel login` | **你** | 浏览器授权，选你的域名 zone，把凭证存到本机 |
| 2 | `cloudflared tunnel create myagent` | AI | 创建隧道，生成 UUID + 凭证 json |
| 3 | 写 `cloudflared/config.yml` | AI | 把 `https://agent.你的域名` 指向本地 `127.0.0.1:8000` |
| 4 | `cloudflared tunnel route dns myagent agent.你的域名` | AI | 在 Cloudflare 建一条 CNAME 指向隧道 |
| 5 | `cloudflared tunnel run myagent` | AI（改启动脚本） | 跑起来，地址固定 |

完成后：
- 公网地址固定为 `https://agent.你的域名/v1`（或你指定的子域名）
- `start.bat` / `start.sh` 改为运行 named tunnel，不再每次换地址

---

## 回到正题

域名买到并托管到 Cloudflare 后，把**你的域名**告诉我，AI 接着跑第 2-5 步。
