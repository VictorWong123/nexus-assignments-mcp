import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const launcher = fileURLToPath(new URL('./bin/nexus-mcp.js', import.meta.url));

function setup(...args) {
  return spawnSync(process.execPath, [launcher, 'setup', ...args], {
    encoding: 'utf8',
    env: { PATH: '' },
  });
}

for (const [platform, instructions] of [
  ['chatgpt', /Add custom MCP server/],
  ['claude', /add a custom web connector/],
]) {
  test(`prints ${platform} setup with no Python or browser on PATH`, () => {
    const result = setup(platform, '--no-open');
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /private hosted read-only connector/);
    assert.match(result.stdout, /npx nexus-assignments-mcp@latest link/);
    assert.match(result.stdout, /npx nexus-assignments-mcp@latest unlink/);
    assert.match(result.stdout, /https:\/\/union-nexus-mcp\.vercel\.app\/mcp/);
    assert.match(result.stdout, instructions);
    assert.match(result.stdout, /OAuth/);
  });
}

test('rejects incomplete or invalid setup arguments', () => {
  for (const args of [[], ['local'], ['chatgpt', '--unknown'], ['claude', '--no-open', 'extra']]) {
    const result = setup(...args);
    assert.equal(result.status, 1);
    assert.match(result.stderr, /setup <chatgpt\|claude>/);
  }
});

test('advertises hosted link and unlink commands', () => {
  const result = spawnSync(process.execPath, [launcher, '--help'], {
    encoding: 'utf8',
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /link \| unlink/);
});
