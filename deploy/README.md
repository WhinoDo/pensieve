# 自托管部署指南（Self-Hosting Example）

本文档提供一份通用的 Linux + systemd + Nginx 反向代理自托管参考配置。所有域名、路径与密码均为占位示例，请按您自己的服务器环境替换。

> **安全提示**：切勿将 `.env`、TLS 私钥、登录密码或真实的 `data/pensieve.db` 提交到版本控制仓库。

## 1. 准备运行目录与环境

```bash
sudo mkdir -p /opt/pensieve
sudo chown "$USER:$USER" /opt/pensieve
cd /opt/pensieve

git clone https://github.com/WhinoDo/pensieve.git .
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

npm ci --prefix agent-runtime --ignore-scripts
npm ci --prefix frontend
npm run build --prefix frontend

cp .env.example .env
chmod 600 .env
# 编辑 .env，设置强密码 PENSIEVE_AUTH_PASSWORD 与模型端点
```

## 2. systemd 服务示例

新建 `/etc/systemd/system/pensieve.service`：

```ini
[Unit]
Description=Pensieve Local-First Thinking Graph & Personal Dataset Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pensieve
Group=pensieve
WorkingDirectory=/opt/pensieve
EnvironmentFile=/opt/pensieve/.env
ExecStart=/opt/pensieve/.venv/bin/python -m server.main
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

启用并启动：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pensieve
sudo systemctl status pensieve --no-pager
```

## 3. Nginx 反向代理示例（含 SSE 流式与子路径支持）

如果将 Pensieve 部署在根域名（`https://pensieve.example.com/`）或单级子路径（`https://example.com/pensieve/`），请在 TLS 终止的 `server` 块中配置代理头与大文件/SSE 参数，并在 `.env` 中设置 `PENSIEVE_TRUSTED_PROXIES=127.0.0.1`：

```nginx
# 根路径示例（若需挂载在 /pensieve/ 子路径，改为 location /pensieve/ 并在 proxy_pass 末尾保留 /）
location / {
    proxy_pass http://127.0.0.1:8095/;
    proxy_http_version 1.1;

    # 覆盖代理头，避免客户端伪造 X-Real-IP 绕过登录限流
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    # 支持思考图谱与事件流 SSE 实时推送
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 3600s;

    # 支持资料收件箱批量文档导入与完整备份恢复
    client_max_body_size 96m;
}
```

## 4. 备份与升级

- 建议通过应用内「更多 → 完整备份」定期导出 JSON 备份包，或在停止服务后冷备 `data/pensieve.db`。
- 升级前先备份数据库，拉取新代码并重建前端（`npm run build --prefix frontend`）后重启 `pensieve.service`，服务端启动时将自动执行幂等的 SQLite Schema 迁移。
