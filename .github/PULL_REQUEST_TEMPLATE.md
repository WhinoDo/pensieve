## 变更摘要

<!-- 简述本次 PR 解决的问题、改动范围及核心思路 -->

## 关联 Issue

Closes #

## 变更类型

- [ ] 新功能（Feature）
- [ ] 问题修复（Bug Fix）
- [ ] 重构或性能优化（Refactor / Performance）
- [ ] 文档或构建工程（Docs / Chore）

## 检查清单

- [ ] 未包含 `.env`、真实日记、数据库文件（`*.db` / `*.sqlite*`）或任何密钥/隐私信息
- [ ] 若修改后端接口，已同步更新 `frontend/openapi.json` 并重新生成前端类型（`npm run api --prefix frontend`）
- [ ] 若修改 SQLite 表结构，已追加 `server/migrations.py` 迁移并同步更新 `server/backup.py` 表白名单与恢复测试
- [ ] 已运行并确认相关测试通过：
  - [ ] `.venv/bin/python -m pytest -q`
  - [ ] `node tests/test-core.mjs && node tests/test-framework.mjs`
  - [ ] `npm test --prefix agent-runtime`
  - [ ] `npm run check --prefix frontend && npm run build --prefix frontend`
  - [ ] `npm test --prefix clients/desktop`

## 验证记录与风险说明

<!-- 贴出关键验证结果，以及需要评审关注的兼容性或边界风险 -->
