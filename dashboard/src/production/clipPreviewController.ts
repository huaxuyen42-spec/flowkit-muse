export const clipRatio = (orientation: string) => orientation === 'VERTICAL' ? '9 / 16' : '16 / 9'
export const previewReady = (status: string, version?: {status: string; url: string | null}) => status === 'READY' && version?.status === 'READY' && !!version.url
export function watchPreview(video: HTMLVideoElement, url: string, enabled: boolean) {
  let visible = false, disposed = false
  const sync = () => {
    const play = enabled && visible && !document.hidden && !disposed
    if (visible && !video.getAttribute('src')) { video.src = `${url}#t=0.1`; video.preload = 'metadata' }
    if (play) { video.muted = true; void video.play().then(() => { if (disposed || !visible || document.hidden) video.pause() }).catch(() => {}) }
    else video.pause()
  }
  const observer = new IntersectionObserver(entries => { visible = entries.some(e => e.isIntersecting); sync() })
  observer.observe(video)
  document.addEventListener('visibilitychange', sync)
  sync()
  return () => { disposed = true; observer.disconnect(); document.removeEventListener('visibilitychange', sync); video.pause(); video.removeAttribute('src'); video.load() }
}
