import type { UsageInfo } from '../types'

/** Mirrors the backend heuristic: CJK ≈ 1 token, ASCII/code ≈ 4 chars. */
export function estimateTokens(text: string): number {
  let wide = 0
  let total = 0
  for (const ch of text) {
    total += 1
    const code = ch.codePointAt(0) ?? 0
    if (
      (code >= 0x3400 && code <= 0x4dbf) ||
      (code >= 0x4e00 && code <= 0x9fff) ||
      (code >= 0x3000 && code <= 0x303f) ||
      (code >= 0x3040 && code <= 0x30ff) ||
      (code >= 0xac00 && code <= 0xd7af) ||
      (code >= 0xf900 && code <= 0xfaff) ||
      (code >= 0xff00 && code <= 0xffef)
    ) {
      wide += 1
    }
  }
  return wide + Math.ceil((total - wide) / 4)
}

export function formatTokenCount(value: number): string {
  if (!Number.isFinite(value) || value < 0) return '0'
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(value >= 10_000_000 ? 0 : 1)}M`
  if (value >= 1_000) return `${(value / 1_000).toFixed(value >= 100_000 ? 0 : 1)}K`
  return String(Math.round(value))
}

export function formatLatency(ms: number | null | undefined): string | null {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return null
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`
}

/** Read the usage block persisted on an assistant message, if it is well formed. */
export function readUsage(meta: Record<string, unknown> | null | undefined): UsageInfo | null {
  const raw = meta?.usage
  if (!raw || typeof raw !== 'object') return null
  const usage = raw as Partial<UsageInfo>
  if (typeof usage.input_tokens !== 'number' || typeof usage.context_window !== 'number') return null
  return usage as UsageInfo
}
