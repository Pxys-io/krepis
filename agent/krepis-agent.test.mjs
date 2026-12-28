import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { createInterface } from 'node:readline';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';

const model = 'example-plan';
const version = 'claude-opus-4-6';
const key = 'invented-router-key';
const signIn = 'sk-ant-oat01-invented-sign-in';
const usage = { input_tokens: 12, output_tokens: 4, cache_creation_input_tokens: 0, cache_read_input_tokens: 0 };
const reply = { type: 'message', id: 'msg_example', role: 'assistant', model: version, content: [], usage };
const events = [
  { type: 'message_start', message: reply },
  { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
  { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: 'Hello from the fake router' } },
  { type: 'content_block_stop', index: 0 },
  { type: 'message_delta', delta: { stop_reason: 'end_turn', stop_sequence: null }, usage },
  { type: 'message_stop' },
];

async function fixture(t, status = 200) {
  const requests = [];
  const server = createServer(async (request, response) => {
    const json = (data) => response.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify(data));
    if (request.url === '/v1/models') return json({ data: [{ id: model, mode: 'claude-plan' }] });
    if (request.url === '/v1/model/info') {
      return json({ data: [{ model_name: model, litellm_params: { model: 'anthropic/claude-plan/' + version } }] });
    }
    if (request.url?.startsWith('/anthropic/v1/messages')) {
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks));
      requests.push({ path: request.url, headers: request.headers, body });
      if (status !== 200) {
        response.writeHead(status, { 'content-type': 'application/json', 'retry-after': '60' });
        response.end(JSON.stringify({ type: 'error', error: { type: 'api_error', message: signIn + ' ' + key } }));
      } else if (body.stream) {
        response.writeHead(200, { 'content-type': 'text/event-stream' });
        response.end(events.map((event) => 'event: ' + event.type + '\ndata: ' + JSON.stringify(event) + '\n\n').join(''));
      } else {
        json({ ...reply, content: [{ type: 'text', text: 'Hello from the fake router' }], stop_reason: 'end_turn' });
      }
      return;
    }
    response.writeHead(404).end();
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.close(); server.closeAllConnections(); });
  const child = spawn(process.execPath, ['krepis-agent.mjs', model], {
    env: {
      PATH: process.env.PATH, TMPDIR: process.env.TMPDIR,
      KREPIS_ROUTER_URL: 'http://127.0.0.1:' + server.address().port,
      KREPIS_ROUTER_KEY: key, CLAUDE_CODE_OAUTH_TOKEN: signIn,
      ANTHROPIC_API_KEY: 'unwanted-key', ANTHROPIC_AUTH_TOKEN: 'unwanted-token',
    },
  });
  const closed = once(child, 'close');
  const seen = [];
  let stderr = '';
  child.stderr.on('data', (part) => { stderr += part; });
  const output = createInterface({ input: child.stdout });
  const lines = output[Symbol.asyncIterator]();
  let next = 0;
  async function call(method, params) {
    const id = ++next;
    child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
    const timeout = setTimeout(() => child.kill(), 8000);
    try {
      for (;;) {
        const line = await lines.next();
        assert.ok(!line.done, 'Connector ended while waiting for ' + method + ': ' + stderr);
        seen.push(line.value);
        const message = JSON.parse(line.value);
        if (!message.method && message.id === id) return message;
      }
    } finally {
      clearTimeout(timeout);
    }
  }
  t.after(async () => {
    child.stdin.end();
    await closed;
    assert.doesNotMatch(seen.join('\n') + stderr, new RegExp(key + '|' + signIn + '|unwanted-'));
  });
  const hello = await call('initialize', { protocolVersion: 1, clientCapabilities: {} });
  assert.equal(hello.result?.agentCapabilities?.mcpCapabilities?.http, true, JSON.stringify(hello));
  const session = await call('session/new', {
    cwd: process.cwd(), mcpServers: [], _meta: { krepis: { mode: 'write', externalTools: true } },
  });
  assert.ok(session.result?.sessionId, JSON.stringify(session));
  const sessionId = session.result.sessionId;
  const prompt = () => call('session/prompt', { sessionId, prompt: [{ type: 'text', text: 'Say hello' }] });
  return { child, closed, call, prompt, seen, requests, session };
}

test('runs the pinned adapter with both modes, a fixed model and only caller tools', async (t) => {
  const { child, closed, call, prompt, seen, requests, session } = await fixture(t);
  const sessionId = session.result.sessionId;
  assert.equal(session.result.modes?.currentModeId, 'write');
  assert.ok((await call('session/set_mode', { sessionId, modeId: 'review' })).result);
  assert.ok((await call('session/set_mode', { sessionId, modeId: 'write' })).result);
  const answer = await prompt();
  assert.equal(answer.result?.stopReason, 'end_turn', JSON.stringify(answer));
  assert.equal(answer.result.usage.totalTokens, 16);
  assert.deepEqual(answer.result._meta.workedBy, [{ model, family: 'claude' }]);
  assert.doesNotMatch(seen.join('\n'), /"cost"/);
  assert.match(seen.join('\n'), /Hello from the fake router/);
  assert.ok(requests.length > 0);
  for (const request of requests) {
    assert.match(request.path, /^\/anthropic\/v1\/messages/);
    assert.equal(request.body.model, version);
    assert.deepEqual(request.body.tools ?? [], []);
    assert.equal(request.headers.authorization, 'Bearer ' + signIn);
    assert.equal(request.headers['x-litellm-api-key'], 'sk-' + key);
    assert.match(request.headers['user-agent'], /^claude-cli\//);
  }
  const group = execFileSync('ps', ['-ax', '-o', 'ppid=,pgid='], { encoding: 'utf8' })
    .split('\n').map((line) => line.trim().split(/\s+/).map(Number))
    .find(([parent]) => parent === child.pid)?.[1];
  assert.ok(group);
  const live = () => execFileSync('ps', ['-ax', '-o', 'pgid=,stat='], { encoding: 'utf8' })
    .split('\n').map((line) => line.trim().split(/\s+/))
    .filter(([pgid, state]) => Number(pgid) === group && !state.startsWith('Z'));
  assert.ok(live().length > 0, 'the adapter group is running before EOF');
  child.stdin.end();
  assert.deepEqual(await closed, [0, null]);
  // Linux can retain exited children as zombies until its container init reaps them.
  for (let attempt = 0; live().length && attempt < 20; attempt++) await delay(25);
  assert.deepEqual(live(), [], 'no process in the adapter group survives EOF');
});

for (const [status, code, attempts] of [[429, -32003, 1], [401, -32000, 1], [503, -32005, 2]]) {
  test('maps HTTP ' + status + ' to ACP ' + code + ' without switching models', async (t) => {
    const { prompt, requests } = await fixture(t, status);
    const answer = await prompt();
    assert.equal(answer.error?.code, code, JSON.stringify(answer));
    assert.deepEqual(answer.error.data._meta.workedBy, [{ model, family: 'claude' }]);
    if (status === 429) assert.ok(Date.parse(answer.error.data.resetsAt) > Date.now());
    assert.equal(requests.length, attempts);
    assert.ok(requests.every(({ body }) => body.model === version));
  });
}
