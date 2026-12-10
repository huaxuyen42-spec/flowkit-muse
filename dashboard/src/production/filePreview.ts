/** Each effect setup owns a fresh URL; cleanup only releases that setup's URL. */
export function attachFilePreview(image: Pick<HTMLImageElement, 'src' | 'removeAttribute'>, file: File) {
  const url = URL.createObjectURL(file)
  image.src = url
  return () => {
    if (image.src === url) image.removeAttribute('src')
    URL.revokeObjectURL(url)
  }
}
