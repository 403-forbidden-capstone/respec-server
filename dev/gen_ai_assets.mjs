// 서버 AI 모듈(api/app/ai)의 자료를 본 레포 Edge 코드에서 뽑음 — 손으로 베끼지 않음 (Node 24 이상: .ts를 바로 읽음)
//
//   node dev/gen_ai_assets.mjs --main-repo <본 레포 폴더(최신 main, 커밋한 상태)>
//
// 만드는 것
//   api/app/ai/prompts/<이름>.md          지금 쓰는 판의 원본(git에 커밋된 바이트 그대로) = 이미지에 든 기본값
//   api/app/ai/prompts/bundled.json       기본값의 본 레포 커밋 · 파일 sha256 · 지점별 파일 이름
//   api/app/ai/schemas/<id>.json          지점이 쓰는 기준 스키마
//   api/tests/ai/fixtures/parity.json     TS가 낸 정답(지점 설정 · 프롬프트 읽기 · 템플릿 · 스키마 · 외국 글자 · Gemini 본문) — 파이썬이 같은지 대조
//   api/tests/ai/fixtures/responses.json  본 레포 시험의 녹화 응답 7개(지점마다)와 기대값
// 본 레포의 지점 설정 · 스키마 · 판이 바뀌면 다시 돌리고 diff를 확인함. api/app/ai/points.py의 지점 설정은 시험이 parity.json과 대조함.
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const serverRoot = path.resolve(here, '..');
const at = process.argv.indexOf('--main-repo');
if (at < 0) throw new Error('--main-repo <본 레포 폴더>가 필요함');
const mainRepo = path.resolve(process.argv[at + 1]);

const shared = path.join(mainRepo, 'supabase/functions/_shared');
const load = (rel) => import(pathToFileURL(path.join(shared, rel)).href);
const git = (...args) => execFileSync('git', ['-C', mainRepo, ...args], { maxBuffer: 32 * 1024 * 1024 });

const { POINTS } = await load('prompts/index.ts');
const { schemaOf } = await load('ai/schemas/index.ts');
const schemaLib = await load('ai/schema.ts');
const llm = await load('ai/llm.ts');
const gemini = await load('ai/gemini.ts');
const renderLib = await load('ai/render.ts');
const gen = await load('prompts/gen.mjs');

const commit = git('rev-parse', 'HEAD').toString().trim();
if (git('status', '--porcelain', '--', 'supabase', 'docs/ai-lab/prompts').toString().trim()) {
  throw new Error('본 레포에 커밋 안 한 변경이 있음 — 커밋한 상태에서 돌릴 것');
}

const out = (rel, text) => {
  const file = path.join(serverRoot, rel);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text);
  console.log(`[gen] ${rel}`);
};
const json = (v) => `${JSON.stringify(v, null, 2)}\n`;

// ---- 기본 프롬프트 · 스키마 ----------------------------------------------------

const bundled = { repo: '403-forbidden-capstone/respec-alarm-capstone', commit, points: {} };
const promptsDir = path.join(serverRoot, 'api/app/ai/prompts');
fs.rmSync(promptsDir, { recursive: true, force: true });
for (const [point, cfg] of Object.entries(POINTS)) {
  const name = `${cfg.prompt.id}.${cfg.prompt.version}`;
  const bytes = git('show', `HEAD:docs/ai-lab/prompts/${name}.md`);
  out(`api/app/ai/prompts/${name}.md`, bytes);
  bundled.points[point] = { name, sha256: createHash('sha256').update(bytes).digest('hex') };
}
out('api/app/ai/prompts/bundled.json', json(bundled));

const schemaIds = [...new Set(Object.values(POINTS).map((c) => c.schema))];
fs.rmSync(path.join(serverRoot, 'api/app/ai/schemas'), { recursive: true, force: true });
for (const id of schemaIds) out(`api/app/ai/schemas/${id}.json`, json(schemaOf(id)));

// ---- 대조용 정답 ---------------------------------------------------------------

const points = Object.fromEntries(
  Object.entries(POINTS).map(([point, c]) => [
    point,
    {
      prompt: `${c.prompt.id}.${c.prompt.version}`,
      schema: c.schema,
      effort: c.effort,
      maxTokens: c.maxTokens,
      thinking: c.thinking,
      timeoutMs: c.timeoutMs,
      retryOnTimeout: c.retryOnTimeout,
      cacheSystem: c.cacheSystem,
    },
  ]),
);

const prompts = Object.fromEntries(
  Object.entries(POINTS).map(([point, c]) => [point, { id: c.prompt.id, version: c.prompt.version, meta: c.prompt.meta, system: c.prompt.system, user: c.prompt.user }]),
);

// 템플릿마다 세 가지 값 꾸러미(섹션 모두 참 · 모두 거짓 · 번갈아) — 값 모양은 템플릿 태그에서 만듦
function varsFor(template, variant) {
  const tags = [...template.matchAll(/\{\{\s*([#^/!&]?)\s*([^}]*?)\s*\}\}/g)].filter((m) => m[1] !== '!');
  const sections = new Set(tags.filter((m) => m[1] === '#' || m[1] === '^').map((m) => m[2]));
  const dotted = new Set();
  let current = [];
  for (const [, sigil, name] of tags) {
    if (sigil === '#' || sigil === '^') current.push(name);
    else if (sigil === '/') current.pop();
    else if (name === '.') dotted.add(current[current.length - 1]);
  }
  const names = [...new Set(tags.filter((m) => m[1] !== '/' && m[2] !== '.').map((m) => m[2]))];
  const flat = {};
  const put = (target, name, value) => {
    const parts = name.split('.');
    let t = target;
    for (const p of parts.slice(0, -1)) t = t[p] = typeof t[p] === 'object' && t[p] !== null ? t[p] : {};
    if (!(parts.at(-1) in t)) t[parts.at(-1)] = value;
  };
  let n = 0;
  for (const name of names) if (!sections.has(name)) put(flat, name, name.length % 2 ? `값 ${name} <&"'{{x}}` : (n += 7) + 0.5);
  const items = () => {
    const inner = {};
    for (const name of names) if (!sections.has(name)) put(inner, name, `항목 ${name}`);
    return [inner, { ...inner }];
  };
  let i = 0;
  for (const name of sections) {
    const truthy = variant === 'all' || (variant === 'mixed' && i++ % 2 === 0);
    const value = !truthy ? (i % 3 === 0 ? [] : false) : dotted.has(name) ? ['충전기', '노트북'] : items();
    const parts = name.split('.');
    if (parts.length === 1) flat[name] = value;
    else put(flat, name, value);
  }
  return flat;
}

const renderCases = [];
for (const [point, c] of Object.entries(POINTS)) {
  for (const variant of ['all', 'none', 'mixed']) {
    const vars = varsFor(c.prompt.user, variant);
    renderCases.push({ name: `${point}/${variant}`, template: c.prompt.user, vars, expected: attempt(() => renderLib.render(c.prompt.user, vars)), names: renderLib.templateVars(c.prompt.user) });
  }
}
function attempt(fn) {
  try {
    return { ok: fn() };
  } catch (e) {
    return { error: e.message };
  }
}
const smallRender = [
  ['{{name}}님 · {{ user.name }} · {{&user.alias}}', { name: '지민', user: { name: '서연', alias: 'u1' } }],
  ['{{a}}/{{b}}/{{c}}', { a: 0, b: 12.5, c: false }],
  ['{{#days}}{{name}}:{{#slots}} {{.}}{{/slots}};{{/days}}', { days: [{ name: '월', slots: ['09:00', '13:00'] }, { name: '화', slots: [] }] }],
  ['{{#q}}[{{id}}] {{text}}{{/q}}', { q: { id: 'q1', text: '이유?' } }],
  ['앞{{#x}}안{{/x}}뒤', { x: 0 }],
  ['앞{{#x}}안{{/x}}뒤', { x: '' }],
  ['앞{{^x}}안{{/x}}뒤', { x: null }],
  ['앞{{#x}}안{{/x}}뒤', { x: {} }],
  ['목록: {{#xs}}{{.}},{{/xs}}\n끝', { xs: [1, 2] }],
  ['a\r\n{{#x}}\r\nb\r\n{{/x}}\r\nc', { x: true }],
  ['### 준비물\n{{! 주석 }}\n{{#items}}\n- {{.}}\n{{/items}}\n  {{^items}}  \n없음\n{{/items}}\n끝 {{! 줄 가운데 }}표시', { items: [] }],
  ['{{list.0}} {{list.length}}', { list: ['a', 'b'] }],
  ['{{missing}}', {}],
  ['{{a.b}}', { a: {} }],
  ['{{a}}', { a: null }],
  ['{{a}}', { a: [1] }],
  ['{{a}}', { a: { b: 1 } }],
  ['{{a}}', { a: Number.MAX_VALUE }],
  ['{{#a}}x', { a: true }],
  ['x{{/a}}', { a: true }],
  ['{{#a}}{{/b}}', { a: true, b: true }],
  ['{{> part}}', {}],
  ['{{= <% %> =}}', {}],
  ['{{{a}}}', { a: 1 }],
  ['{{1a}}', {}],
  ['{{#.}}x{{/.}}', {}],
  ['첫 줄\n둘째 {{ 안 닫힘', {}],
];
for (const [i, [template, vars]] of smallRender.entries()) renderCases.push({ name: `small/${i}`, template, vars, expected: attempt(() => renderLib.render(template, vars)) });

// 스키마: API 변형 + 녹화 응답 · 망가뜨린 입력의 해석과 검증 오류
const responses = {};
for (const point of Object.keys(POINTS)) {
  const f = JSON.parse(fs.readFileSync(path.join(shared, `ai/fixtures/${point}.json`), 'utf8'));
  responses[point] = { response: f.response, expect: f.expect, api_mode: f.api_mode };
}
out('api/tests/ai/fixtures/responses.json', json(responses));

function mutations(value) {
  const list = [value, null, [], {}, '글', 3, 3.5, true];
  const walk = (v, put) => {
    if (Array.isArray(v)) {
      if (v.length) walk(v[0], (x) => put([x, ...v.slice(1)]));
      list.push(put([...v, 12345]));
    } else if (v && typeof v === 'object') {
      for (const k of Object.keys(v)) {
        const rest = { ...v };
        delete rest[k];
        list.push(put(rest));
        list.push(put({ ...v, [k]: 123456789 }));
        list.push(put({ ...v, [k]: '' }));
        list.push(put({ ...v, [k]: 'NULL' }));
        list.push(put({ ...v, [k]: ' 해당 없음 ' }));
        list.push(put({ ...v, [k]: null }));
        list.push(put({ ...v, [k]: '9999-99-99x\n' }));
        walk(v[k], (x) => put({ ...v, [k]: x }));
      }
      list.push(put({ ...v, 모르는_칸: 1 }));
    }
  };
  walk(value, (x) => x);
  return list.filter((x) => x !== undefined);
}

const CASES = 40;
const schemas = {};
for (const [point, c] of Object.entries(POINTS)) {
  const schema = schemaOf(c.schema);
  const info = schemaLib.toApiSchemaInfo(schema);
  const base = JSON.parse(responses[point].response.content.find((b) => b.type === 'text').text);
  // 망가뜨린 입력 전체에서 고르게 CASES개 (파일이 너무 커지지 않게)
  const all = [...new Map(mutations(base).map((data) => [JSON.stringify(data), data])).values()];
  const step = Math.max(1, all.length / CASES);
  const cases = [];
  for (let i = 0; i < all.length && cases.length < CASES; i = Math.round(i + step)) {
    const decoded = schemaLib.fromApiOutput(schema, all[i]);
    cases.push({ data: all[i], decoded, errors: schemaLib.validate(schema, decoded).errors });
  }
  schemas[c.schema] = { mode: info.mode, stats: info.stats, api: info.schema, limits: schemaLib.apiLimitProblems(info.schema), cases };
}

// 외국 글자 고치기
const user = '[기존 일정]\n- 캡스톤 회의\n사용자: 캡ス톤 회의 11시로';
const stray = [
  [{ title: '캡ス톤 회의' }, user],
  [{ title: 'スタバ에서 모임 · Starbucks' }, '내일 スタバ에서 모임 Starbucks'],
  [{ title: '캡ス톤 회의' }, '[a1] 캡스톤 회의\n사용자: 캡ス톤 회의 11시로'],
  [{ title: '캡ス톤에서 봐요' }, user],
  [{ title: '캡ス톤, 회의' }, user],
  [{ title: '캡ス톤 회의는 내일 11시예요' }, '[기존 일정]\n- 캡ス톤 회의\n사용자: 내일 회의 몇 시?'],
  [{ title: "'캡ス톤 회의' 11시예요" }, '[기존 일정]\n- 캡ス톤 회의\n사용자: 내일 회의 몇 시?'],
  [{ title: '회의ス' }, '회의 있어'],
  [{ title: '会議 일정', list: ['회ス의', { x: 'ок' }], n: 1, b: true, none: null }, '회의 · 회사 있어'],
  [{ title: '캡ス톤 캡タ톤' }, '캡스톤 · 캡숨톤'],
  [{ title: '캡ス톤' }, '캡스톤 캡숨톤'],
  [{ title: '그냥 한국어 · Starbucks' }, '아무 말'],
].map(([data, source]) => ({ data, source, expected: llm.fixStray(data, source) }));

// Gemini 요청 본문 · 응답 읽기
const geminiBodies = Object.fromEntries(
  Object.entries(POINTS).map(([point, c]) => [
    point,
    gemini.toGeminiBody(llm.buildRequest({ point, promptId: c.prompt.id, promptVersion: c.prompt.version, model: 'gemini-3.5-flash-lite', system: c.prompt.system, user: '안녕 {{x}}', schema: schemaOf(c.schema), effort: c.effort, maxTokens: c.maxTokens, thinking: c.thinking, cacheSystem: c.cacheSystem, timeoutMs: c.timeoutMs, retryOnTimeout: c.retryOnTimeout })),
  ]),
);
const rawResponses = [
  {},
  { candidates: [{ content: { parts: [{ text: '생각', thought: true }, { text: '{"a":' }, { text: '1}' }, { functionCall: {} }] }, finishReason: 'STOP' }], usageMetadata: { promptTokenCount: 100, candidatesTokenCount: 7, cachedContentTokenCount: 40, thoughtsTokenCount: 3 }, modelVersion: 'gemini-x', responseId: 'r1' },
  { candidates: [{ finishReason: 'MAX_TOKENS' }], usageMetadata: {} },
  { candidates: [{ finishReason: 'SAFETY' }] },
  { promptFeedback: { blockReason: 'PROHIBITED_CONTENT' }, usageMetadata: { promptTokenCount: 9 } },
  { candidates: [{ finishReason: 'OTHER', content: { parts: [{ text: 'x' }] } }] },
  { candidates: [{ content: {} }] },
].map((body) => ({ body, expected: gemini.fromGeminiBody(body, 'm') }));
const statusKinds = [[400, 'x'], [400, 'API key not valid'], [401, ''], [403, ''], [404, ''], [413, ''], [429, ''], [500, ''], [503, ''], [504, ''], [418, ''], [302, '']].map(([s, m]) => ({ status: s, message: m, kind: gemini.kindOfStatus(s, m) }));
const retryDelays = [{ details: [{ retryDelay: '17s' }] }, { details: [{ '@type': 'a' }, { retryDelay: '0.5s' }] }, { details: [{ retryDelay: '1m' }] }, {}, undefined].map((err) => ({ err: err ?? null, ms: gemini.retryDelayOf(err) }));

const mdCases = [
  '---\nid: T1\nversion: v1\nmodel: "m"\n---\n## system\n\n 가 \n\n## user\n{{x}}  \n\n',
  '﻿---\r\nid: T1\r\nversion: v9\r\n# 설명\r\n---\r\n\r\n## SYSTEM\r\ns\r\n##  user\r\nu\r\n',
  '첫 줄',
  '---\nid T1\n---',
  '---\nid: a\nid: b\n---',
  '---\nid: a\nversion:\n---',
  '---\nid: a\n',
  '---\nversion: v1\n---\n## system\ns\n## user\nu',
  '---\nid: a\nversion: v\n---\n## system\ns\n## system\ns\n## user\nu',
  '---\nid: a\nversion: v\n---\n군말\n## system\ns\n## user\nu',
  '---\nid: a\nversion: v\n---\n## user\nu',
  '---\nid: a\nversion: v\n---\n## system\ns\n## user\n\n',
  '---\nid: a\nversion: v\n---\n## system\n{{x}}\n## user\nu',
].map((text) => ({ text, expected: attempt(() => gen.parsePromptMd(text)) }));

out(
  'api/tests/ai/fixtures/parity.json',
  `${JSON.stringify({ commit, points, prompts, render: renderCases, schemas, stray, gemini: { requests: geminiBodies, responses: rawResponses, statusKinds, retryDelays }, markdown: mdCases })}
`,
);
console.log(`[gen] 끝 — 본 레포 ${commit.slice(0, 8)}`);
