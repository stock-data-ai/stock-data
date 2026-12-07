// scripts/local/realign-after-squash.sh：每月壓縮歷史後，手動開發的 clone 只在不會弄丟東西時才自動對齊。
// 用暫存 repo 模擬 squash-history workflow（commit-tree＋force push，訊息帶「壓縮前 tip」）。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

const SCRIPT = resolve('scripts/local/realign-after-squash.sh');
const ENV = {
  ...process.env,
  GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@example.invalid',
  GIT_COMMITTER_NAME: 't', GIT_COMMITTER_EMAIL: 't@example.invalid',
  GIT_CONFIG_GLOBAL: '/dev/null', GIT_CONFIG_NOSYSTEM: '1',
};
const git = (cwd, ...args) => execFileSync('git', args, { cwd, env: ENV, encoding: 'utf8' }).trim();
const commit = (cwd, file, content, msg) => {
  writeFileSync(join(cwd, file), content);
  git(cwd, 'add', file);
  git(cwd, 'commit', '-qm', msg);
};
const run = (cwd) => spawnSync('sh', [SCRIPT, cwd], { env: ENV, encoding: 'utf8' });

// 回傳 { local, remote, squash }：local 是壓縮前 clone 的 main，squash() 在遠端做一次壓縮
function setup(t) {
  const root = mkdtempSync(join(tmpdir(), 'realign-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const remote = join(root, 'remote.git');
  const seed = join(root, 'seed');
  const local = join(root, 'local');
  git(root, 'init', '-q', '--bare', '-b', 'main', remote);
  git(root, 'init', '-q', '-b', 'main', seed);
  commit(seed, 'a.txt', '1', 'a');
  git(seed, 'remote', 'add', 'origin', remote);
  git(seed, 'push', '-q', 'origin', 'main');
  git(root, 'clone', '-q', remote, local);
  commit(seed, 'b.txt', '2', 'b');
  git(seed, 'push', '-q', 'origin', 'main');
  git(local, 'pull', '-q', 'origin', 'main');
  const squash = () => {
    const old = git(seed, 'rev-parse', 'HEAD');
    const tree = git(seed, 'rev-parse', 'HEAD^{tree}');
    const c = git(seed, 'commit-tree', tree, '-m', `chore: 壓縮 git 歷史為單一 commit 2026-12-07（壓縮前 tip ${old}）`);
    git(seed, 'reset', '-q', '--hard', c);
    git(seed, 'push', '-q', '--force', 'origin', 'main');
    return c;
  };
  return { local, seed, squash };
}

test('沒有壓縮過：不動', (t) => {
  const { local } = setup(t);
  const before = git(local, 'rev-parse', 'HEAD');
  assert.equal(run(local).status, 0);
  assert.equal(git(local, 'rev-parse', 'HEAD'), before);
});

test('壓縮後、本機都推過：備份後對齊', (t) => {
  const { local, squash } = setup(t);
  const before = git(local, 'rev-parse', 'HEAD');
  const c = squash();
  const r = run(local);
  assert.equal(r.status, 10, r.stdout + r.stderr);
  assert.equal(git(local, 'rev-parse', 'HEAD'), c);
  const backups = git(local, 'for-each-ref', '--format=%(refname:short) %(objectname)', 'refs/heads/backup/');
  assert.match(backups, new RegExp(`^backup/pre-squash-\\d{8} ${before}$`));
});

test('壓縮後、有改到一半：不動', (t) => {
  const { local, squash } = setup(t);
  const before = git(local, 'rev-parse', 'HEAD');
  squash();
  writeFileSync(join(local, 'a.txt'), 'dirty');
  const r = run(local);
  assert.equal(r.status, 11);
  assert.equal(git(local, 'rev-parse', 'HEAD'), before);
  assert.equal(git(local, 'for-each-ref', 'refs/heads/backup/'), '');
});

test('壓縮後、有沒推上去的 commit：不動', (t) => {
  const { local, squash } = setup(t);
  squash();
  commit(local, 'c.txt', 'local only', 'c');
  const before = git(local, 'rev-parse', 'HEAD');
  const r = run(local);
  assert.equal(r.status, 11);
  assert.match(r.stdout, /c\.txt/);
  assert.equal(git(local, 'rev-parse', 'HEAD'), before);
});

test('壓縮後、沒推上去的是中文檔名：不動', (t) => {
  const { local, squash } = setup(t);
  squash();
  commit(local, '月營收.txt', 'local only', 'c');
  const before = git(local, 'rev-parse', 'HEAD');
  const r = run(local);
  assert.equal(r.status, 11);
  assert.match(r.stdout, /月營收\.txt/);
  assert.equal(git(local, 'rev-parse', 'HEAD'), before);
});

test('壓縮後、本機 commit 的內容已另外推上新歷史：備份後對齊', (t) => {
  const { local, seed, squash } = setup(t);
  squash();
  commit(local, 'c.txt', 'same', 'c');
  commit(seed, 'c.txt', 'same', 'c again on new history');
  git(seed, 'push', '-q', 'origin', 'main');
  const r = run(local);
  assert.equal(r.status, 10, r.stdout + r.stderr);
  assert.equal(git(local, 'rev-parse', 'HEAD'), git(seed, 'rev-parse', 'HEAD'));
});

test('壓縮後、有會被蓋掉的未追蹤檔：不動', (t) => {
  const { local, seed, squash } = setup(t);
  squash();
  commit(seed, 'n.txt', 'remote', 'n');
  git(seed, 'push', '-q', 'origin', 'main');
  writeFileSync(join(local, 'n.txt'), 'mine');
  const before = git(local, 'rev-parse', 'HEAD');
  const r = run(local);
  assert.equal(r.status, 11);
  assert.match(r.stdout, /n\.txt/);
  assert.equal(git(local, 'rev-parse', 'HEAD'), before);
});

test('不在 main（排程的 detached clone）：不動', (t) => {
  const { local, squash } = setup(t);
  git(local, 'checkout', '-q', '--detach');
  const before = git(local, 'rev-parse', 'HEAD');
  squash();
  assert.equal(run(local).status, 0);
  assert.equal(git(local, 'rev-parse', 'HEAD'), before);
});
