// 본 레포 Edge 시험을 돌리는 동안, 옮기려는 모듈의 함수 호출(인자 · 결과)을 받아 적는 갈고리. record.mjs가 --import로 끼움.
//   대상 모듈을 부르는 import를 감싼 모듈로 바꿈 → 다른 모듈 · 시험에서 부른 것이 적힘 (모듈 안에서 서로 부르는 것은 안 적힘)
//   JSON으로 못 옮기는 인자(함수 · DB 가짜 · 순환)가 있는 호출은 건너뜀. 끝날 때 PARITY_OUT에 파일 하나
import { registerHooks } from 'node:module';
import { writeFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const root = process.env.PARITY_ROOT; // …/supabase/functions/_shared
const exported = JSON.parse(process.env.PARITY_EXPORTS); // { "ai/ko": { fns: [...], others: [...] } }
const cap = Number(process.env.PARITY_CAP ?? 200); // 시험 파일 하나에서 함수마다 최대
const targets = new Map(Object.keys(exported).map((m) => [pathToFileURL(path.join(root, `${m}.ts`)).href, m]));

const SKIP = Symbol('skip');

function encode(value, seen = new Set()) {
  if (value === null || typeof value === 'boolean' || typeof value === 'string') return value;
  if (value === undefined) return { $u: 1 };
  if (typeof value === 'number') return Number.isFinite(value) ? value : { $num: String(value) };
  if (typeof value !== 'object') throw SKIP; // 함수 · bigint · symbol
  if (seen.has(value)) throw SKIP;
  seen.add(value);
  let out;
  if (value instanceof Date) out = { $date: Number.isNaN(value.getTime()) ? null : value.toISOString() };
  else if (value instanceof Map) out = { $map: [...value].map(([k, v]) => [encode(k, seen), encode(v, seen)]) };
  else if (value instanceof Set) out = { $set: [...value].map((v) => encode(v, seen)) };
  else if (Array.isArray(value)) out = value.map((v) => encode(v, seen));
  else {
    const proto = Object.getPrototypeOf(value);
    if (proto !== Object.prototype && proto !== null) throw SKIP; // 클래스 인스턴스
    out = {};
    for (const [k, v] of Object.entries(value)) if (v !== undefined) out[k] = encode(v, seen); // JSON처럼 undefined 칸은 뺌
  }
  seen.delete(value);
  return out;
}

const errorOf = (e) => ({ name: e?.name, code: e?.code, message: String(e?.message ?? e), details: safe(e?.details) });
function safe(v) {
  try {
    return v === undefined ? undefined : encode(v);
  } catch {
    return undefined;
  }
}

const cases = [];
const seenKeys = new Set();
const counts = new Map();

function record(mod, fn, args, argsText, call, outcome) {
  const key = `${mod}|${fn}|${argsText}`;
  if (seenKeys.has(key)) return;
  const n = counts.get(`${mod}|${fn}`) ?? 0;
  if (n >= cap) return;
  const entry = { module: mod, fn, args };
  try {
    if ('error' in outcome) entry.error = errorOf(outcome.error);
    else entry.result = encode(outcome.result);
    const after = encode(call);
    if (JSON.stringify(after) !== argsText) entry.args_after = after; // 인자를 고치는 함수
    if (JSON.stringify(entry).length > 120_000) return;
  } catch {
    return;
  }
  seenKeys.add(key);
  counts.set(`${mod}|${fn}`, n + 1);
  cases.push(entry);
}

globalThis.__parity = {
  call(mod, name, fn, self, callArgs) {
    let args;
    let argsText;
    try {
      args = encode(callArgs);
      argsText = JSON.stringify(args);
    } catch {
      return fn.apply(self, callArgs);
    }
    let out;
    try {
      out = fn.apply(self, callArgs);
    } catch (error) {
      record(mod, name, args, argsText, callArgs, { error });
      throw error;
    }
    if (out && typeof out.then === 'function') {
      return out.then(
        (result) => (record(mod, name, args, argsText, callArgs, { result }), result),
        (error) => {
          record(mod, name, args, argsText, callArgs, { error });
          throw error;
        },
      );
    }
    record(mod, name, args, argsText, callArgs, { result: out });
    return out;
  },
};

process.on('exit', () => {
  if (cases.length) writeFileSync(path.join(process.env.PARITY_OUT, `part-${process.pid}.json`), JSON.stringify(cases));
});

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('parity-orig:')) return { url: `${specifier.slice('parity-orig:'.length)}?orig`, shortCircuit: true };
    const resolved = nextResolve(specifier, context);
    if (targets.has(resolved.url)) return { ...resolved, url: `${resolved.url}?wrap`, shortCircuit: true };
    return resolved;
  },
  load(url, context, nextLoad) {
    if (!url.endsWith('?wrap')) return nextLoad(url, context);
    const orig = url.slice(0, -'?wrap'.length);
    const mod = targets.get(orig);
    const { fns, others } = exported[mod];
    const from = JSON.stringify(`parity-orig:${orig}`);
    const source = [
      `import * as o from ${from};`,
      others.length ? `export { ${others.join(', ')} } from ${from};` : '',
      // function 선언은 끌어올려져서 모듈이 서로 부르는 고리에서도 안전
      ...fns.map((n) => `export function ${n}(...a) { return globalThis.__parity.call(${JSON.stringify(mod)}, ${JSON.stringify(n)}, o.${n}, this, a); }`),
      // 인자 수(.length)를 보는 시험이 있어 원래 값으로
      ...fns.map((n) => `Object.defineProperty(${n}, 'length', { value: o.${n}.length });`),
    ].join('\n');
    return { format: 'module', source, shortCircuit: true };
  },
});
