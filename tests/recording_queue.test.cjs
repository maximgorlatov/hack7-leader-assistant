const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const recorder = readFileSync(join(__dirname, '../assistant/static/record.js'), 'utf8');
const context = vm.createContext({ document: { getElementById: () => null } });
vm.runInContext(recorder, context);

test('resume at the acknowledged part, even if the server response was lost', async () => {
  const session = {
    id: 'meeting', details: { title: 'Forecast' }, count: 2, endedAt: '2026-11-26T17:00:00Z',
  };
  const parts = ['first', 'second'];
  const accepted = [];
  let uploadInterrupted = true;
  let finishInterrupted = true;
  let forgotten = false;
  const queue = {
    part: (id, index) => {
      assert.equal(id, session.id);
      return parts[index];
    },
    forget: id => {
      assert.equal(id, session.id);
      forgotten = true;
    },
  };
  const api = (path, method, data) => {
    if (path === '/meeting') {
      assert.equal(data, session.details);
      return { status: finishInterrupted ? 'uploading' : 'ready', received: accepted.length };
    }
    if (path.startsWith('/meeting/parts/')) {
      assert.equal(path, `/meeting/parts/${accepted.length}`);
      accepted.push(data);
      if (uploadInterrupted) {
        uploadInterrupted = false;
        throw new TypeError('Network disconnected');
      }
      return;
    }
    assert.equal(path, '/meeting/finish');
    assert.equal(method, 'POST');
    assert.equal(data.count, 2);
    assert.equal(data.ended_at, session.endedAt);
    if (finishInterrupted) {
      finishInterrupted = false;
      throw new TypeError('Response lost');
    }
  };

  await assert.rejects(context.syncRecording(queue, api, session), /Network disconnected/);
  assert.deepEqual(accepted, ['first']);
  assert.equal(forgotten, false);
  await assert.rejects(context.syncRecording(queue, api, session), /Response lost/);
  assert.deepEqual(accepted, parts);
  assert.equal(forgotten, false);
  assert.equal(await context.syncRecording(queue, api, session), true);
  assert.deepEqual(accepted, parts);
  assert.equal(forgotten, true);
});
