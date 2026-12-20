import test from 'node:test'
import assert from 'node:assert/strict'
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import {
  DEFAULT_RIPGREP_VERSION,
  localRipgrepPath,
  resolveRipgrep,
  ripgrepReleaseInfo,
  ripgrepTarget,
} from '../ripgrep.js'

test('ripgrepTarget maps supported platforms', () => {
  assert.equal(ripgrepTarget('linux', 'x64').triple, 'x86_64-unknown-linux-musl')
  assert.equal(ripgrepTarget('linux', 'arm64').triple, 'aarch64-unknown-linux-musl')
  assert.equal(ripgrepTarget('darwin', 'arm64').triple, 'aarch64-apple-darwin')
  assert.equal(ripgrepTarget('win32', 'x64').ext, 'zip')
  assert.throws(() => ripgrepTarget('plan9', 'mips'), /no ripgrep release target/)
})

test('ripgrepReleaseInfo builds the official release URLs', () => {
  const info = ripgrepReleaseInfo({ version: 'v16.0.0', platform: 'linux', arch: 'x64' })
  assert.equal(info.version, '16.0.0')
  assert.equal(info.filename, `ripgrep-16.0.0-x86_64-unknown-linux-musl.tar.gz`)
  assert.equal(
    info.url,
    `https://github.com/BurntSushi/ripgrep/releases/download/16.0.0/${info.filename}`,
  )
  assert.equal(info.checksumUrl, `${info.url}.sha256`)
  assert.equal(DEFAULT_RIPGREP_VERSION, '16.0.0')
})

test('resolveRipgrep prefers explicit path, then plugin-local bin, then PATH', (t) => {
  const root = mkdtempSync(join(tmpdir(), 'memsearch-rg-test-'))
  const previousPath = process.env.PATH
  t.after(() => {
    process.env.PATH = previousPath
    rmSync(root, { recursive: true, force: true })
  })

  // No local copy and no rg on PATH.
  const emptyPath = join(root, 'empty-path')
  mkdirSync(emptyPath)
  process.env.PATH = emptyPath
  assert.equal(resolveRipgrep({ pluginDir: root, env: {} }), null)

  // Explicit MEMSEARCH_RG wins.
  const explicit = join(root, 'custom-rg')
  writeFileSync(explicit, '#!/bin/sh\nexit 0\n')
  chmodSync(explicit, 0o755)
  assert.equal(resolveRipgrep({ pluginDir: root, env: { MEMSEARCH_RG: explicit } }), explicit)

  // Plugin-local bin/rg is used when PATH has nothing.
  const local = localRipgrepPath(root)
  mkdirSync(join(root, 'bin'), { recursive: true })
  writeFileSync(local, '#!/bin/sh\nexit 0\n')
  chmodSync(local, 0o755)
  assert.equal(resolveRipgrep({ pluginDir: root, env: {} }), local)
})
