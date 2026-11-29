#!/usr/bin/env node
import { spawnSync, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const args = process.argv.slice(2);
const usage = 'Usage: nexus-mcp [setup <chatgpt|claude> [--no-open] | link | unlink | login | install-browser]';

if (args.includes('--help') || args.includes('-h')) {
  console.log(`${usage}\nsetup opens the web instructions for the hosted preview.\nThe desktop commands require Python 3.10+ and Chrome, Edge, or Playwright Chromium.`);
  process.exit(0);
}

if (args[0] === 'setup') {
  const platform = args[1];
  const noOpen = args[2] === '--no-open';
  if (args.length !== (noOpen ? 3 : 2) || !['chatgpt', 'claude'].includes(platform)) {
    console.error(usage);
    process.exit(1);
  }

  const isChatGPT = platform === 'chatgpt';
  const page = isChatGPT ? 'https://chatgpt.com/plugins' : 'https://claude.ai/';
  console.log([
    'Union Nexus Preview — private hosted read-only connector.',
    'First, run: npx nexus-assignments-mcp@latest link',
    'Complete account authorization, consent, and Union sign-in with MFA in the browser windows.',
    'To remove the hosted Nexus credential later, run: npx nexus-assignments-mcp@latest unlink',
    `Open ${page}`,
    isChatGPT
      ? 'In ChatGPT, go to Plugins → Add (+) → Add custom MCP server.'
      : 'In Claude, open Connectors from Plugins or Customize → Connectors, then add a custom web connector.',
    'Name: Union Nexus Preview',
    'Server URL: https://union-nexus-mcp.vercel.app/mcp',
    isChatGPT
      ? 'Authentication: OAuth. Create as a plugin, then install it.'
      : 'Authentication: Sign in now (OAuth). Use Claude’s published OAuth identity.',
    'Select Connect and authorize the connector with the same hosted account.',
  ].join('\n'));

  if (!noOpen) openSetupPage(page);
} else {
  startDesktop();
}

function openSetupPage(page) {
  const options = { stdio: 'ignore', timeout: 3000, windowsHide: true };
  if (process.platform === 'darwin') {
    spawnSync('open', [page], options);
  } else if (process.platform === 'win32') {
    spawnSync('rundll32.exe', ['url.dll,FileProtocolHandler', page], options);
  } else if (process.env.DISPLAY || process.env.WAYLAND_DISPLAY) {
    spawnSync('xdg-open', [page], options);
  }
}

function startDesktop() {
  if (args.length > 1 || (args.length === 1 && !['link', 'unlink', 'login', 'install-browser'].includes(args[0]))) {
    console.error(usage);
    process.exit(1);
  }

  const fingerprint = createHash('sha256')
    .update(readFileSync(join(root, 'requirements.txt')))
    .update(readFileSync(join(root, 'requirements-login.txt')))
    .digest('hex').slice(0, 16);
  const cache = join(homedir(), '.cache', 'nexus-mcp', fingerprint);
  const python = join(cache, process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
  const ready = join(cache, '.ready');

  if (!existsSync(ready) || !existsSync(python)) {
    const systemPython = ['python3', 'python'].find(candidate => {
      const result = spawnSync(candidate, ['-c', 'import sys; sys.exit(sys.version_info < (3, 10))'], { stdio: 'ignore' });
      return !result.error && result.status === 0;
    });
    if (!systemPython) {
      console.error('Install Python 3.10 or newer, then run nexus-mcp again.');
      process.exit(1);
    }
    mkdirSync(cache, { recursive: true, mode: 0o700 });
    run(systemPython, ['-m', 'venv', cache]);
    run(python, ['-m', 'pip', 'install', '-r', join(root, 'requirements-login.txt')]);
    writeFileSync(ready, '', { mode: 0o600 });
  }

  const pythonArgs = args[0] === 'install-browser'
    ? ['-m', 'playwright', 'install', 'chromium']
    : args[0] && ['link', 'unlink', 'login'].includes(args[0])
      ? [join(root, 'nexus_login.py'), args[0]]
      : [join(root, 'server.py')];
  const child = spawn(python, pythonArgs, { stdio: 'inherit' });
  child.on('error', () => { console.error('Could not start Nexus MCP.'); process.exit(1); });
  for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => child.kill(signal));
  child.on('exit', code => { process.exitCode = code ?? 1; });
}

function run(command, commandArgs) {
  const result = spawnSync(command, commandArgs, { stdio: ['inherit', 2, 2] });
  if (result.error || result.status !== 0) {
    console.error('Nexus setup failed. Check Python 3.10+ and package-download access.');
    process.exit(1);
  }
}
