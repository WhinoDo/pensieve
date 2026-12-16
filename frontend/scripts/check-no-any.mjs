// 零 any 守门：扫描 src/ 下的显式 any 写法（类型注解、as any、<any>、any[] 等）。
// `unknown` 不受限——它是类型安全的替代品。
import { readdir, readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../src', import.meta.url));
const patterns = [
  /:\s*any\b/,          // x: any
  /\bas\s+any\b/,       // as any
  /<any[,> ]/,          // 泛型 <any, ...> / <any>
  /\bany\s*\[\]/,       // any[]
  /\bany\s*\|/,         // any | T
  /\|\s*any\b/,         // T | any
  /Record<[^,]+,\s*any>/,
];

async function* walk(dir) {
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) {
      yield* walk(path);
    } else if (/\.(ts|tsx)$/.test(entry.name)) {
      yield path;
    }
  }
}

const offenders = [];
for await (const path of walk(root)) {
  const text = await readFile(path, 'utf8');
  const lines = text.split('\n');
  lines.forEach((line, index) => {
    const withoutComments = line.replace(/\/\/.*$/, '').replace(/\/\*.*?\*\//g, '');
    if (patterns.some((re) => re.test(withoutComments))) {
      offenders.push(`${path}:${index + 1}: ${line.trim()}`);
    }
  });
}

if (offenders.length > 0) {
  console.error(`发现 ${offenders.length} 处显式 any：`);
  for (const item of offenders) console.error(`  ${item}`);
  process.exit(1);
}
console.log('check-no-any：src/ 无显式 any ✓');
