/**
 * Ripgrep discovery and auto-provisioning for memsearch-with-rg.
 *
 * The recall script works best with ripgrep. On plugin load we look for an
 * explicit `MEMSEARCH_RG` path, a copy previously downloaded into this
 * plugin's `bin/` directory, or `rg` on PATH. If none is available we download
 * the official BurntSushi/ripgrep release for the current platform into
 * `<pluginDir>/bin/` and verify its published SHA-256 checksum first.
 *
 * Download failures never break plugin loading: the plugin logs a warning and
 * memory recall continues with its built-in Python keyword-search fallback.
 */

import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  accessSync,
  chmodSync,
  constants,
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { findExecutable, parseCommand } from './runtime.js'

const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))

export const DEFAULT_RIPGREP_VERSION = '16.0.0'
export const DEFAULT_RIPGREP_RELEASE_BASE = 'https://github.com/BurntSushi/ripgrep/releases/download'
export const DEFAULT_GITHUB_API_BASE = 'https://api.github.com'

const RIPGREP_TARGETS = {
  'linux-x64': { triple: 'x86_64-unknown-linux-musl', ext: 'tar.gz' },
  'linux-arm64': { triple: 'aarch64-unknown-linux-musl', ext: 'tar.gz' },
  'linux-arm': { triple: 'armv7-unknown-linux-musleabihf', ext: 'tar.gz' },
  'linux-ia32': { triple: 'i686-unknown-linux-gnu', ext: 'tar.gz' },
  'darwin-x64': { triple: 'x86_64-apple-darwin', ext: 'tar.gz' },
  'darwin-arm64': { triple: 'aarch64-apple-darwin', ext: 'tar.gz' },
  'win32-x64': { triple: 'x86_64-pc-windows-msvc', ext: 'zip' },
  'win32-arm64': { triple: 'aarch64-pc-windows-msvc', ext: 'zip' },
  'win32-ia32': { triple: 'i686-pc-windows-msvc', ext: 'zip' },
}

const inFlight = new Map()

/** Resolve the ripgrep release asset for a platform/arch pair. */
export function ripgrepTarget(platform = process.platform, arch = process.arch) {
  const key = `${platform}-${arch}`
  const target = RIPGREP_TARGETS[key]
  if (!target) {
    throw new Error(`no ripgrep release target for platform=${platform} arch=${arch}`)
  }
  return { ...target }
}

/** The plugin-local binary location that auto-downloads use. */
export function localRipgrepPath(pluginDir = PLUGIN_DIR, platform = process.platform) {
  return join(pluginDir, 'bin', platform === 'win32' ? 'rg.exe' : 'rg')
}

function isExecutableFile(candidate, platform = process.platform) {
  if (!candidate) return false
  try {
    if (!statSync(candidate).isFile()) return false
    if (platform === 'win32') return true
    accessSync(candidate, constants.X_OK)
    return true
  } catch {
    return false
  }
}

function expandHome(value) {
  if (value === '~') return homedir()
  if (value.startsWith('~/') || value.startsWith('~\\')) return join(homedir(), value.slice(2))
  return value
}

/**
 * Find the ripgrep executable that recall should use, without downloading.
 *
 * Order: explicit MEMSEARCH_RG -> plugin-local bin/rg -> rg on PATH.
 * Returns null when no usable executable exists.
 */
export function resolveRipgrep({
  pluginDir = PLUGIN_DIR,
  env = process.env,
  platform = process.platform,
} = {}) {
  const explicit = env?.MEMSEARCH_RG
  if (typeof explicit === 'string' && explicit.trim()) {
    let candidates = []
    try {
      candidates = parseCommand(explicit)
    } catch {
      candidates = [explicit]
    }
    const candidate = expandHome(candidates[0] || explicit)
    if (isExecutableFile(candidate, platform)) return candidate
  }

  const local = localRipgrepPath(pluginDir, platform)
  if (isExecutableFile(local, platform)) return local

  const onPath = findExecutable('rg')
  return onPath || null
}

/** Build release asset metadata for a version/platform/arch. */
export function ripgrepReleaseInfo({
  version = DEFAULT_RIPGREP_VERSION,
  platform = process.platform,
  arch = process.arch,
  releaseBase = DEFAULT_RIPGREP_RELEASE_BASE,
} = {}) {
  const cleanVersion = String(version).replace(/^v/, '')
  const target = ripgrepTarget(platform, arch)
  const filename = `ripgrep-${cleanVersion}-${target.triple}.${target.ext}`
  const base = String(releaseBase).replace(/\/+$/, '')
  const url = `${base}/${cleanVersion}/${filename}`
  return {
    version: cleanVersion,
    triple: target.triple,
    ext: target.ext,
    filename,
    url,
    checksumUrl: `${url}.sha256`,
  }
}

async function fetchBuffer(
  url,
  { timeoutMs = 60000, fetchImpl = globalThis.fetch, headers = {} } = {},
) {
  if (typeof fetchImpl !== 'function') {
    throw new Error('this Node runtime has no global fetch; cannot download ripgrep')
  }
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  timer.unref?.()
  try {
    const response = await fetchImpl(url, {
      signal: controller.signal,
      redirect: 'follow',
      headers: { 'user-agent': 'memsearch-with-rg', ...headers },
    })
    if (!response.ok) {
      throw new Error(`HTTP ${response.status} while downloading ${url}`)
    }
    return Buffer.from(await response.arrayBuffer())
  } catch (error) {
    if (error?.name === 'AbortError') {
      throw new Error(`timed out after ${timeoutMs}ms while downloading ${url}`)
    }
    throw error
  } finally {
    clearTimeout(timer)
  }
}

function githubAuthHeaders(env) {
  const token = env?.GITHUB_TOKEN || env?.GH_TOKEN
  return token ? { authorization: `Bearer ${token}` } : {}
}

/**
 * Resolve release assets through the GitHub API. The API returns direct asset
 * endpoints and redirects to the release-assets CDN, which also works on
 * networks where the web release URL (github.com/...) is unreachable.
 */
async function resolveGitHubApiAssets({
  version,
  filename,
  timeoutMs,
  fetchImpl,
  env,
  apiBase = DEFAULT_GITHUB_API_BASE,
}) {
  const base = String(apiBase).replace(/\/+$/, '')
  const releaseUrl = `${base}/repos/BurntSushi/ripgrep/releases/tags/${encodeURIComponent(version)}`
  const headers = {
    accept: 'application/vnd.github+json',
    'x-github-api-version': '2022-11-28',
    ...githubAuthHeaders(env),
  }
  const body = await fetchBuffer(releaseUrl, { timeoutMs, fetchImpl, headers })
  let release
  try {
    release = JSON.parse(body.toString('utf8'))
  } catch {
    throw new Error(`GitHub API returned invalid JSON for ripgrep ${version}`)
  }
  const assets = Array.isArray(release?.assets) ? release.assets : []
  const archive = assets.find((asset) => asset?.name === filename)
  const checksum = assets.find((asset) => asset?.name === `${filename}.sha256`)
  if (!archive?.url || !checksum?.url) {
    throw new Error(`GitHub release ${version} does not publish ${filename} and its .sha256`)
  }
  return {
    archiveUrl: archive.url,
    checksumUrl: checksum.url,
    headers: { accept: 'application/octet-stream', ...githubAuthHeaders(env) },
  }
}

function verifyChecksum(archive, checksumText, filename) {
  const match = String(checksumText).match(/\b([a-fA-F0-9]{64})\b/)
  if (!match) {
    throw new Error(`could not parse SHA-256 checksum for ${filename}`)
  }
  const expected = match[1].toLowerCase()
  const actual = createHash('sha256').update(archive).digest('hex')
  if (actual !== expected) {
    throw new Error(`SHA-256 mismatch for ${filename}: expected ${expected}, got ${actual}`)
  }
}

function runExtract(command, args) {
  const result = spawnSync(command, args, { encoding: 'utf8', windowsHide: true })
  if (result.error) throw result.error
  if (result.status !== 0) {
    const detail = String(result.stderr || result.stdout || '').trim()
    throw new Error(`${command} exited with ${result.status}${detail ? `: ${detail}` : ''}`)
  }
}

function extractArchive(archivePath, ext, destination, platform = process.platform) {
  mkdirSync(destination, { recursive: true })
  if (ext === 'tar.gz') {
    runExtract('tar', ['-xzf', archivePath, '-C', destination])
    return
  }
  if (ext === 'zip') {
    // bsdtar (Windows 10+ and many Unix systems) can extract zip archives.
    try {
      runExtract('tar', ['-xf', archivePath, '-C', destination])
      return
    } catch (tarError) {
      if (platform !== 'win32') {
        const unzip = findExecutable('unzip')
        if (unzip) {
          runExtract(unzip, ['-o', archivePath, '-d', destination])
          return
        }
      } else {
        const escape = value => value.replace(/'/g, "''")
        const script = `Expand-Archive -LiteralPath '${escape(archivePath)}' -DestinationPath '${escape(destination)}' -Force`
        runExtract('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script])
        return
      }
      throw tarError
    }
  }
  throw new Error(`unsupported ripgrep archive type: ${ext}`)
}

function findExtractedBinary(directory, platform = process.platform) {
  const wanted = platform === 'win32' ? 'rg.exe' : 'rg'
  const stack = [directory]
  while (stack.length > 0) {
    const current = stack.pop()
    let entries
    try {
      entries = readdirSync(current, { withFileTypes: true })
    } catch {
      continue
    }
    for (const entry of entries) {
      const full = join(current, entry.name)
      if (entry.isDirectory()) stack.push(full)
      else if (entry.isFile() && entry.name === wanted) return full
    }
  }
  return null
}

function installBinary(source, destination, platform = process.platform) {
  mkdirSync(dirname(destination), { recursive: true })
  const temporary = `${destination}.tmp-${process.pid}-${Date.now()}`
  copyFileSync(source, temporary)
  if (platform !== 'win32') chmodSync(temporary, 0o755)
  try {
    renameSync(temporary, destination)
  } catch {
    // Windows does not replace an existing destination atomically.
    rmSync(destination, { force: true })
    renameSync(temporary, destination)
  }
}

async function ensureRipgrepInternal(options = {}) {
  const pluginDir = options.pluginDir || PLUGIN_DIR
  const env = options.env || process.env
  const platform = options.platform || process.platform
  const arch = options.arch || process.arch
  const timeoutMs = options.timeoutMs ?? 60000
  const fetchImpl = options.fetchImpl || globalThis.fetch
  const version = options.version || env?.MEMSEARCH_RG_VERSION || DEFAULT_RIPGREP_VERSION
  const customReleaseBase = options.releaseBase || env?.MEMSEARCH_RG_RELEASE_BASE
  const releaseBase = customReleaseBase || DEFAULT_RIPGREP_RELEASE_BASE

  const existing = resolveRipgrep({ pluginDir, env, platform })
  if (existing) return { path: existing, downloaded: false }

  const info = ripgrepReleaseInfo({ version, platform, arch, releaseBase })
  const temporaryRoot = mkdtempSync(join(tmpdir(), 'memsearch-rg-'))
  try {
    let archiveUrl = info.url
    let checksumUrl = info.checksumUrl
    let assetHeaders = {}
    if (!customReleaseBase) {
      try {
        const resolved = await resolveGitHubApiAssets({
          version: info.version,
          filename: info.filename,
          timeoutMs,
          fetchImpl,
          env,
        })
        archiveUrl = resolved.archiveUrl
        checksumUrl = resolved.checksumUrl
        assetHeaders = resolved.headers
      } catch {
        // Fall back to the public release download URLs below.
      }
    }
    let archive
    let checksum
    try {
      archive = await fetchBuffer(archiveUrl, { timeoutMs, fetchImpl, headers: assetHeaders })
      checksum = await fetchBuffer(checksumUrl, { timeoutMs, fetchImpl, headers: assetHeaders })
    } catch (primaryError) {
      if (archiveUrl === info.url) throw primaryError
      // The API asset endpoint failed; try the public release URL as a last resort.
      archive = await fetchBuffer(info.url, { timeoutMs, fetchImpl })
      checksum = await fetchBuffer(info.checksumUrl, { timeoutMs, fetchImpl })
    }
    verifyChecksum(archive, checksum.toString('utf8'), info.filename)

    const archivePath = join(temporaryRoot, info.filename)
    const extractedDir = join(temporaryRoot, 'extracted')
    writeFileSync(archivePath, archive)
    extractArchive(archivePath, info.ext, extractedDir, platform)

    const binary = findExtractedBinary(extractedDir, platform)
    if (!binary) {
      throw new Error(`downloaded archive ${info.filename} did not contain ${platform === 'win32' ? 'rg.exe' : 'rg'}`)
    }
    const destination = localRipgrepPath(pluginDir, platform)
    installBinary(binary, destination, platform)

    if (platform === process.platform) {
      const check = spawnSync(destination, ['--version'], { encoding: 'utf8', windowsHide: true, timeout: 10000 })
      if (check.error || check.status !== 0) {
        throw new Error(`downloaded ripgrep failed to start: ${check.error?.message || String(check.stderr || '').trim()}`)
      }
    }
    return { path: destination, downloaded: true, version: info.version }
  } finally {
    rmSync(temporaryRoot, { recursive: true, force: true })
  }
}

/**
 * Ensure ripgrep is available, downloading a verified release copy into the
 * plugin directory when needed. Concurrent calls for the same target share one
 * download. Returns { path, downloaded, version? }.
 */
export function ensureRipgrep(options = {}) {
  const pluginDir = options.pluginDir || PLUGIN_DIR
  const platform = options.platform || process.platform
  const arch = options.arch || process.arch
  const version = options.version || options.env?.MEMSEARCH_RG_VERSION || process.env.MEMSEARCH_RG_VERSION || DEFAULT_RIPGREP_VERSION
  const key = `${pluginDir}|${platform}|${arch}|${version}`
  const pending = inFlight.get(key)
  if (pending) return pending
  const task = ensureRipgrepInternal(options).finally(() => inFlight.delete(key))
  inFlight.set(key, task)
  return task
}

/**
 * Plugin-load hook: resolve ripgrep now, or start a background download and
 * report failures through the Cordis logger. Never throws.
 */
export function bootstrapRipgrep({ pluginDir = PLUGIN_DIR, logger, env = process.env } = {}) {
  const existing = resolveRipgrep({ pluginDir, env })
  if (existing) {
    return Promise.resolve({ path: existing, downloaded: false })
  }
  return ensureRipgrep({ pluginDir, logger, env })
    .then((result) => {
      if (result.downloaded) {
        logger?.info?.(`[memsearch] downloaded ripgrep to ${result.path}`)
      }
      return result
    })
    .catch((error) => {
      logger?.warn?.(`[memsearch] ripgrep not found and download failed: ${error.message}; recall will use the Python fallback`)
      return null
    })
}
