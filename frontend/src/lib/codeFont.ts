/** VS Code's default editor font size; used until the user zooms. */
export const DEFAULT_CODE_FONT_SIZE = 14
export const MIN_CODE_FONT_SIZE = 9
export const MAX_CODE_FONT_SIZE = 32

export function clampCodeFontSize(size: number): number {
  if (!Number.isFinite(size)) return DEFAULT_CODE_FONT_SIZE
  return Math.min(MAX_CODE_FONT_SIZE, Math.max(MIN_CODE_FONT_SIZE, Math.round(size)))
}

/** Preserve the 1.68 line-height ratio the editor was tuned with. */
export function codeLineHeight(size: number): number {
  return Math.round(clampCodeFontSize(size) * 1.68)
}

/**
 * Ctrl/Cmd + wheel over an editor resizes the code font instead of scrolling
 * the editor or zooming the whole page.
 *
 * The listener runs in the capture phase so it fires before Monaco's own wheel
 * handling and can prevent both defaults. A mouse notch is ~100px; trackpads
 * (and pinch gestures, which Chromium reports as ctrl+wheel) send many small
 * deltas, so they accumulate until one notch is reached.
 */
export function attachCodeFontWheelZoom(target: HTMLElement, onStep: (delta: number) => void): () => void {
  let accumulated = 0
  const onWheel = (event: WheelEvent) => {
    if (!event.ctrlKey && !event.metaKey) return
    event.preventDefault()
    event.stopPropagation()
    const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 100 : 1
    const delta = event.deltaY * unit
    if (delta === 0) return
    if (accumulated !== 0 && Math.sign(accumulated) !== Math.sign(delta)) accumulated = 0
    accumulated += delta
    if (Math.abs(accumulated) < 100) return
    accumulated = 0
    onStep(delta < 0 ? 1 : -1)
  }
  target.addEventListener('wheel', onWheel, { passive: false, capture: true })
  return () => target.removeEventListener('wheel', onWheel, { capture: true })
}