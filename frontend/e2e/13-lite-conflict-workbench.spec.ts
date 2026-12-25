import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, test } from '@playwright/test';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..', '..');
const PYTHON_BIN =
  process.env.PENSIEVE_E2E_PYTHON ??
  (process.platform === 'win32'
    ? path.join(REPO_ROOT, '.venv', 'Scripts', 'python.exe')
    : path.join(REPO_ROOT, '.venv', 'bin', 'python'));

function runLiteStoreScript(pluginDataDir: string, phase: 'initial' | 'concurrent_update'): void {
  const liteDbPath = path.join(pluginDataDir, 'plugin-boards.db');
  const regPath = path.join(pluginDataDir, 'lite-stores.json');
  const pyCode = `
import os
import sys
from pathlib import Path

os.environ["PENSIEVE_LITE_REGISTRY_PATH"] = sys.argv[3]
from tools.pensieve_lite_store import LiteBoardStore

store = LiteBoardStore(Path(sys.argv[1]))
phase = sys.argv[2]
bid = "board-e2e-iter14-conflict"

if phase == "initial":
    store.push_cards(
        board_id=bid,
        title="E2E 双端同步冲突治理画板",
        body="🚀 初始共识：离线插件副库与桌面端主库共享同一思考画板。",
        ops=[
            {
                "op": "upsert_node",
                "id": "n-iter14-root",
                "kind": "issue",
                "tag": "同步架构",
                "icon": "🧭",
                "label": "如何安全消解离线插件与桌面端的并发画板编辑？",
                "parent_id": None,
                "dev_status": "open",
            },
            {
                "op": "upsert_node",
                "id": "n-iter14-shared",
                "kind": "fact",
                "tag": "安全红线",
                "label": "双端冲突绝不静默覆盖桌面端未同步改动",
                "parent_id": "n-iter14-root",
            },
        ],
    )
elif phase == "concurrent_update":
    store.push_cards(
        board_id=bid,
        title="E2E 双端同步冲突治理画板",
        body="🚀 初始共识：离线插件副库与桌面端主库共享同一思考画板。\\n\\n🕳️ 插件离线排障记录：批量预载可将 150 画板同步降至 10 条 SQL。",
        ops=[
            {
                "op": "upsert_node",
                "id": "n-iter14-root",
                "kind": "issue",
                "tag": "同步架构",
                "icon": "🧭",
                "label": "如何安全消解离线插件与桌面端的并发画板编辑？（已验证三路合流）",
                "parent_id": None,
                "dev_status": "verified",
                "note": "server/lite_sync_conflicts.py:build_lite_conflict_preview",
            },
            {
                "op": "upsert_node",
                "id": "n-iter14-plugin-card",
                "kind": "con",
                "tag": "离线踩坑",
                "icon": "🕳️",
                "label": "插件离线新增卡：inbox_staging 跳过已映射文档大字段读取",
                "parent_id": "n-iter14-root",
                "dev_status": "pitfall",
            },
        ],
    )
`;
  execFileSync(PYTHON_BIN, ['-c', pyCode, liteDbPath, phase, regPath], {
    cwd: REPO_ROOT,
    stdio: 'pipe',
  });
}

test.describe('离线插件副库并发冲突三路卡片级差异预览与无损并集合流工作台', () => {
  test('支持真实 plugin-boards.db 冲突检测、逐卡版本切换、无损并集合流与一键直达画板', async ({
    page,
  }) => {
    const pluginDataDir = process.env.PENSIEVE_PLUGIN_DATA;
    expect(pluginDataDir).toBeTruthy();
    await page.setViewportSize({ width: 1400, height: 900 });

    // 1. 构造离线插件副库初始画板并首次同步至主库
    runLiteStoreScript(pluginDataDir!, 'initial');
    const sync1 = await page.request.post('/api/thinking/lite-sync');
    expect(sync1.ok()).toBeTruthy();

    const boardId = 'board-e2e-iter14-conflict';
    const desktopBody =
      '🚀 初始共识：离线插件副库与桌面端主库共享同一思考画板。\n\n📊 桌面端架构推演：提供卡片级差异对比与 CAS 乐观并发校验。';

    const putBoard = await page.request.put(`/api/thinking/boards/${boardId}`, {
      data: { body: desktopBody },
    });
    expect(putBoard.ok()).toBeTruthy();

    const ckptsRes = await page.request.get(`/api/thinking/checkpoints?diary_id=${boardId}&summary_only=true`);
    expect(ckptsRes.ok()).toBeTruthy();
    const activeCkptId = (await ckptsRes.json()).active_ckpt_id as string;

    const addDesktopCkpt = await page.request.post('/api/thinking/checkpoints', {
      data: {
        diary_id: boardId,
        parent_ckpt_id: activeCkptId,
        diary_body_snapshot: desktopBody,
        branch_name: 'main',
        graph: {
          nodes: [
            {
              id: 'n-iter14-root',
              kind: 'issue',
              tag: '同步架构',
              icon: '🧭',
              label: '如何安全消解离线插件与桌面端的并发画板编辑？',
              parent_id: null,
              dev_status: 'investigating',
              pinned: true,
              x: 180,
              y: 90,
            },
            {
              id: 'n-iter14-shared',
              kind: 'fact',
              tag: '安全红线',
              label: '双端冲突绝不静默覆盖桌面端未同步改动',
              parent_id: 'n-iter14-root',
            },
            {
              id: 'n-iter14-desktop-card',
              kind: 'conclusion',
              tag: '桌面结论',
              label: '桌面端独有结论：无损并集合流同时保留两侧新增卡片',
              parent_id: 'n-iter14-root',
              ai_review: '提交合流时须强校验 expected_conflict_revision 与 desktop_state_token。',
            },
          ],
          edges: [
            { id: 'e1', from: 'n-iter14-root', to: 'n-iter14-shared', edge_kind: 'tree' },
            { id: 'e2', from: 'n-iter14-root', to: 'n-iter14-desktop-card', edge_kind: 'tree' },
          ],
        },
      },
    });
    expect(addDesktopCkpt.ok()).toBeTruthy();

    // 2. 插件离线副库并发更新同一画板
    runLiteStoreScript(pluginDataDir!, 'concurrent_update');

    // 3. 打开 /more?tab=agent，点击「🔄 立即同步插件副库」触发冲突治理工作台
    await page.goto('/more?tab=agent');
    await expect(page.getByRole('heading', { name: '插件离线副库实时回流' })).toBeVisible();

    await page.getByRole('button', { name: /立即同步插件副库/ }).click();
    await expect(page.getByTestId('lite-conflict-alert-panel')).toBeVisible();
    await expect(page.getByTestId('open-lite-conflict-workbench-btn')).toBeVisible();

    // 4. 打开卡片级冲突审阅与无损合流工作台
    await page.getByTestId('open-lite-conflict-workbench-btn').click();
    const modal = page.getByTestId('lite-conflict-resolver-modal');
    await expect(modal).toBeVisible();
    await expect(page.getByTestId('conflict-merged-total-badge')).toContainText('4 张卡片');

    // 检验三路差异均清晰展示：同卡修改 n-iter14-root、桌面独有 n-iter14-desktop-card、插件新增 n-iter14-plugin-card
    await expect(page.getByTestId('conflict-modified-card-n-iter14-root')).toBeVisible();
    await expect(page.getByTestId('conflict-desktop-only-n-iter14-desktop-card')).toBeVisible();
    await expect(page.getByTestId('conflict-lite-only-n-iter14-plugin-card')).toBeVisible();

    // 将同卡双端修改的 n-iter14-root 切换为选用插件副库离线版本（已验证状态）
    await page.getByTestId('conflict-card-choice-lite-n-iter14-root').click();
    await expect(page.getByTestId('conflict-card-choice-lite-n-iter14-root')).toHaveAttribute(
      'data-selected',
      'true',
    );

    // 5. 执行无损并集合流并一键打开合流后画板
    await page.getByTestId('resolve-conflict-merged-btn').click();
    await expect(modal).toBeHidden();
    await expect(page.getByTestId('lite-conflict-resolved-banner')).toBeVisible();

    await page.getByTestId('open-resolved-board-btn').click();
    await expect(page).toHaveURL(new RegExp(`/write\\?board=${boardId}`));

    // 验证合流后画板正文与 4 张卡片全部无损落库生效
    const finalCkpts = await page.request.get(`/api/thinking/checkpoints?diary_id=${boardId}`);
    expect(finalCkpts.ok()).toBeTruthy();
    const ckptsJson = await finalCkpts.json();
    const active = ckptsJson.checkpoints.find(
      (c: { ckpt_id: string }) => c.ckpt_id === ckptsJson.active_ckpt_id,
    );
    expect(active.graph.nodes).toHaveLength(4);
    const mergedRoot = active.graph.nodes.find((n: { id: string }) => n.id === 'n-iter14-root');
    expect(mergedRoot.dev_status).toBe('verified');
    expect(mergedRoot.pinned).toBe(true);
  });
});
