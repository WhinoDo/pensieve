// 从运行中的 FastAPI 拉取 /openapi.json 快照，供 openapi-typescript 离线生成。
// 用法：node scripts/fetch-openapi.mjs [http://127.0.0.1:8095/openapi.json]
// 位置参数优先，其次 OPENAPI_URL，最后默认 8095；不接受 --url 形式。
import { writeFile } from 'node:fs/promises';

const url =
  process.argv[2] ??
  process.env.OPENAPI_URL ??
  'http://127.0.0.1:8095/openapi.json';

const response = await fetch(url);
if (!response.ok) {
  console.error(`拉取失败：${response.status} ${url}`);
  process.exit(1);
}
const spec = await response.text();
await writeFile(new URL('../openapi.json', import.meta.url), spec);
console.log(`已写入 openapi.json（来自 ${url}）`);
