'use strict';
// nodelog: observe-only logger for every Node.js process started during a trial's agent phase.
// Shipped as the primase `nodelog` probe (primase/probes/nodelog.py); independent of any runtime
// add-on. Load it FIRST so later preloads that wrap stdout/stderr sit on top of it and this file
// records the bytes that actually leave the process:
//   NODELOG_DIR=/logs/agent/nodelog NODE_OPTIONS="--require /path/nodelog.cjs $NODE_OPTIONS"
//
// Guarantees: never writes to stdout/stderr, never changes the exit code, never patches fs,
// never creates process.stdout/stderr early (their getters are wrapped lazily), installs no
// signal handlers, keeps nothing alive. Any failure disables it silently.
//
// Files in $NODELOG_DIR:
//   calls.jsonl   one "start" and one "end" record per process (a start without an end means the
//                 process was killed by a signal or died hard)
//   out/<id>.txt  stdout+stderr as written, interleaved; first and last NODELOG_OUT_CAP bytes
//   .outkb        1 byte appended per KiB of out/ written: a cheap shared budget for NODELOG_MAX_BYTES
//
// Env: NODELOG_DIR (required to enable), NODELOG=0 (disable), NODELOG_OUT_CAP (default 65536,
// head and tail each), NODELOG_MAX_BYTES (default 200 MiB for out/), NODELOG_OUTPUT=0 (counts only),
// NODELOG_SKIP (regex on argv joined by spaces). NODELOG_PARENT is set for child processes.
(function nodelog() {
  const kLoaded = Symbol.for('nodelog.loaded');
  if (globalThis[kLoaded]) return;
  globalThis[kLoaded] = true;
  try {
    const env = process.env;
    const dir = env.NODELOG_DIR;
    if (!dir || env.NODELOG === '0') return;
    const { isMainThread } = require('node:worker_threads');
    if (!isMainThread) return; // worker threads share the process; the process is logged once
    const argv = process.argv;
    // The agent CLI itself is not task work: CLIs that ship their own node (cursor-agent) or speak a
    // machine-readable stream protocol are skipped.
    if (/[\\/]cursor-agent[\\/]/.test(process.execPath) || /[\\/]cursor-agent[\\/]/.test(argv[1] || '')) return;
    for (let i = 1; i < argv.length; i++) {
      if (argv[i] === '--output-format=stream-json' || (argv[i] === '--output-format' && argv[i + 1] === 'stream-json')) return;
    }
    if (env.NODELOG_SKIP) { try { if (new RegExp(env.NODELOG_SKIP).test(argv.join(' '))) return; } catch { /* bad regex: ignore */ } }

    const fs = require('node:fs');
    const path = require('node:path');
    // Own references, taken before any later preload could patch fs.
    const appendFileSync = fs.appendFileSync, writeFileSync = fs.writeFileSync, mkdirSync = fs.mkdirSync, statSync = fs.statSync;
    const absDir = path.resolve(dir);
    const outDir = path.join(absDir, 'out');
    mkdirSync(outDir, { recursive: true });
    const callsFile = path.join(absDir, 'calls.jsonl');
    const budgetFile = path.join(absDir, '.outkb');
    const num = (v, d) => { const n = Number(v); return Number.isFinite(n) && n >= 0 ? n : d; };
    const CAP = num(env.NODELOG_OUT_CAP, 65536);
    const MAX = num(env.NODELOG_MAX_BYTES, 200 * 1024 * 1024);
    const keepOutput = env.NODELOG_OUTPUT !== '0';

    const t0 = process.hrtime.bigint();
    const ts = Date.now();
    const id = `${process.pid}-${ts.toString(36)}`;
    const parent = env.NODELOG_PARENT || null;
    const depth = num(env.NODELOG_DEPTH, -1) + 1;
    env.NODELOG_PARENT = id;
    env.NODELOG_DEPTH = String(depth);
    let isTTY = null;
    try { const tty = require('node:tty'); isTTY = [tty.isatty(0), tty.isatty(1), tty.isatty(2)]; } catch { /* ignore */ }
    const line = (o) => { try { appendFileSync(callsFile, JSON.stringify(o) + '\n'); } catch { /* full disk etc. */ } };
    line({
      ev: 'start', id, parent, depth, pid: process.pid, ppid: process.ppid, ts, cwd: process.cwd(),
      execPath: process.execPath, argv: argv.slice(), execArgv: process.execArgv.slice(), isTTY,
      NODE_OPTIONS: env.NODE_OPTIONS || '', node: process.version,
    });

    // Capture: byte counts always; head + rolling tail of the interleaved text when keepOutput.
    const bytes = { stdout: 0, stderr: 0 };
    let head = [], headLen = 0, tail = [], tailLen = 0, total = 0;
    function capture(name, chunk, encoding) {
      let buf;
      if (typeof chunk === 'string') buf = Buffer.from(chunk, typeof encoding === 'string' && Buffer.isEncoding(encoding) ? encoding : 'utf8');
      else if (chunk instanceof Uint8Array) buf = Buffer.from(chunk.buffer, chunk.byteOffset, chunk.byteLength);
      else return;
      bytes[name] += buf.length;
      total += buf.length;
      if (!keepOutput || CAP === 0) return;
      if (headLen < CAP) {
        const take = Math.min(CAP - headLen, buf.length);
        head.push(Buffer.from(buf.subarray(0, take))); headLen += take;
        buf = buf.subarray(take);
        if (!buf.length) return;
      }
      tail.push(Buffer.from(buf)); tailLen += buf.length;
      while (tailLen - tail[0].length >= CAP) tailLen -= tail.shift().length;
    }
    function wrapStream(name) {
      const d = Object.getOwnPropertyDescriptor(process, name);
      if (!d || !d.configurable || typeof d.get !== 'function') return;
      let wrapped = null;
      Object.defineProperty(process, name, {
        configurable: true, enumerable: d.enumerable,
        get() {
          const stream = d.get.call(this);
          if (stream && stream !== wrapped && typeof stream.write === 'function') {
            wrapped = stream;
            const orig = stream.write;
            stream.write = function write(chunk, encoding, cb) {
              try { capture(name, chunk, encoding); } catch { /* never interfere */ }
              return orig.apply(this, arguments);
            };
          }
          return stream;
        },
        set: d.set,
      });
    }
    wrapStream('stdout');
    wrapStream('stderr');

    let uncaught = null;
    // Monitor only: does not change how the error is handled or printed.
    process.on('uncaughtExceptionMonitor', (err) => { try { uncaught = String((err && err.stack) || err).slice(0, 4000); } catch { /* ignore */ } });

    process.once('exit', (code) => {
      try {
        let outFile = null, outDropped = null;
        if (keepOutput && total > 0 && CAP > 0) {
          let used = 0; try { used = statSync(budgetFile).size * 1024; } catch { /* first writer */ }
          const parts = head.slice();
          if (tailLen > 0) {
            const tailBuf = Buffer.concat(tail);
            const omitted = total - headLen - Math.min(tailLen, CAP);
            if (omitted > 0) parts.push(Buffer.from(`\n[nodelog: ${omitted} bytes omitted]\n`));
            parts.push(omitted > 0 ? tailBuf.subarray(tailBuf.length - CAP) : tailBuf);
          }
          const data = Buffer.concat(parts);
          if (used + data.length > MAX) outDropped = 'max_bytes';
          else {
            const rel = path.join('out', `${id}.txt`);
            writeFileSync(path.join(absDir, rel), data, { flag: 'wx' });
            appendFileSync(budgetFile, Buffer.alloc(Math.ceil(data.length / 1024), 46));
            outFile = rel;
          }
        }
        line({
          ev: 'end', id, pid: process.pid, ts: Date.now(),
          exitCode: typeof code === 'number' ? code : (process.exitCode ?? 0), signal: null,
          durMs: Number(process.hrtime.bigint() - t0) / 1e6,
          stdoutBytes: bytes.stdout, stderrBytes: bytes.stderr, outFile, outDropped,
          truncated: total - headLen - Math.min(tailLen, CAP) > 0,
          uncaught,
        });
      } catch { /* never interfere with exit */ }
    });
  } catch { /* disabled */ }
})();
