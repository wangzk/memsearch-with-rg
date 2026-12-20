import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const REPO = dirname(dirname(fileURLToPath(import.meta.url)))
const SCRIPT = join(REPO, 'scripts', 'recall.py')
const PYTHON = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3')

function writeMemory(path, body) {
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, body, 'utf8')
}

test('recall.py searches cwd recursively and the parent memory directory without a vector DB', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'memsearch-recall-test-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const cwd = join(root, 'project')

  writeMemory(
    join(root, '.memsearch', 'memory', 'parent.md'),
    '# Parent\n\n## Note\n- parent-token recall context\n',
  )
  writeMemory(
    join(cwd, '.memsearch', 'memory', 'root.md'),
    '# Root\n\n## Note\n- root-token recall context\n',
  )
  writeMemory(
    join(cwd, 'memory', 'extra.md'),
    '# Extra\n- extra-token recall context\n',
  )
  writeMemory(
    join(cwd, 'nested', 'subproject', '.memsearch', 'memory', 'deep.md'),
    '# Deep\n\n## Note\n- deep-token recall context\n',
  )

  const result = spawnSync(
    PYTHON,
    [SCRIPT, '--query', 'token', '--cwd', cwd, '--no-vector', '--text-top-k', '20', '--format', 'json'],
    { encoding: 'utf8', timeout: 30000 },
  )
  assert.equal(result.status, 0, result.stderr)
  const payload = JSON.parse(result.stdout)
  assert.equal(payload.channels.vector.status, 'disabled')
  assert.equal(payload.channels.text.status, 'ok')
  const sources = new Set(payload.results.map((item) => item.source))
  assert.equal(sources.size, 4)
  assert.ok([...sources].some((source) => source.includes(`${join('nested', 'subproject', '.memsearch', 'memory')}`)))
  assert.ok([...sources].some((source) => source.endsWith(join('memory', 'extra.md'))))
  assert.ok([...sources].some((source) => source.includes(`${join('.memsearch', 'memory', 'parent.md')}`)))
  for (const item of payload.results) {
    assert.deepEqual(item.retrieval, ['text'])
  }
})

test('recall.py keeps text results when the vector channel fails', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'memsearch-recall-fallback-test-'))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  writeMemory(
    join(root, '.memsearch', 'memory', 'note.md'),
    '# Note\n\n## Important\n- fallback-token stays visible\n',
  )
  const result = spawnSync(
    PYTHON,
    [
      SCRIPT,
      '--query', 'fallback-token',
      '--cwd', root,
      '--memsearch-cmd', '/bin/false',
      '--collection', 'ms_test',
      '--format', 'json',
    ],
    { encoding: 'utf8', timeout: 30000 },
  )
  assert.equal(result.status, 0, result.stderr)
  const payload = JSON.parse(result.stdout)
  assert.equal(payload.channels.vector.status, 'error')
  assert.equal(payload.channels.text.status, 'ok')
  assert.ok(payload.results.some((item) => item.source === join(root, '.memsearch', 'memory', 'note.md')))
  assert.ok(payload.results.every((item) => item.retrieval.includes('text')))
})
