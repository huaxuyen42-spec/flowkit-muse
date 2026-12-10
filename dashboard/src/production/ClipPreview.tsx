import { useEffect, useRef } from 'react'
import { clipRatio, watchPreview } from './clipPreviewController'
export function ClipPreview({url, orientation, enabled}: {url: string; orientation: string; enabled: boolean}) {
  const ref = useRef<HTMLVideoElement>(null)
  useEffect(() => { if (ref.current) return watchPreview(ref.current, url, enabled) }, [url, enabled])
  return <video ref={ref} muted playsInline loop preload="none" style={{width:'100%',height:'100%',maxHeight:'none',aspectRatio:clipRatio(orientation),objectFit:'contain',display:'block',background:'#09090b'}} />
}
