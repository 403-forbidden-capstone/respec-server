// record_flows.mjs가 --import로 끼우는 갈고리 — voice-turn · voice-commit · 자동 정리 처리 함수의 호출 하나마다
// 받은 것(deps · 인자) · DB 쿼리와 결과(부른 순서) · 모델 요청과 답 · 지금 시각 · 시계 · 전후의 가짜 DB 표 · 돌려준 값(오류)을 적음.
// 처리 함수끼리 부르는 호출(자동 정리 → commitRoom)은 바깥 호출 하나로 봄. 모듈 안에서 서로 부르는 것은 안 적힘.
import { writeFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const root = process.env.FLOWS_ROOT; // …/supabase/functions/_shared
const exported = JSON.parse(process.env.FLOWS_EXPORTS); // { "ai/turn": { fns: [...], others: [...] } }
const wrapped = JSON.parse(process.env.FLOWS_WRAPPED); // { "ai/turn": ["handleVoiceTurn"] }
const targets = new Map(Object.keys(wrapped).map((m) => [pathToFileURL(path.join(root, `${m}.ts`)).href, m]));

const cases = [];
const recorders = new WeakSet(); // 이미 적는 중인 DB (겹쳐 부르는 처리 함수)
let active = 0;
let overlaps = 0;

// JSON처럼 복사 (undefined 칸은 빠짐), Date는 {$date}
function clone(v) {
  if (v === undefined) return null;
  return JSON.parse(
    JSON.stringify(v, function (k, x) {
      return this[k] instanceof Date ? { $date: this[k].toISOString() } : x;
    }),
  );
}

const isFake = (db) => db !== null && typeof db === 'object' && typeof db.tables === 'object';
const tablesOf = (db) => clone(db.tables);
const snapshot = (db) => ({ tables: tablesOf(db), seq: db.seq, now: db.now.toISOString(), failOn: clone(db.failOn) });

function wrapQuery(query, label, chain, events) {
  const proxy = new Proxy(query, {
    get(target, prop) {
      if (prop === 'then') {
        if (typeof target.then !== 'function') return undefined;
        return (onOk, onFail) => {
          const ev = { k: 'db', client: label, chain: clone(chain) };
          events.push(ev);
          return target
            .then(
              (r) => {
                // 진짜 Supabase처럼 JSON으로 건너옴 — 가짜 DB는 한 줄 안의 객체 참조 공유(대화 상태의 알람)를 남겨,
                // 한쪽을 고치면 다른 쪽도 바뀌는 운영에는 없는 동작이 생김
                const wire = r === undefined ? r : JSON.parse(JSON.stringify(r));
                ev.res = clone(wire);
                return wire;
              },
              (e) => {
                ev.throw = String(e?.message ?? e);
                throw e;
              },
            )
            .then(onOk, onFail);
        };
      }
      const v = target[prop];
      if (typeof v !== 'function') return v;
      return (...args) => {
        chain.push([prop, clone(args)]);
        const out = v.apply(target, args);
        return out === target ? proxy : wrapQuery(out, label, chain, events);
      };
    },
  });
  return proxy;
}

function wrapDb(db, label, events) {
  const proxy = new Proxy(db, {
    get(target, prop) {
      if (prop === 'from' || prop === 'rpc') {
        return (...args) => {
          let query;
          try {
            query = target[prop](...args);
          } catch (e) {
            // 시험이 from을 바꿔 바로 던지는 경우 — 실행 한 번으로 적음
            events.push({ k: 'db', client: label, chain: [[prop, clone(args)]], throwNow: String(e?.message ?? e) });
            throw e;
          }
          return wrapQuery(query, label, [[prop, clone(args)]], events);
        };
      }
      const v = target[prop];
      return typeof v === 'function' ? v.bind(target) : v;
    },
  });
  recorders.add(proxy);
  return proxy;
}

function wrapLlm(client, db, events) {
  return {
    create(params, options) {
      const ev = { k: 'llm', req: clone(params) };
      events.push(ev);
      const before = db ? JSON.stringify(tablesOf(db)) : null;
      let made;
      try {
        made = client.create(params, options);
      } catch (e) {
        made = Promise.reject(e);
      }
      // 시험의 가짜 답 함수가 그 사이 DB를 고치면(다른 요청 흉내) 고친 뒤의 표를 같이 적음
      if (db && JSON.stringify(tablesOf(db)) !== before) ev.tables = tablesOf(db);
      return Promise.resolve(made).then(
        (r) => {
          ev.res = clone(r);
          return r;
        },
        (e) => {
          ev.err = { kind: e?.kind ?? null, message: String(e?.message ?? e), status: e?.status ?? null, requestId: e?.requestId ?? null, retryAfterMs: e?.retryAfterMs ?? null };
          throw e;
        },
      );
    },
  };
}

const errorOf = (e) => ({ name: e?.name ?? null, code: e?.code ?? null, message: String(e?.message ?? e), details: e?.details === undefined ? null : clone(e.details) });

async function record(mod, name, fn, self, args) {
  const deps = args[0];
  if ((deps.service && recorders.has(deps.service)) || (deps.userDb && recorders.has(deps.userDb))) return fn.apply(self, args);
  const events = [];
  const entry = { module: mod, fn: name, args: clone(args.slice(1)), events };
  const fake = isFake(deps.service) ? deps.service : null;
  entry.fakeOk = fake !== null && (deps.userDb === undefined || deps.userDb === deps.service) && !Object.hasOwn(fake, 'from') && !Object.hasOwn(fake, 'rpc');
  if (fake) entry.before = snapshot(fake);
  const quota = deps.quota;
  entry.deps = {
    userId: deps.userId ?? null,
    model: deps.model ?? null,
    llm: Boolean(deps.llm),
    ioUserIds: deps.ioUserIds ?? null,
    parallelPreview: deps.parallelPreview ?? null,
    quota: quota?.log ? { limits: clone(quota.limits), entries: clone(quota.log.entries), inFlight: quota.log.inFlight, callTokens: quota.log.callTokens, now: quota.log.now() } : null,
    customQuota: Boolean(quota && !quota.log),
  };

  const next = { ...deps };
  if (deps.userDb) next.userDb = wrapDb(deps.userDb, 'user', events);
  if (deps.service) next.service = wrapDb(deps.service, 'service', events);
  if (deps.llm) next.llm = wrapLlm(deps.llm, fake, events);
  const now = deps.now ?? (() => new Date());
  next.now = () => {
    const d = now();
    events.push({ k: 'now', v: d.toISOString() });
    return d;
  };
  for (const key of ['clock', 'elapsed']) {
    if (!deps[key]) continue;
    next[key] = () => {
      const v = deps[key]();
      events.push({ k: key, v });
      return v;
    };
  }

  const alone = active === 0;
  const mark = overlaps;
  if (!alone) overlaps += 1;
  active += 1;
  const done = () => {
    active -= 1;
    entry.concurrent = !alone || overlaps !== mark;
    if (fake) {
      const after = snapshot(fake);
      entry.after = { tables: after.tables, seq: after.seq };
    }
    const index = cases.length;
    cases.push(null);
    cases[index] = clone(entry);
  };
  try {
    const result = await fn.apply(self, [next, ...args.slice(1)]);
    entry.result = clone(result);
    done();
    return result;
  } catch (error) {
    entry.error = errorOf(error);
    done();
    throw error;
  }
}

globalThis.__flows = { call: record };

process.on('exit', () => {
  if (cases.length) writeFileSync(path.join(process.env.FLOWS_OUT, `part-${process.pid}.json`), JSON.stringify({ cases }));
});

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('flows-orig:')) return { url: `${specifier.slice('flows-orig:'.length)}?orig`, shortCircuit: true };
    const resolved = nextResolve(specifier, context);
    if (targets.has(resolved.url)) return { ...resolved, url: `${resolved.url}?wrap`, shortCircuit: true };
    return resolved;
  },
  load(url, context, nextLoad) {
    if (!url.endsWith('?wrap')) return nextLoad(url, context);
    const orig = url.slice(0, -'?wrap'.length);
    const mod = targets.get(orig);
    const { fns, others } = exported[mod];
    const from = JSON.stringify(`flows-orig:${orig}`);
    const mine = wrapped[mod];
    const plain = [...others, ...fns.filter((n) => !mine.includes(n))];
    const source = [
      `import * as o from ${from};`,
      plain.length ? `export { ${plain.join(', ')} } from ${from};` : '',
      ...mine.map((n) => `export function ${n}(...a) { return globalThis.__flows.call(${JSON.stringify(mod)}, ${JSON.stringify(n)}, o.${n}, this, a); }`),
    ].join('\n');
    return { format: 'module', source, shortCircuit: true };
  },
});
