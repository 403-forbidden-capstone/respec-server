// 본 레포 Edge 흐름 시험(voice.flow · voice.quota · voice-commit · auto-commit)의 처리 함수 호출을 받아 적어 Python 대조용 자료를 만듦
//   node dev/ai_parity/record_flows.mjs --repo <본 레포 폴더>
//   결과: api/tests/talk/fixtures/flows/<시험 파일>.json.gz — 대조는 api/tests/talk/test_flows.py
//   DB 결과는 진짜 Supabase처럼 JSON으로 건너가게 함 (register_flows.mjs) — Edge 가짜 DB가 남기는 객체 참조 공유를 끊음
//   본 레포는 읽기만 함. 가짜 DB · 가짜 모델만 쓰는 시험이라 네트워크 · 키 없음. node 24 이상
import { spawnSync, execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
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
if (!repo) {
  console.error('node dev/ai_parity/record_flows.mjs --repo <본 레포>');
  process.exit(2);
}
const TESTS = ['ai/voice.flow.test.ts', 'ai/voice.quota.test.ts', 'ai/voice-commit.test.ts', 'ai/auto-commit.test.ts'];
const WRAPPED = { 'ai/turn': ['handleVoiceTurn'], 'ai/voice-commit': ['handleVoiceCommit', 'commitRoom'], 'ai/auto-commit': ['runAutoCommit'] };
const shared = path.resolve(repo, 'supabase/functions/_shared');
const outDir = path.resolve(here, '../../api/tests/talk/fixtures/flows');
const commit = execFileSync('git', ['-C', repo, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();

const exported = {};
for (const m of Object.keys(WRAPPED)) {
  const loaded = await import(pathToFileURL(path.join(shared, `${m}.ts`)).href);
  const fns = [];
  const others = [];
  for (const [name, value] of Object.entries(loaded)) {
    if (typeof value === 'function' && !/^class[\s{]/.test(Function.prototype.toString.call(value))) fns.push(name);
    else others.push(name);
  }
  exported[m] = { fns, others };
}

// 큰 값(글 · 객체 · 목록)은 같은 것을 한 번만 — {"$b": 지문}, 안쪽부터 바꿔 겹치는 부분(대화 상태 · 프롬프트 · 표)을 줄임
const INTERN_CHARS = 160;
function intern(value, blobs) {
  let node = value;
  if (Array.isArray(value)) node = value.map((v) => intern(v, blobs));
  else if (value !== null && typeof value === 'object') node = Object.fromEntries(Object.entries(value).map(([k, v]) => [k, intern(v, blobs)]));
  else if (typeof value !== 'string') return value;
  const text = JSON.stringify(node);
  if (text.length <= INTERN_CHARS) return node;
  const key = createHash('sha1').update(text).digest('hex').slice(0, 14);
  blobs[key] ??= node;
  return { $b: key };
}

mkdirSync(outDir, { recursive: true });
const failed = [];
for (const t of TESTS) {
  const parts = mkdtempSync(path.join(tmpdir(), 'ai-flows-'));
  try {
    const done = spawnSync(process.execPath, ['--import', pathToFileURL(path.join(here, 'register_flows.mjs')).href, path.join(shared, t)], {
      env: { ...process.env, FLOWS_ROOT: shared, FLOWS_EXPORTS: JSON.stringify(exported), FLOWS_WRAPPED: JSON.stringify(WRAPPED), FLOWS_OUT: parts },
      encoding: 'utf8',
      timeout: 300_000,
      maxBuffer: 64 * 1024 * 1024,
    });
    if (done.status !== 0) failed.push(`${t}: ${(done.stderr || done.stdout).split('\n').filter((l) => /not ok|Error/.test(l)).slice(0, 5).join(' / ')}`);
    const cases = [];
    const blobs = {};
    for (const f of readdirSync(parts)) {
      const part = JSON.parse(readFileSync(path.join(parts, f), 'utf8'));
      cases.push(...part.cases.map((c) => intern(c, blobs)));
    }
    const name = path.basename(t, '.test.ts');
    writeFileSync(path.join(outDir, `${name}.json.gz`), gzipSync(JSON.stringify({ test: t, source_commit: commit, cases, blobs }), { level: 9 }));
    const count = {};
    for (const c of cases) {
      const fn = c.$b ? blobs[c.$b].fn : c.fn;
      const name2 = fn?.$b ? blobs[fn.$b] : fn;
      count[name2] = (count[name2] ?? 0) + 1;
    }
    console.log(`${t}: ${cases.length}건 ${JSON.stringify(count)} · 조각 ${Object.keys(blobs).length}`);
  } finally {
    rmSync(parts, { recursive: true, force: true });
  }
}
if (failed.length) {
  console.log(`실패한 시험 파일 ${failed.length}개:\n  ${failed.join('\n  ')}`);
  process.exitCode = 1;
}
