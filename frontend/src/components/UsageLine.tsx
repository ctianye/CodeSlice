import type { ReactNode } from 'react'
import { useEffect, useRef, useState } from 'react'
import type { UsageInfo } from '../types'
import { estimateTokens, formatLatency, formatTokenCount } from '../lib/tokens'

interface UsageLineProps {
  usage?: UsageInfo | null
  /** During a stream, the text received so far drives the live estimate. */
  liveText?: string
  running?: boolean
}

function pctClass(pct: number): string {
  if (pct >= 80) return 'hot'
  if (pct >= 60) return 'warm'
  return ''
}

/** One line of latency/throughput/context numbers under an answer. */
export function UsageLine({ usage, liveText = '', running = false }: UsageLineProps): ReactNode {
  const [now, setNow] = useState(() => performance.now())
  const firstTextAt = useRef<number | null>(null)

  useEffect(() => {
    if (!liveText) {
      firstTextAt.current = null
      return
    }
    if (firstTextAt.current === null) firstTextAt.current = performance.now()
  }, [liveText])

  useEffect(() => {
    if (!running || usage) return
    const timer = window.setInterval(() => setNow(performance.now()), 500)
    return () => window.clearInterval(timer)
  }, [running, usage])

  if (usage) {
    const ttft = formatLatency(usage.ttft_ms)
    const tps = usage.tokens_per_second
    const approx = usage.source === 'estimate' ? '≈' : ''
    return (
      <div className="usage-line">
        {ttft ? <span>首字 {ttft}</span> : null}
        {tps !== null ? <span>{approx}{tps} tok/s</span> : null}
        <span>
          <span className={pctClass(usage.context_pct)}>{usage.context_pct}%</span>
          {' '}· {formatTokenCount(usage.context_used)}/{formatTokenCount(usage.context_window)}
        </span>
      </div>
    )
  }

  if (!running) return null
  if (!liveText) return <div className="usage-line muted">等待首字…</div>
  const elapsed = firstTextAt.current ? Math.max(0.2, (now - firstTextAt.current) / 1000) : null
  const tokens = estimateTokens(liveText)
  const rate = elapsed ? tokens / elapsed : null
  return (
    <div className="usage-line muted">
      生成中
      {rate ? ` · ≈${Math.round(rate)} tok/s` : ''}
      {` · ≈${formatTokenCount(tokens)} tokens`}
    </div>
  )
}
