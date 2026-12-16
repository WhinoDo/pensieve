# Security Policy

Pensieve 是一款**本地优先（Local-First）**的实时思考图谱与个人判断数据集工作台。安全与数据隐私是本项目的核心设计前提。

## 数据隐私与安全边界

1. **本地 SQLite 数据存储**
   - 桌面端默认将所有日记、思考图谱检查点、收件箱文献文本及个人判断数据集保存在本机用户数据目录下的 `local/pensieve.db`；本地 Web 服务默认保存在 `data/pensieve.db`。
   - 应用数据依赖操作系统的用户账户隔离与全盘加密保护（如 macOS FileVault、Windows BitLocker）。切勿在服务运行期间直接复制正在写入的 SQLite 文件，请使用应用内「完整备份 / 空库恢复」功能。
2. **凭据与密钥隔离**
   - Web / CLI 运行模式的密码与 API 密钥仅保存在本地 `.env` 文件中（已加入 `.gitignore`，严禁提交至版本控制）。
   - Electron 桌面端的模型配置密钥通过系统级 `safeStorage`（macOS Keychain / Windows DPAPI）加密保存于本机 `model-config.json`，不会暴露给渲染进程，也不会包含在应用导出的日记或数据集备份中。
3. **本机回环与进程沙箱**
   - 桌面端内置 FastAPI 服务仅监听 `127.0.0.1` 随机空闲端口，并由 Electron 主进程使用每次启动生成的独立随机令牌鉴权。
   - 收件箱文档解析（PDF / DOCX / XLSX / CSV / TSV）通过受限子进程与 `defusedxml` 防护执行，限制单文件与批次大小，防止 XML 实体展开与内存耗尽。
4. **离线推理与外部 API 显式边界**
   - 使用本地 SGLang（`:30000` / `:30001`）与本地 CPU ONNX 向量模型时，完整思考图谱生成与旁路历史检索可 100% 断网离线运行，不向任何外部服务器发送正文。
   - 仅当用户在设置或 `.env` 中显式配置并主动触发外部 OpenAI 兼容端点（如广域深度探索 `PENSIEVE_DEEP_LLM_*`）时，才会发送对应的最小化局部上下文。
5. **反向代理部署提示**
   - 自托管至公网时，建议仅在 TLS 终止的反向代理后运行，并显式配置 `PENSIEVE_TRUSTED_PROXIES` 与覆写代理头，避免客户端伪造 `X-Forwarded-For` 绕过登录限流。

## 报告安全漏洞

如果您发现安全漏洞或隐私泄漏风险，**请勿直接在公开 Issue 中披露细节**。

请通过以下任一方式私密反馈：

- 在 GitHub 仓库提交私密安全通告（Security Advisory）：`https://github.com/WhinoDo/pensieve/security/advisories/new`
- 在报告中尽量提供：
  - 受影响的版本号或 Commit SHA；
  - 复现步骤、最小化 PoC 或影响范围说明；
  - 可能的缓解或修复建议（如有）。

我们会在收到报告后尽快确认受理状态，并在修复发布前与报告者协同披露时间表。
