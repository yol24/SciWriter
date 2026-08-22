# 贡献指南

感谢你改进 sci-writer。提交代码前，请先确认改动属于可公开内容，并且你有权按本仓库的许可证提供它。

## 本地开发

项目要求 Python 3.12，并使用 `uv` 管理依赖：

```bash
uv sync --frozen
uv run python -m unittest discover -s tests -v
uv run ruff check --select E9,F63,F7,F82 .
```

如果修改了依赖，请同步更新 `uv.lock` 和供 pip 用户使用的 `requirements.txt`：

```bash
uv lock
uv export --frozen --no-dev --no-hashes --no-emit-project -o requirements.txt
```

## 提交 Pull Request

1. 从最新 `main` 创建主题分支。
2. 为行为变更补充或更新测试。
3. 运行上述测试和静态检查。
4. 在 PR 中说明动机、实现、验证方法及兼容性影响。
5. 保持提交聚焦；不要顺带格式化或重写无关文件。

请勿提交 API key、访问令牌、真实服务器地址、用户对话、请求日志、未获授权的论文或平台内部文档。`.env`、运行日志与本地产物应只留在本机。

安全漏洞不要创建公开 Issue，请按 [SECURITY.md](SECURITY.md) 私下报告。
