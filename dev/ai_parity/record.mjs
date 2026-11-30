// 본 레포 Edge 시험이 부르는 함수의 입력 · 결과를 받아 Python 대조용 fixture를 만듦 (E5 AI 함수 이전)
//   node dev/ai_parity/record.mjs --repo <본 레포 폴더> --modules ai/ko,ai/view [--cap 200]
//   결과: api/tests/talk/fixtures/<모듈, /는 __>.json.gz — 대조는 api/tests/talk/test_parity.py
//   본 레포는 읽기만 함. node 24 이상(타입 지우기 · registerHooks). 시험 파일은 _shared 전부를 하나씩 돌림(실패한 시험이 있으면 알림)
import { spawnSync, execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { gzipSync } from 'node:zlib';

const here = path.dirname(fileURLToPath(import.meta.url));
const arg = (name, fallback) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > 0 ? process.argv[i + 1] : fallback;
};
const repo = arg('repo');
const modules = (arg('modules') ?? '').split(',').filter(Boolean);
if (!repo || !modules.length) {
  console.error('node dev/ai_parity/record.mjs --repo <본 레포> --modules ai/ko,ai/view');
  process.exit(2);
}
const shared = path.resolve(repo, 'supabase/functions/_shared');
const outDir = path.resolve(here, '../../api/tests/talk/fixtures');
const commit = execFileSync('git', ['-C', repo, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();

// 내보내는 이름을 함수(감쌀 것)와 그 밖(그대로 다시 내보낼 것)으로
const exported = {};
for (const m of modules) {
  let loaded;
  try {
    loaded = await import(pathToFileURL(path.join(shared, `${m}.ts`)).href);
  } catch (e) {
    console.log(`${m}: node에서 못 읽어 건너뜀 (${e.code ?? e.message}) — Deno 전용 import가 있는 파일은 손으로 시험`);
    continue;
  }
  const fns = [];
  const others = [];
  for (const [name, value] of Object.entries(loaded)) {
    if (typeof value === 'function' && !/^class[\s{]/.test(Function.prototype.toString.call(value))) fns.push(name);
    else others.push(name);
  }
  exported[m] = { fns, others };
}

const tests = readdirSync(shared, { recursive: true })
  .map((f) => String(f).replaceAll('\\', '/'))
  .filter((f) => f.endsWith('.test.ts'))
  .sort();
const parts = mkdtempSync(path.join(tmpdir(), 'ai-parity-'));
const cases = [];
const failed = [];
try {
  for (const t of tests) {
    const done = spawnSync(process.execPath, ['--import', pathToFileURL(path.join(here, 'register.mjs')).href, path.join(shared, t)], {
      env: { ...process.env, PARITY_ROOT: shared, PARITY_EXPORTS: JSON.stringify(exported), PARITY_OUT: parts, PARITY_CAP: arg('cap', '200') },
      encoding: 'utf8',
      timeout: 120_000,
    });
    if (done.status !== 0) failed.push(`${t}: ${(done.stderr || done.stdout).split('\n').filter((l) => /not ok|Error/.test(l)).slice(0, 3).join(' / ')}`);
    for (const f of readdirSync(parts)) {
      cases.push(...JSON.parse(readFileSync(path.join(parts, f), 'utf8')));
      rmSync(path.join(parts, f));
    }
  }
} finally {
  rmSync(parts, { recursive: true, force: true });
}

mkdirSync(outDir, { recursive: true });
const cap = Number(arg('cap', '200'));
for (const m of Object.keys(exported)) {
  const seen = new Set();
  const counts = new Map();
  const mine = [];
  for (const c of cases) {
    if (c.module !== m) continue;
    const key = `${c.fn}|${JSON.stringify(c.args)}`;
    if (seen.has(key) || (counts.get(c.fn) ?? 0) >= cap) continue;
    seen.add(key);
    counts.set(c.fn, (counts.get(c.fn) ?? 0) + 1);
    delete c.module;
    mine.push(c);
  }
  const file = path.join(outDir, `${m.replaceAll('/', '__')}.json.gz`);
  if (!mine.length) {
    rmSync(file, { force: true });
    console.log(`${m}: 적은 경우 없음 — 손으로 시험할 것`);
    continue;
  }
  const body = JSON.stringify({ module: m, source_commit: commit, functions: exported[m].fns, cases: mine });
  writeFileSync(file, gzipSync(body, { level: 9 }));
  const missing = exported[m].fns.filter((f) => !counts.has(f));
  console.log(`${m}: 함수 ${exported[m].fns.length}개 중 ${counts.size}개에서 ${mine.length}건 → ${path.relative(process.cwd(), file)}`);
  if (missing.length) console.log(`  시험이 안 부르거나 못 적은 함수(직접 경우를 만들 것): ${missing.join(', ')}`);
}
if (failed.length) {
  console.log(`실패한 시험 파일 ${failed.length}개:\n  ${failed.join('\n  ')}`);
  process.exitCode = 1;
}
