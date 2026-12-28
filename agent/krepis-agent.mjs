#!/usr/bin/env node
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer, request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { pipeline } from 'node:stream/promises';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const model = process.argv[2];
const key = process.env.KREPIS_ROUTER_KEY;
const signIn = process.env.CLAUDE_CODE_OAUTH_TOKEN;
// Claude Code's tools can read its variables, so it gets this in place of the router's key. Only the relay takes it.
const pass = randomBytes(24).toString('hex');
const workedBy = [{ model: model ?? '', family: 'claude' }];
const INSTRUCTIONS = 'Before you start, read the instructions of the project in CLAUDE.md or AGENTS.md, if there are any.';
const modes = { write: 'auto', review: 'plan' };
const messages = {
  [-32000]: 'Model sign-in or setup failed',
  [-32003]: 'Model limit reached',
  [-32004]: 'Model is out of credit',
  [-32005]: 'Model is unavailable',
  [-32602]: 'Invalid request',
};
const codes = { 400: -32602, 401: -32000, 402: -32004, 403: -32000, 429: -32003 };
// What the adapter calls an error that Claude Code did not get over. The rest are the sign-in or the setup.
const kinds = {
  rate_limit: -32003, billing_error: -32004, overloaded: -32005, server_error: -32005, transport_lost: -32005,
  invalid_request: -32602,
};
const pending = new Map();
const wantedModes = new Map();
const productTools = new Set(); // The sessions that have only the product's own tools.
const reportedModes = new Map(); // By session: the mode that the adapter named last.

/** One line for each failure. A body never goes in: it can quote the sign-in or the request. */
function note(step, facts) {
  process.stderr.write(JSON.stringify({ program: 'krepis-agent', step, model, ...facts }) + '\n');
}

function send(message) {
  // Child diagnostics and upstream error bodies can contain credentials.
  const wire = JSON.stringify(message, (_name, value) => {
    if (typeof value !== 'string') return value;
    for (const secret of [signIn, key && 'sk-' + key, key, pass]) {
      if (secret) value = value.replaceAll(secret, '[redacted]');
    }
    return value;
  });
  process.stdout.write(wire + '\n');
}

function fail(id, code, resetsAt) {
  note('failed', { code, meaning: messages[code] });
  send({
    jsonrpc: '2.0', id,
    error: {
      code, message: messages[code],
      data: { ...(resetsAt ? { resetsAt } : {}), _meta: { workedBy } },
    },
  });
}

function resetTime(headers) {
  const reset = headers['anthropic-ratelimit-unified-reset'] ?? headers['anthropic-ratelimit-requests-reset'];
  const retry = headers['retry-after'];
  const time = reset
    ? (/^\d+$/.test(reset) ? Number(reset) * 1000 : Date.parse(reset))
    : (/^\d+$/.test(retry) ? Date.now() + Number(retry) * 1000 : Date.parse(retry));
  return Number.isFinite(time) && Math.abs(time) <= 8.64e15 ? new Date(time).toISOString() : undefined;
}

const isDown = (status) => status === 408 || status >= 500;

/** Tries again when the other side can't be reached or is down: it may be restarting, or full for a moment. */
async function patiently(call, signal) {
  for (const wait of [1000, 4000, 0]) {
    try {
      const answer = await call();
      const status = answer.status ?? answer.statusCode;
      if (!isDown(status) || !wait) return answer;
      note('trying again', { status });
      answer.destroy?.();
    } catch (error) {
      if (!wait || signal?.aborted) throw error;
      note('trying again', { reason: error.name });
    }
    await delay(wait, undefined, { signal });
  }
}

async function discover(router) {
  const headers = { authorization: 'Bearer sk-' + key };
  async function read(path) {
    const response = await patiently(() => fetch(router + path, {
      headers, redirect: 'error', signal: AbortSignal.timeout(5000),
    }));
    // The table of codes is for a model's answers. A router without this list is a wrong address.
    if (!response.ok) throw codes[response.status] ?? (isDown(response.status) ? -32005 : -32000);
    return (await response.json()).data;
  }
  let listed;
  let info;
  try {
    listed = await read('/v1/models');
    if (!listed?.some((row) => row.id === model && row.mode === 'claude-plan')) throw -32602;
    info = await read('/v1/model/info');
  } catch (error) {
    throw typeof error === 'number' ? error : error instanceof SyntaxError ? -32000 : -32005;
  }
  const versions = new Set(info?.filter((row) => row.model_name === model)
    .map((row) => row.litellm_params?.model));
  const [entry] = versions;
  const version = /^anthropic\/claude-plan\/(claude-[\w.-]+)$/.exec(entry ?? '')?.[1];
  if (versions.size !== 1 || !version) throw -32000;
  return version;
}

/** Has no time limit: a long request can take minutes to its first word. Claude Code has one and then hangs up. */
function forward(target, headers, method, body, signal) {
  return new Promise((resolve, reject) => {
    const request = (target.protocol === 'https:' ? httpsRequest : httpRequest)(
      target, { headers, method, signal }, resolve,
    );
    request.once('error', reject);
    request.end(body);
  });
}

// Observe the router's status before Claude Code can wait or retry on its own.
// Forward the original Claude Code request to the fixed router, including its native sign-in.
function relay(router, version, terminal) {
  return createServer(async (incoming, outgoing) => {
    const path = incoming.url;
    if (incoming.headers['x-litellm-api-key'] !== pass
        || !/^\/anthropic\/v1\/(?:messages(?:\/count_tokens)?|models)(?:\?|$)/.test(path)) {
      outgoing.writeHead(403).end();
      return;
    }
    const target = new URL(router + path);
    const headers = { ...incoming.headers, host: target.host, 'x-litellm-api-key': 'sk-' + key };
    const prompt = [...pending].find(([, method]) => method === 'session/prompt')?.[0];
    const messagesRequest = incoming.method === 'POST' && /^\/anthropic\/v1\/messages(?:\?|$)/.test(path);
    // Claude Code hangs up when a prompt is cancelled. Then nothing has failed.
    const hungUp = new AbortController();
    outgoing.once('close', () => { if (!outgoing.writableEnded) hungUp.abort(); });
    const { signal } = hungUp;
    try {
      const chunks = [];
      for await (const chunk of incoming) chunks.push(chunk);
      const body = Buffer.concat(chunks);
      if (messagesRequest) {
        const asked = JSON.parse(body);
        // Work is done by the one model that was asked for. A request without tools is a helper of Claude Code's own:
        // its auto mode has another Claude model judge each command.
        if (asked.tools?.length && asked.model !== version) {
          note('another model', { asked: asked.model }); // A subagent. Only its own request fails.
          const error = { type: 'invalid_request_error', message: 'Only the model ' + version + ' is served here' };
          outgoing.writeHead(400, { 'content-type': 'application/json' }).end(JSON.stringify({ type: 'error', error }));
          return;
        }
      }
      const once = () => forward(target, headers, incoming.method, body, signal);
      const answer = await (messagesRequest ? patiently(once, signal) : once());
      const code = codes[answer.statusCode] ?? (isDown(answer.statusCode) ? -32005 : undefined);
      if (messagesRequest && code && prompt !== undefined) {
        note('refused', { status: answer.statusCode });
        answer.destroy();
        outgoing.writeHead(answer.statusCode).end();
        terminal(prompt, code, code === -32003 ? resetTime(answer.headers) : undefined);
        return;
      }
      outgoing.writeHead(answer.statusCode, answer.headers);
      answer.once('error', () => { if (!signal.aborted) note('answer lost', {}); }); // Claude Code asks again.
      await pipeline(answer, outgoing);
    } catch {
      // An answer that has begun and stops is Claude Code's to ask for again.
      if (signal.aborted || outgoing.headersSent) return;
      outgoing.destroy();
      if (messagesRequest && prompt !== undefined) terminal(prompt, -32005);
    }
  });
}

function publicModes(payload) {
  if (payload.modes) {
    const availableModes = Object.entries(modes)
      .filter(([, id]) => payload.modes.availableModes.some((mode) => mode.id === id))
      .map(([id]) => ({ id, name: id === 'write' ? 'Write' : 'Review' }));
    const currentModeId = Object.keys(modes).find((name) => modes[name] === payload.modes.currentModeId);
    if (currentModeId) payload.modes = { currentModeId, availableModes };
    else delete payload.modes;
  }
  if (payload.currentModeId) {
    payload.currentModeId = Object.keys(modes).find((name) => modes[name] === payload.currentModeId);
    if (!payload.currentModeId) return false;
  }
  if (payload.configOptions) {
    // ACP configuration can offer model changes. The CLI argument is the only model selector.
    payload.configOptions = payload.configOptions.filter((option) =>
      !['model', 'mode'].includes(option.id) && !['model', 'mode'].includes(option.category));
  }
  delete payload.models;
  return true;
}

async function connect(router, version) {
  const home = await mkdtemp(join(tmpdir(), 'krepis-agent-'));
  let child;
  let stopping = false;
  let stopped;
  const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
  function killGroup(signal) {
    if (!child?.pid) return;
    try {
      process.kill(-child.pid, signal);
    } catch (error) {
      if (error.code !== 'ESRCH') throw error;
    }
  }
  const server = relay(router, version, (id, code, reset) => {
    if (!stopping && pending.has(id)) {
      for (const open of pending.keys()) fail(open, code, reset);
      stop();
    }
  });
  function stop() {
    if (stopping) return;
    stopping = true;
    server.close();
    server.closeAllConnections();
    child?.stdin.end();
    stopped = (async () => {
      // EOF lets the adapter close and reap its own children before group signals.
      await delay(300);
      killGroup('SIGTERM');
      await delay(300);
      killGroup('SIGKILL');
      await rm(home, { recursive: true, force: true });
      input.close(); // Ends the loop over it below.
      process.stdin.destroy();
    })();
  }
  try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const adapter = fileURLToPath(import.meta.resolve('@agentclientprotocol/claude-agent-acp/package.json'));
    const noProxy = [process.env.NO_PROXY || process.env.no_proxy, '127.0.0.1'].filter(Boolean).join(',');
    child = spawn(process.execPath, [join(adapter, '..', 'dist', 'index.js')], {
      detached: true,
      stdio: ['pipe', 'pipe', 'ignore'],
      env: {
        // The product's own variables: its tools need them. None of those that steer Claude Code get through.
        ...Object.fromEntries(Object.entries(process.env).filter(([name]) => !/^(KREPIS_|ANTHROPIC_|CLAUDE|DISABLE_TELEMETRY$)/.test(name))),
        // A proxy of the product's is not for the way to the relay, which is on this machine.
        NO_PROXY: noProxy, no_proxy: noProxy,
        CLAUDE_CONFIG_DIR: home, CLAUDE_CODE_TMPDIR: tmpdir(),
        CLAUDE_CODE_OAUTH_TOKEN: signIn,
        ANTHROPIC_BASE_URL: 'http://127.0.0.1:' + server.address().port + '/anthropic',
        ANTHROPIC_CUSTOM_HEADERS: 'x-litellm-api-key: ' + pass,
        ANTHROPIC_MODEL: version, CLAUDE_CODE_SUBAGENT_MODEL: version,
        CLAUDE_AGENT_ACP_PROTOCOL: 'v1',
        CLAUDE_CODE_MAX_RETRIES: '2', // For an answer that stops halfway. The relay tries again for the rest.
        // Not DISABLE_TELEMETRY or CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: with either, auto mode has no judge and
        // asks for each command.
        DISABLE_ERROR_REPORTING: '1', DISABLE_AUTOUPDATER: '1',
      },
    });
    const output = createInterface({ input: child.stdout, crlfDelay: Infinity });
    child.stdin.on('error', () => stop());
    child.on('error', () => stop());
    child.on('exit', () => {
      if (!stopping) {
        for (const id of pending.keys()) fail(id, -32000);
      }
      stop();
    });
    output.on('line', (line) => {
      if (stopping) return;
      let message;
      try {
        message = JSON.parse(line);
      } catch {
        return; // The adapter may write diagnostics during startup.
      }
      if (!message.method) {
        const method = pending.get(message.id);
        if (!pending.delete(message.id)) return;
        if (message.error) {
          const code = message.error.code;
          const reset = Date.parse(message.error.data?.resetsAt);
          fail(message.id, Object.hasOwn(messages, code) ? code : code === -32600 ? -32602
            : kinds[message.error.data?.errorKind] ?? -32000,
            Number.isFinite(reset) ? new Date(reset).toISOString() : undefined);
          return;
        }
        if (message.result) {
          const { wanted, sessionId, tools } = wantedModes.get(message.id) ?? {};
          wantedModes.delete(message.id);
          if (wanted && (message.result.modes?.currentModeId ?? reportedModes.get(sessionId)) !== modes[wanted]) {
            // The adapter goes on in another mode when it can't set this one: one that writes, or one that asks for
            // each command, as with a model that has no auto mode.
            note('mode not set', { wanted });
            fail(message.id, -32000);
            return;
          }
          if (tools) productTools.add(message.result.sessionId);
          publicModes(message.result);
          if (method === 'session/prompt') {
            message.result._meta = { workedBy };
            if (message.result.usage) delete message.result.usage.cost;
          }
        }
      }
      const update = message.method === 'session/update' && message.params?.update;
      if (update) {
        const mode = update.configOptions?.find((option) => option.id === 'mode');
        const reported = mode?.currentValue ?? update.currentModeId;
        if (reported) reportedModes.set(message.params.sessionId, reported);
        if (!publicModes(update)) return;
        delete update.cost;
        if (update.usage) delete update.usage.cost;
      }
      send(message);
    });
    for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.once(signal, stop);
    for await (const line of input) {
      if (stopping) break;
      let message;
      try {
        message = JSON.parse(line);
      } catch {
        fail(null, -32602);
        continue;
      }
      const { id, method } = message;
      if (method === 'session/new') {
        const params = message.params;
        const meta = params?._meta?.krepis;
        if (!params || typeof (meta?.systemPrompt ?? '') !== 'string' || (meta?.mode !== undefined && !Object.hasOwn(modes, meta.mode))) {
          fail(id, -32602);
          continue;
        }
        const tools = meta?.externalTools === true || params._meta?.claudeCode?.options?.tools?.length === 0;
        const mode = meta?.mode ?? 'write';
        wantedModes.set(id, { wanted: !tools || mode === 'review' ? mode : undefined, tools });
        params.configOptions = [{ configId: 'mode', value: modes[mode] }];
        params._meta = {
          claudeCode: {
            options: {
              // None of the project's settings: they can send the sign-in elsewhere, run commands and allow tools.
              // They would bring the project's instructions too, so Claude is told to read those.
              model: version, settingSources: [], persistSession: false,
              // A review asks for each command. Auto mode's judge would let some of them write.
              settings: { useAutoModeDuringPlan: false },
              ...(meta?.systemPrompt ? { systemPrompt: tools ? meta.systemPrompt : meta.systemPrompt + '\n\n' + INSTRUCTIONS }
                : tools ? {} : { systemPrompt: { type: 'preset', preset: 'claude_code', append: INSTRUCTIONS } }),
              ...(Number.isInteger(meta?.maxTurns) ? { maxTurns: meta.maxTurns } : {}),
              ...(tools ? { tools: [] } : {}),
              // Allowed for as long as the session lasts, so a review asks for these too, and can't follow in this session.
              ...(tools && mode === 'write' ? { allowedTools: (params.mcpServers ?? []).map(({ name }) => 'mcp__' + name + '__*') } : {}),
            },
          },
        };
      } else if (method === 'session/set_mode') {
        if (!Object.hasOwn(modes, message.params?.modeId) || productTools.has(message.params.sessionId)) {
          fail(id, -32602);
          continue;
        }
        const { modeId, sessionId } = message.params;
        wantedModes.set(id, { wanted: modeId, sessionId }); // The answer is empty: the adapter names the mode before it.
        message.params.modeId = modes[modeId];
      } else if (method === 'session/prompt' && [...pending.values()].includes(method)) {
        fail(id, -32602);
        continue;
      } else if (method && !['initialize', 'session/prompt', 'session/cancel'].includes(method)) {
        if (id !== undefined) fail(id, -32602);
        continue;
      }
      if (method && id !== undefined) pending.set(id, method);
      child.stdin.write(JSON.stringify(message) + '\n');
    }
  } finally {
    stop();
    await stopped;
  }
}

let setup;
try {
  if (process.argv.length !== 3 || !model) throw -32602;
  // RFC 6750's token, as the router's own key list takes it. Nothing in it can end a header.
  if (!signIn || !/^[\w.~+/-]+=*$/.test(key ?? '')) throw -32000;
  const url = new URL(process.env.KREPIS_ROUTER_URL);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash
      || url.pathname.replace(/\/$/, '').endsWith('/v1')) throw -32000;
  const router = url.href.replace(/\/$/, '');
  setup = { router, version: await discover(router) };
} catch (error) {
  const code = typeof error === 'number' ? error : -32000;
  // A client must be able to distinguish a failed setup from a crashed transport.
  for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
    try {
      const { id } = JSON.parse(line);
      if (id !== undefined) fail(id, code);
    } catch {
      fail(null, -32602);
    }
  }
  process.exitCode = 1;
}
if (setup) await connect(setup.router, setup.version);
