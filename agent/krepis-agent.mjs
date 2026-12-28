#!/usr/bin/env node
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { readFileSync } from 'node:fs';
import { mkdtemp, rename, rm, symlink, writeFile } from 'node:fs/promises';
import { createServer, request as httpRequest } from 'node:http';
import { request as httpsRequest } from 'node:https';
import { homedir, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { json } from 'node:stream/consumers';
import { pipeline } from 'node:stream/promises';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const model = process.argv[2];
const key = process.env.KREPIS_ROUTER_KEY;
// The program's tools can read its variables, so it gets this in place of the router's key. Only the relay takes it.
const pass = randomBytes(24).toString('hex');
const INSTRUCTIONS = 'Before you start, read the instructions of the project in CLAUDE.md or AGENTS.md, if there are any.';
const messages = {
  [-32000]: 'Model sign-in or setup failed',
  [-32003]: 'Model limit reached',
  [-32004]: 'Model is out of credit',
  [-32005]: 'Model is unavailable',
  [-32602]: 'Invalid request',
};
const codes = { 400: -32602, 401: -32000, 402: -32004, 403: -32000, 429: -32003 };

/**
 * A plan pays only for its maker's own program, so each plan has one: the row's `mode` in the router's list names it here.
 *
 * - `path`: what the program may ask the router for, and `work`: what of that is work, whose refusal ends the prompt.
 * - `modes`: the adapter's name for each of ours. Neither limits the program by itself: that is the product's sandbox.
 * - `allows`: whether a request for work names a model that it may.
 * - `errors`: the code for an error that the program did not get over. The rest are the sign-in or the setup.
 */
const plans = {
  'claude-plan': {
    family: 'claude',
    adapter: '@agentclientprotocol/claude-agent-acp',
    version: /^anthropic\/claude-plan\/(claude-[\w.-]+)$/,
    path: /^\/anthropic\/v1\/(?:messages(?:\/count_tokens)?|models)(?:\?|$)/,
    work: /^\/anthropic\/v1\/messages(?:\?|$)/,
    modes: { write: 'auto', review: 'plan' },
    signIn: async () => [process.env.CLAUDE_CODE_OAUTH_TOKEN],
    // A request without tools is a helper of Claude Code's own: its auto mode has another Claude model judge each command.
    allows: (asked, version) => !asked.tools?.length || asked.model === version,
    errors(data) {
      return {
        rate_limit: -32003, billing_error: -32004, overloaded: -32005, server_error: -32005, transport_lost: -32005,
        invalid_request: -32602,
      }[data?.errorKind];
    },
    async environment({ home, address, version }) {
      return {
        CLAUDE_CONFIG_DIR: home, CLAUDE_CODE_TMPDIR: tmpdir(),
        CLAUDE_CODE_OAUTH_TOKEN: process.env.CLAUDE_CODE_OAUTH_TOKEN,
        ANTHROPIC_BASE_URL: address + '/anthropic',
        ANTHROPIC_CUSTOM_HEADERS: 'x-litellm-api-key: ' + pass,
        ANTHROPIC_MODEL: version, CLAUDE_CODE_SUBAGENT_MODEL: version,
        CLAUDE_AGENT_ACP_PROTOCOL: 'v1',
        CLAUDE_CODE_MAX_RETRIES: '2', // For an answer that stops halfway. The relay tries again for the rest.
        // Not DISABLE_TELEMETRY or CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: with either, auto mode has no judge and
        // asks for each command.
        DISABLE_ERROR_REPORTING: '1', DISABLE_AUTOUPDATER: '1',
      };
    },
    async session(params, { version, tools, mode, systemPrompt, maxTurns }) {
      params._meta = {
        claudeCode: {
          options: {
            // None of the project's settings: they can send the sign-in elsewhere, run commands and allow tools.
            // They would bring the project's instructions too, so Claude is told to read those.
            model: version, settingSources: [], persistSession: false,
            // A review asks for each command. Auto mode's judge would let some of them write.
            settings: { useAutoModeDuringPlan: false },
            ...(systemPrompt ? { systemPrompt: tools ? systemPrompt : systemPrompt + '\n\n' + INSTRUCTIONS }
              : tools ? {} : { systemPrompt: { type: 'preset', preset: 'claude_code', append: INSTRUCTIONS } }),
            ...(Number.isInteger(maxTurns) ? { maxTurns } : {}),
            ...(tools ? { tools: [] } : {}),
            // Allowed for as long as the session lasts, so a review asks for these too, and can't follow in this session.
            ...(tools && mode === 'write' ? { allowedTools: (params.mcpServers ?? []).map(({ name }) => 'mcp__' + name + '__*') } : {}),
          },
        },
      };
    },
  },
  'chatgpt-plan': {
    family: 'openai',
    adapter: '@agentclientprotocol/codex-acp',
    version: /^openai\/chatgpt-plan\/([\w.-]+)$/,
    path: /^\/backend-api\/codex\/(?:responses|models)(?:\?|$)/,
    work: /^\/backend-api\/codex\/responses(?:\?|$)/,
    // Codex's own sandbox can't start inside most others. So one never asks, and the other asks for each command and change.
    modes: { write: 'agent-full-access', review: 'external-sandbox' },
    folders: new Set(), // The folders of its sessions.
    toolsMode: 'external-sandbox', // Codex can't be without apply_patch, so it asks here too, and only the product's tools get a yes.
    // The file that `codex login` writes. Codex renews it and must keep the new one, so it stays where it is.
    signIn() {
      const { tokens } = JSON.parse(readFileSync(codexSignIn(), 'utf8'));
      return [tokens?.refresh_token, tokens?.access_token, tokens?.id_token];
    },
    renews: true, // On a 401 Codex renews its sign-in and asks again.
    countsTurns: false, // It has no limit of its own on the requests of a prompt, so the relay counts them.
    allows: (asked, version) => asked.model === version,
    errors(data) {
      const info = data?.codexErrorInfo;
      const status = Object.values(Object(info)).find((value) => value?.httpStatusCode)?.httpStatusCode;
      return {
        usageLimitExceeded: -32003, rateLimitExceeded: -32003, serverOverloaded: -32005, internalServerError: -32005, badRequest: -32602,
        contextWindowExceeded: -32602, cyberPolicy: -32602,
        other: -32005, // One prompt that failed. A sign-in that ended is `unauthorized`.
      }[info] ?? (typeof info === 'object' && info ? codes[status] ?? -32005 : undefined);
    },
    async environment({ home, address, version }) {
      await symlink(codexSignIn(), join(home, 'auth.json'));
      return {
        CODEX_HOME: home, MODEL_PROVIDER: 'krepis', NO_BROWSER: '1', CODEX_ACP_EXTERNAL_SANDBOX: 'true',
        CODEX_CONFIG: JSON.stringify({
          model: version, model_provider: 'krepis',
          model_providers: {
            krepis: {
              name: 'krepis', base_url: address + '/backend-api/codex', wire_api: 'responses', requires_openai_auth: true,
              http_headers: { 'x-litellm-api-key': pass },
              request_max_retries: 0, // The relay tries again.
            },
          },
          features: { apps: false, plugins: false },
          analytics: { enabled: false }, check_for_update_on_startup: false,
        }),
      };
    },
    async session(params, { home, tools, systemPrompt }) {
      // Codex reads this file for each session, so all sessions of one process have the same tools.
      if ((this.tools ??= tools) !== tools) throw -32602;
      this.folders.add(resolve(params.cwd));
      // The adapter trusts a project that no file speaks of, and then its .codex may run commands and allow tools.
      // Off is all that reads, runs or spends beside the product's tools. What stays can only talk, or ask for a yes.
      const settings = tools ? ['web_search = "disabled"', '[features]', 'shell_tool = false', 'image_generation = false', 'view_image = false', 'goals = false', 'sleep_tool = false', '[agents]', 'enabled = false', '[skills]', 'include_instructions = false'] : [];
      for (const folder of this.folders) settings.push('[projects.' + JSON.stringify(folder) + ']', 'trust_level = "untrusted"');
      // In one step: Codex may be reading it for another session.
      const next = join(home, randomBytes(8).toString('hex'));
      await writeFile(next, settings.join('\n') + '\n');
      await rename(next, join(home, 'config.toml'));
      params._meta = { codex: { ephemeral: true } };
      if (systemPrompt) params.systemPrompt = { mode: 'append', content: [{ type: 'text', text: systemPrompt }] };
    },
  },
};
const codexSignIn = () => resolve(process.env.CODEX_HOME || join(homedir(), '.codex'), 'auth.json');
let plan = plans['claude-plan']; // Until the router's list says which.
const secrets = new Set([key && 'sk-' + key, key, pass]);
const pending = new Map();
const wantedModes = new Map();
const productTools = new Map(); // The mode of each session that has only the product's own tools.
const turnLimits = new Map(); // By session, where the program does not keep the limit itself.
let running = {}; // The prompt that runs, of which there is one at a time.
const reportedModes = new Map(); // By session: the mode that the adapter named last.

/** One line for each failure. A body never goes in: it can quote the sign-in or the request. */
function note(step, facts) {
  process.stderr.write(JSON.stringify({ program: 'krepis-agent', step, model, ...facts }) + '\n');
}

function send(message) {
  // Child diagnostics and upstream error bodies can contain credentials. This program or another may have renewed the sign-in.
  try {
    if (plan.renews) plan.signIn().forEach((secret) => secrets.add(secret));
  } catch {
    // Being written at this moment: nobody can read it whole now.
  }
  const wire = JSON.stringify(message, (_name, value) => {
    if (typeof value !== 'string') return value;
    for (const secret of secrets) {
      if (secret) value = value.replaceAll(secret, '[redacted]');
    }
    return value;
  });
  process.stdout.write(wire + '\n');
}

const workedBy = () => ({ workedBy: [{ model: model ?? '', family: plan.family }] });

function fail(id, code, resetsAt) {
  note('failed', { code, meaning: messages[code] });
  send({
    jsonrpc: '2.0', id,
    error: {
      code, message: messages[code],
      data: { ...(resetsAt ? { resetsAt } : {}), _meta: workedBy() },
    },
  });
}

/** When a limit ends. Anthropic says it in a header, and OpenAI in the answer. */
async function resetTime(answer) {
  const { headers } = answer;
  const said = await json(answer).then((body) => body?.error?.resets_at, () => undefined);
  const reset = headers['anthropic-ratelimit-unified-reset'] ?? headers['anthropic-ratelimit-requests-reset'] ?? said;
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

async function read(router, path) {
  const headers = { authorization: 'Bearer sk-' + key };
  try {
    const response = await patiently(() => fetch(router + path, {
      headers, redirect: 'error', signal: AbortSignal.timeout(5000),
    }));
    // The table of codes is for a model's answers. A router without this list is a wrong address.
    if (!response.ok) throw codes[response.status] ?? (isDown(response.status) ? -32005 : -32000);
    return { rows: (await response.json()).data, usage: response.headers.get('krepis-plan-usage') };
  } catch (error) {
    throw typeof error === 'number' ? error : error instanceof SyntaxError ? -32000 : -32005;
  }
}

/** Whether new work may start on the plan now. A router without a line for its plans says nothing. */
async function mayStart(router) {
  const { usage } = await read(router, '/v1/models');
  if (usage === null) return; // No such header.
  const { open, resets_at: resetsAt } = JSON.parse(usage)?.[plan.mode] ?? {};
  if (open !== true) throw { code: open === false ? -32003 : -32005, resetsAt: resetsAt && new Date(resetsAt).toISOString() };
}

async function discover(router) {
  const { rows: listed } = await read(router, '/v1/models');
  const { mode } = listed?.find((row) => row.id === model) ?? {};
  if (!Object.hasOwn(plans, mode)) throw -32602;
  plan = plans[mode];
  plan.mode = mode;
  const { rows: info } = await read(router, '/v1/model/info');
  const versions = new Set(info?.filter((row) => row.model_name === model)
    .map((row) => row.litellm_params?.model));
  const [entry] = versions;
  const version = plan.version.exec(entry ?? '')?.[1];
  if (versions.size !== 1 || !version) throw -32000;
  return version;
}

/** Has no time limit: a long request can take minutes to its first word. The program has one and then hangs up. */
function forward(target, headers, method, body, signal) {
  return new Promise((resolve, reject) => {
    const request = (target.protocol === 'https:' ? httpsRequest : httpRequest)(
      target, { headers, method, signal }, resolve,
    );
    request.once('error', reject);
    request.end(body);
  });
}

// Observe the router's status before the program can wait or retry on its own.
// Forward the program's original request to the fixed router, including its native sign-in.
function relay(router, version, terminal, cancel) {
  return createServer(async (incoming, outgoing) => {
    const path = incoming.url;
    if (incoming.headers['x-litellm-api-key'] !== pass || !plan.path.test(path)) {
      outgoing.writeHead(403).end();
      return;
    }
    const target = new URL(router + path);
    const headers = { ...incoming.headers, host: target.host, 'x-litellm-api-key': 'sk-' + key };
    const prompt = [...pending].find(([, method]) => method === 'session/prompt')?.[0];
    const work = incoming.method === 'POST' && plan.work.test(path);
    // The program hangs up when a prompt is cancelled. Then nothing has failed.
    const hungUp = new AbortController();
    outgoing.once('close', () => { if (!outgoing.writableEnded) hungUp.abort(); });
    const { signal } = hungUp;
    try {
      const chunks = [];
      for await (const chunk of incoming) chunks.push(chunk);
      const body = Buffer.concat(chunks);
      if (work) {
        const asked = JSON.parse(body);
        // Work is done by the one model that was asked for.
        if (!plan.allows(asked, version)) {
          note('another model', { asked: asked.model }); // A subagent. Only its own request fails.
          const error = { type: 'invalid_request_error', message: 'Only the model ' + version + ' is served here' };
          outgoing.writeHead(400, { 'content-type': 'application/json' }).end(JSON.stringify({ type: 'error', error }));
          return;
        }
        if (running.turns >= running.limit) {
          running.overLimit = true;
          cancel(running.sessionId); // The program hangs up.
          return;
        }
      }
      const once = () => forward(target, headers, incoming.method, body, signal);
      const answer = await (work ? patiently(once, signal) : once());
      const code = codes[answer.statusCode] ?? (isDown(answer.statusCode) ? -32005 : undefined);
      if (work && code) note('refused', { status: answer.statusCode });
      if (work && code && prompt !== undefined && !(plan.renews && code === -32000)) {
        const resetsAt = code === -32003 ? await resetTime(answer) : undefined;
        answer.destroy();
        outgoing.writeHead(answer.statusCode).end();
        terminal(prompt, code, resetsAt);
        return;
      }
      if (work && !code) running.turns++;
      outgoing.writeHead(answer.statusCode, answer.headers);
      answer.once('error', () => { if (!signal.aborted) note('answer lost', {}); }); // The program asks again.
      await pipeline(answer, outgoing);
    } catch {
      // An answer that has begun and stops is the program's to ask for again.
      if (signal.aborted || outgoing.headersSent) return;
      outgoing.destroy();
      if (work && prompt !== undefined) terminal(prompt, -32005);
    }
  });
}

function publicModes(payload) {
  const { modes } = plan;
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
  let input;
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
  }, (sessionId) => child.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'session/cancel', params: { sessionId } }) + '\n'));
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
      input?.close(); // Ends the loop over it below.
      process.stdin.destroy();
    })();
  }
  try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const adapter = fileURLToPath(import.meta.resolve(plan.adapter + '/package.json'));
    const noProxy = [process.env.NO_PROXY || process.env.no_proxy, '127.0.0.1'].filter(Boolean).join(',');
    child = spawn(process.execPath, [join(adapter, '..', 'dist', 'index.js')], {
      detached: true,
      stdio: ['pipe', 'pipe', 'ignore'],
      env: {
        // The product's own variables: its tools need them. None of those that steer the program get
        // through, but for the address where Codex renews its sign-in: the tests set it.
        ...Object.fromEntries(Object.entries(process.env).filter(([name]) => !/^(KREPIS_|ANTHROPIC_|CLAUDE|CODEX_(?!REFRESH_TOKEN_URL_OVERRIDE$)|OPENAI_|DISABLE_TELEMETRY$)/.test(name))),
        // A proxy of the product's is not for the way to the relay, which is on this machine.
        NO_PROXY: noProxy, no_proxy: noProxy,
        ...await plan.environment({ home, version, address: 'http://127.0.0.1:' + server.address().port }),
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
        // Claude Code keeps the limit itself, and its adapter makes an error of it.
        if (message.error?.message?.includes('Reached maximum number of turns')) {
          delete message.error;
          message.result = { stopReason: 'max_turn_requests' };
        }
        if (message.error) {
          const code = message.error.code;
          const reset = Date.parse(message.error.data?.resetsAt);
          fail(message.id, Object.hasOwn(messages, code) ? code : code === -32600 ? -32602
            : plan.errors(message.error.data) ?? -32000,
            Number.isFinite(reset) ? new Date(reset).toISOString() : undefined);
          return;
        }
        if (method === 'session/prompt' && running.strayed) {
          note('used a tool that is not the product\'s', {});
          fail(message.id, -32005);
          return;
        }
        if (message.result) {
          const { wanted, sessionId, tools, turns } = wantedModes.get(message.id) ?? {};
          wantedModes.delete(message.id);
          if (wanted && (message.result.modes?.currentModeId ?? reportedModes.get(sessionId)) !== wanted) {
            // The adapter goes on in another mode when it can't set this one: one that writes, or one that asks for
            // each command, as with a model that has no auto mode.
            note('mode not set', { wanted });
            fail(message.id, -32000);
            return;
          }
          if (tools) productTools.set(message.result.sessionId, tools);
          if (turns !== undefined) turnLimits.set(message.result.sessionId, turns);
          publicModes(message.result);
          if (tools && message.result.modes) message.result.modes.currentModeId = tools;
          if (method === 'session/prompt') {
            if (running.overLimit) message.result.stopReason = 'max_turn_requests';
            message.result._meta = workedBy();
            if (message.result.usage) delete message.result.usage.cost;
          }
        }
      }
      const toolsFor = message.method === 'session/request_permission' && plan.toolsMode && productTools.get(message.params.sessionId);
      if (toolsFor) {
        // The product's tools need no question to write, and the client's answer in a review. Any other is refused, which ends the prompt.
        const own = message.params._meta?.is_mcp_tool_approval === true;
        if (!own) running.strayed = true;
        if (!own || toolsFor === 'write') {
          const { optionId } = message.params.options.find(({ kind }) => kind === (own ? 'allow_once' : 'reject_once'));
          child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: message.id, result: { outcome: { outcome: 'selected', optionId } } }) + '\n');
          return;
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
    const start = async (message) => {
      const { id, params } = message;
      const meta = params?._meta?.krepis;
      if (!params || typeof (meta?.systemPrompt ?? '') !== 'string' || (meta?.mode !== undefined && !Object.hasOwn(plan.modes, meta.mode))) {
        fail(id, -32602);
        return;
      }
      const tools = meta?.externalTools === true || params._meta?.claudeCode?.options?.tools?.length === 0;
      const mode = meta?.mode ?? 'write';
      const { systemPrompt, maxTurns } = meta ?? {};
      try {
        await mayStart(router);
        await plan.session(params, { home, version, tools, mode, systemPrompt, maxTurns });
      } catch (error) {
        fail(id, typeof error === 'number' ? error : error.code < 0 ? error.code : -32000, error.resetsAt);
        return;
      }
      const only = tools ? plan.toolsMode : undefined;
      params.configOptions = [{ configId: 'mode', value: only ?? plan.modes[mode] }];
      wantedModes.set(id, {
        wanted: only ?? (!tools || mode === 'review' ? plan.modes[mode] : undefined), tools: tools && mode,
        turns: plan.countsTurns === false && Number.isInteger(maxTurns) ? maxTurns : undefined,
      });
      pass(message);
    };
    const pass = (message) => {
      if (stopping) return;
      if (message.method && message.id !== undefined) pending.set(message.id, message.method);
      child.stdin.write(JSON.stringify(message) + '\n');
    };
    let starting = Promise.resolve();
    // Not before: a line that comes while nothing reads the lines is lost.
    input = createInterface({ input: process.stdin, crlfDelay: Infinity });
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
        // One after another, for they share a file of settings. The loop goes on: a cancellation can't wait for this.
        starting = starting.then(() => start(message));
        continue;
      } else if (method === 'session/set_mode') {
        if (!Object.hasOwn(plan.modes, message.params?.modeId) || productTools.has(message.params.sessionId)) {
          fail(id, -32602);
          continue;
        }
        const { modeId, sessionId } = message.params;
        message.params.modeId = plan.modes[modeId];
        wantedModes.set(id, { wanted: message.params.modeId, sessionId }); // The answer is empty: the adapter names the mode before it.
      } else if (method === 'session/prompt' && [...pending.values()].includes(method)) {
        fail(id, -32602);
        continue;
      } else if (method && !['initialize', 'session/prompt', 'session/cancel'].includes(method)) {
        if (id !== undefined) fail(id, -32602);
        continue;
      }
      if (method === 'session/prompt') {
        // What a prompt used and how it ended is kept for one, so another waits for its end.
        if ([...pending.values()].includes(method)) {
          fail(id, -32602);
          continue;
        }
        const { sessionId } = message.params ?? {};
        running = { sessionId, turns: 0, limit: turnLimits.get(sessionId) };
      }
      pass(message);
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
  if (!/^[\w.~+/-]+=*$/.test(key ?? '')) throw -32000;
  const url = new URL(process.env.KREPIS_ROUTER_URL);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash
      || url.pathname.replace(/\/$/, '').endsWith('/v1')) throw -32000;
  const router = url.href.replace(/\/$/, '');
  const version = await discover(router);
  const signIn = await plan.signIn();
  if (!signIn[0]) throw -32000;
  signIn.forEach((secret) => secrets.add(secret));
  setup = { router, version };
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
