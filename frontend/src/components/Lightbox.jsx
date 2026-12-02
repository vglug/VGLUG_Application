import { useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import Icon from './Icon'

/**
 * Full-size image viewer shown over the page.
 * images: [{ src, alt, caption }]. Arrow keys move between images, Escape closes.
 */
export default function Lightbox({ images, index, onIndex, onClose }) {
  const closeRef = useRef(null)
  const image = images[index]
  const many = images.length > 1
  const go = (dir) => onIndex((index + dir + images.length) % images.length)

  useEffect(() => {
    const previousFocus = document.activeElement
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    closeRef.current?.focus()
    return () => {
      document.body.style.overflow = previousOverflow
      previousFocus?.focus?.()
    }
  }, [])

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape') onClose()
      else if (many && e.key === 'ArrowRight') onIndex((index + 1) % images.length)
      else if (many && e.key === 'ArrowLeft') onIndex((index - 1 + images.length) % images.length)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [index, images.length, many, onClose, onIndex])

  if (!image) return null

  // Keep keyboard focus inside the viewer.
  const trapFocus = (e) => {
    if (e.key !== 'Tab') return
    const buttons = [...e.currentTarget.querySelectorAll('button')]
    const first = buttons[0]
    const last = buttons[buttons.length - 1]
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus() }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus() }
  }

  return createPortal(
    <div className="lightbox" role="dialog" aria-modal="true" aria-label="Image viewer" onKeyDown={trapFocus}
      onClick={(e) => { if (e.target === e.currentTarget) onClose() }}>
      <button ref={closeRef} type="button" className="lightbox-btn lightbox-close" onClick={onClose} aria-label="Close image viewer">
        <Icon name="close" />
      </button>
      {many && (
        <button type="button" className="lightbox-btn lightbox-prev" onClick={() => go(-1)} aria-label="Previous image">
          <Icon name="arrowLeft" />
        </button>
      )}
      <figure className="lightbox-figure" onClick={(e) => { if (e.target === e.currentTarget) onClose() }}>
        <img key={image.src} src={image.src} alt={image.alt} />
        {(image.caption || many) && (
          <figcaption>
            {image.caption && <span>{image.caption}</span>}
            {many && <span className="lightbox-count" aria-live="polite">{index + 1} / {images.length}</span>}
          </figcaption>
        )}
      </figure>
      {many && (
        <button type="button" className="lightbox-btn lightbox-next" onClick={() => go(1)} aria-label="Next image">
          <Icon name="arrow" />
        </button>
      )}
    </div>,
    document.body,
  )
}
