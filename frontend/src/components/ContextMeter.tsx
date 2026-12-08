import type { ReactNode } from 'react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import * as api from '../api'
import type { ContextUsage } from '../types'
import { formatTokenCount } from '../lib/tokens'
import { Icon } from './Icon'

interface ContextMeterProps {
  conversationId: string | null
  /** A turn just ended: refetch so the meter reflects the new prompt size. */
  busy: boolean
}

const RING_RADIUS = 9
const RING_LENGTH = 2 * Math.PI * RING_RADIUS
const KEEP_OPTIONS = [2, 4, 6, 8]

function tone(pct: number): string {
  if (pct >= 80) return 'hot'
  if (pct >= 60) return 'warm'
  return ''
}

interface Anchor {
  left: number
  top?: number
  bottom?: number
}

/** Small context-usage ring in the composer; clicking opens the compression panel. */
export function ContextMeter({ conversationId, busy }: ContextMeterProps): ReactNode {
  const [data, setData] = useState<ContextUsage | null>(null)
  const [open, setOpen] = useState(false)
  const [anchor, setAnchor] = useState<Anchor | null>(null)
  const [keep, setKeep] = useState(4)
  const [working, setWorking] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const [actionMessage, setActionMessage] = useState<string | null>(null)
  const chipRef = useRef<HTMLButtonElement | null>(null)

  const load = useCallback(async () => {
    if (!conversationId) {
      setData(null)
      return
    }
    try {
      setData(await api.getConversationContext(conversationId))
    } catch {
      // A conversation can be deleted while mounted; the meter just stays empty.
    }
  }, [conversationId])

  useEffect(() => {
    if (!busy) void load()
  }, [busy, load])

  useEffect(() => {
    setData(null)
    setOpen(false)
    setActionError(null)
    setActionMessage(null)
  }, [conversationId])

  const place = useCallback(() => {
    const node = chipRef.current
    if (!node) return
    const rect = node.getBoundingClientRect()
    const width = 348
    const left = Math.max(10, Math.min(rect.left, window.innerWidth - width - 10))
    if (rect.top > 430) {
      setAnchor({ left, bottom: window.innerHeight - rect.top + 8 })
    } else {
      setAnchor({ left, top: rect.bottom + 8 })
    }
  }, [])

  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    const onMove = () => place()
    window.addEventListener('keydown', onKey)
    window.addEventListener('resize', onMove)
    window.addEventListener('scroll', onMove, true)
    return () => {
      window.removeEventListener('keydown', onKey)
      window.removeEventListener('resize', onMove)
      window.removeEventListener('scroll', onMove, true)
    }
  }, [open, place])

  if (!conversationId) return null

  const pct = data?.last_context_pct ?? 0
  const className = tone(pct)
  const used = data?.last_usage_tokens ?? data?.estimated.total ?? 0
  const compressible = data ? data.turns.total - keep - (data.summary?.covered_turns ?? 0) : 0

  const toggle = () => {
    if (!open) {
      place()
      void load()
    }
    setOpen((value) => !value)
  }

  const runCompress = async () => {
    if (!conversationId) return
    setWorking(true)
    setActionError(null)
    setActionMessage(null)
    try {
      const result = await api.compressConversation(conversationId, keep)
      setActionMessage(`已把较早的 ${result.covered_turns} 轮对话压缩成摘要。`)
      await load()
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err))
    } finally {
      setWorking(false)
    }
  }

  const runRestore = async () => {
    if (!conversationId) return
    setWorking(true)
    setActionError(null)
    setActionMessage(null)
    try {
      await api.restoreConversation(conversationId)
      setActionMessage('已恢复原始历史，不再使用压缩摘要。')
      await load()
    } catch (err) {
      setActionError(err instanceof Error ? err.message : String(err))
    } finally {
      setWorking(false)
    }
  }

  const segments = data
    ? [
        { key: 'system', value: data.estimated.system },
        { key: 'tools', value: data.estimated.tools },
        { key: 'history', value: data.estimated.history },
        { key: 'summary', value: data.estimated.summary },
      ]
    : []
  const segmentTotal = Math.max(1, segments.reduce((sum, item) => sum + item.value, 0))

  return (
    <>
      <button
        ref={chipRef}
        className={`context-chip ${className}`}
        type="button"
        onClick={toggle}
        title={data ? `上下文用量 ${Math.round(pct)}%，点击查看明细或压缩` : '查看上下文用量'}
        aria-expanded={open}
      >
        <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true">
          <circle className="context-ring-track" cx="12" cy="12" r={RING_RADIUS} />
          <circle
            className="context-ring-value"
            cx="12"
            cy="12"
            r={RING_RADIUS}
            strokeDasharray={RING_LENGTH}
            strokeDashoffset={RING_LENGTH * (1 - Math.min(100, pct) / 100)}
            transform="rotate(-90 12 12)"
          />
        </svg>
        <span>{data ? `${Math.round(pct)}%` : '—'}</span>
      </button>

      {open && anchor
        ? createPortal(
            <>
              <div className="context-backdrop" onMouseDown={() => setOpen(false)} />
              <div
                className="context-pop"
                style={{ left: anchor.left, top: anchor.top, bottom: anchor.bottom }}
                onMouseDown={(event) => event.stopPropagation()}
              >
                <div className="context-pop-head">
                  <strong>上下文用量</strong>
                  <button className="ghost icon" type="button" onClick={() => setOpen(false)} title="关闭">
                    <Icon name="x" size={12} />
                  </button>
                </div>

                {!data ? (
                  <div className="context-empty">正在读取用量…</div>
                ) : (
                  <>
                    <div className="context-total">
                      <span className="context-number">
                        {formatTokenCount(used)} / {formatTokenCount(data.context_window)}
                      </span>
                      <span className={`context-pct ${className}`}>{Math.round(pct)}%</span>
                      <span className="context-source">
                        {data.last_usage_source === 'provider' ? '实际输入' : '估算'}
                      </span>
                    </div>

                    <div className="context-bar" role="img" aria-label="上下文构成">
                      {segments.map((segment) =>
                        segment.value > 0 ? (
                          <span
                            key={segment.key}
                            className={`context-seg seg-${segment.key}`}
                            style={{ width: `${(segment.value / segmentTotal) * 100}%` }}
                          />
                        ) : null,
                      )}
                    </div>

                    <div className="context-rows">
                      <div className="context-row">
                        <span className="dot seg-system" />
                        <span>系统与检索</span>
                        <span className="value">{formatTokenCount(data.estimated.system)}</span>
                      </div>
                      <div className="context-row">
                        <span className="dot seg-tools" />
                        <span>工具定义</span>
                        <span className="value">{formatTokenCount(data.estimated.tools)}</span>
                      </div>
                      <div className="context-row">
                        <span className="dot seg-history" />
                        <span>对话历史（{data.turns.kept} 轮）</span>
                        <span className="value">{formatTokenCount(data.estimated.history)}</span>
                      </div>
                      <div className="context-row">
                        <span className="dot seg-summary" />
                        <span>压缩摘要</span>
                        <span className="value">{formatTokenCount(data.estimated.summary)}</span>
                      </div>
                    </div>

                    <div className="context-note">
                      明细为估算；百分比优先采用上一轮接口返回的实际输入量。回答预留{' '}
                      {formatTokenCount(data.max_tokens)} tokens。
                    </div>

                    {data.summary ? (
                      <div className="context-summary">
                        <span>
                          已压缩较早 {data.summary.covered_turns} 轮（原始消息仍保留，可恢复）。
                        </span>
                        <button
                          className="ghost small"
                          type="button"
                          onClick={() => void runRestore()}
                          disabled={working || busy}
                        >
                          恢复原始历史
                        </button>
                      </div>
                    ) : null}

                    <div className="context-controls">
                      <label>
                        保留最近
                        <select
                          value={keep}
                          onChange={(event) => setKeep(Number(event.target.value))}
                          disabled={working}
                        >
                          {KEEP_OPTIONS.map((value) => (
                            <option key={value} value={value}>
                              {value} 轮
                            </option>
                          ))}
                        </select>
                      </label>
                      <button
                        className="primary small"
                        type="button"
                        onClick={() => void runCompress()}
                        disabled={working || busy || compressible <= 0}
                        title={
                          compressible <= 0
                            ? '没有更早的对话可以压缩'
                            : '让模型把较早的对话整理成摘要'
                        }
                      >
                        {working ? '压缩中…' : '压缩较早对话'}
                      </button>
                    </div>

                    <div className="context-hint">
                      上下文接近可用预算（{formatTokenCount(data.budget)}）时，下一轮会自动压缩较早内容。
                    </div>

                    {actionError ? <div className="context-message error">{actionError}</div> : null}
                    {actionMessage ? <div className="context-message ok">{actionMessage}</div> : null}
                  </>
                )}
              </div>
            </>,
            document.body,
          )
        : null}
    </>
  )
}
