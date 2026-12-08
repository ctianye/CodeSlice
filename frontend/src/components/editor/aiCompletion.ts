import type { Monaco } from '@monaco-editor/react'
import type { CancellationToken, editor, languages } from 'monaco-editor'
import { Range } from 'monaco-editor'
import { ApiError, completeCode } from '../../api'

/**
 * AI Tab completion: a Monaco inline-completion provider backed by the app's
 * configured chat model.
 *
 * Mirrors VS Code's inline-completions pipeline
 * (src/vs/editor/contrib/inlineCompletions): automatic triggers are debounced,
 * an in-flight request is cancelled as soon as the buffer moves on, and the
 * answer is cached briefly so typing a character and deleting it again does not
 * bill another model call.
 *
 * The provider is registered once for `*`; the active file and the on/off
 * switch arrive through a module-level context, exactly like codeNavigation's
 * hover provider. Only the editable work-tree buffer is completed — history
 * revisions are read-only and must not produce ghost text.
 */

interface CompletionContext {
  enabled: boolean
  projectId: number | null
  path: string | null
}

const EMPTY_CONTEXT: CompletionContext = { enabled: false, projectId: null, path: null }
let context: CompletionContext = EMPTY_CONTEXT
let registered = false

const MAX_PREFIX_CHARS = 6000
const MAX_SUFFIX_CHARS = 3000
const MAX_OUTPUT_LINES = 10
const MAX_OUTPUT_CHARS = 600
const DEBOUNCE_MS = 220
const CACHE_LIMIT = 60

const cache = new Map<string, string | null>()

/** One toolbar notice per distinct failure; typing on must not spam alerts. */
type CompletionErrorHandler = (message: string) => void
let onError: CompletionErrorHandler | null = null
let lastError: string | null = null

export function setCompletionErrorHandler(handler: CompletionErrorHandler | null): void {
  onError = handler
  lastError = null
}

export function setCompletionContext(next: CompletionContext | null): void {
  const resolved = next ?? EMPTY_CONTEXT
  // Turning the switch back on should be able to report the same failure again.
  if (resolved.enabled && !context.enabled) lastError = null
  context = resolved
}

/** Call from CodeViewer's beforeMount; repeat calls are no-ops. */
export function registerAiCompletion(monaco: Monaco): void {
  if (registered) return
  registered = true
  monaco.languages.registerInlineCompletionsProvider('*', {
    provideInlineCompletions: (model, position, inlineContext, token) =>
      suggest(monaco, model, position, inlineContext, token),
    // Suggestions are plain strings; there is nothing to release.
    freeInlineCompletions: () => undefined,
  })
}

async function suggest(
  monaco: Monaco,
  model: editor.ITextModel,
  position: { lineNumber: number; column: number },
  inlineContext: languages.InlineCompletionContext,
  token: CancellationToken,
): Promise<languages.InlineCompletions | null> {
  const { enabled, projectId, path } = context
  if (!enabled || projectId === null || !path) return null
  if (model.uri.scheme !== 'file') return null
  if (modelPathOf(model) !== path) return null

  const automatic =
    inlineContext.triggerKind === monaco.languages.InlineCompletionTriggerKind.Automatic
  if (automatic) {
    // Do not fire on every newline: a bare line after a bare line has nothing
    // to continue. Explicit requests (Ctrl+Space) bypass this.
    const beforeCaret = model.getLineContent(position.lineNumber).slice(0, position.column - 1)
    if (!beforeCaret.trim()) {
      const previous = position.lineNumber > 1 ? model.getLineContent(position.lineNumber - 1) : ''
      if (!previous.trim()) return null
    }
  }

  const { prefix, suffix } = textAround(model, position)
  if (!prefix.trim() && !suffix.trim()) return null

  const key = cacheKey(path, model.getLanguageId(), prefix, suffix)
  const cached = cache.get(key)
  if (cached !== undefined) {
    if (cached) lastError = null
    return cached ? { items: [{ insertText: cached }] } : null
  }

  if (automatic && !(await debounce(token))) return null
  if (token.isCancellationRequested) return null

  const abort = new AbortController()
  const cancel = token.onCancellationRequested(() => abort.abort())
  try {
    const result = await completeCode(
      { path, language: model.getLanguageId(), prefix, suffix },
      abort.signal,
    )
    if (token.isCancellationRequested) return null
    const text = normalize(result.completion)
    lastError = null
    remember(key, text || null)
    return text ? { items: [{ insertText: text }] } : null
  } catch (err) {
    // A cancelled request is the normal path when the caret moves on; only a
    // real failure deserves the one-shot toolbar notice.
    if (token.isCancellationRequested) return null
    const message = describeError(err)
    if (message !== lastError) {
      lastError = message
      onError?.(message)
    }
    return null
  } finally {
    cancel.dispose()
  }
}

function describeError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.detail.includes('model not configured')) return '请先在设置中配置模型'
    if (err.detail.includes('api key not configured')) return '请先在设置中配置 API Key'
    return err.detail
  }
  return '网络请求失败'
}

/** The editor's URI path is percent-encoded; project paths are raw. */
function modelPathOf(model: editor.ITextModel): string | null {
  const raw = model.uri.path.replace(/^\/+/, '')
  try {
    return decodeURIComponent(raw)
  } catch {
    return raw || null
  }
}

function textAround(
  model: editor.ITextModel,
  position: { lineNumber: number; column: number },
): { prefix: string; suffix: string } {
  const offset = model.getOffsetAt(position)
  const start = model.getPositionAt(Math.max(0, offset - MAX_PREFIX_CHARS))
  const end = model.getPositionAt(Math.min(model.getValueLength(), offset + MAX_SUFFIX_CHARS))
  const prefix = model.getValueInRange(
    new Range(start.lineNumber, start.column, position.lineNumber, position.column),
  )
  const suffix = model.getValueInRange(
    new Range(position.lineNumber, position.column, end.lineNumber, end.column),
  )
  return { prefix, suffix }
}

function normalize(raw: string): string {
  const lines = raw.replace(/\r\n/g, '\n').split('\n')
  while (lines.length && !lines[0].trim()) lines.shift()
  while (lines.length && !lines[lines.length - 1].trim()) lines.pop()
  return lines.slice(0, MAX_OUTPUT_LINES).join('\n').slice(0, MAX_OUTPUT_CHARS).trimEnd()
}

function cacheKey(path: string, language: string, prefix: string, suffix: string): string {
  return `${path}\u0000${language}\u0000${prefix.slice(-300)}\u0000${suffix.slice(0, 120)}`
}

function remember(key: string, value: string | null): void {
  if (cache.size >= CACHE_LIMIT) {
    const oldest = cache.keys().next().value
    if (oldest !== undefined) cache.delete(oldest)
  }
  cache.set(key, value)
}

/** Resolves true after the quiet period, false when the caret moved on. */
function debounce(token: CancellationToken): Promise<boolean> {
  return new Promise((resolve) => {
    if (token.isCancellationRequested) {
      resolve(false)
      return
    }
    let listener: { dispose: () => void } | null = null
    const handle = window.setTimeout(() => {
      listener?.dispose()
      resolve(true)
    }, DEBOUNCE_MS)
    listener = token.onCancellationRequested(() => {
      window.clearTimeout(handle)
      resolve(false)
    })
  })
}
