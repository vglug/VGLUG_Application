import { useEffect, useRef, useState } from 'react'
import { acceptAttr, sortFiles, uploadMedia } from '../../lib/upload'
import Icon from '../Icon'

const hasFiles = (e) => Array.from(e.dataTransfer?.types || []).includes('Files')

/**
 * Drop target that uploads files straight into a form field.
 * `onUploaded` is called once per stored file; `onBusyChange` lets the form hold back saving meanwhile.
 * `incoming` is set while media already in the form is being dragged: `{ prompt, onDrop }`, without `onDrop` when it cannot go here.
 */
export default function DropZone({ category, kind, multiple = false, disabled = false, prompt, browseLabel, onUploaded, onBusyChange, incoming, children }) {
  const [over, setOver] = useState(false)
  const [progress, setProgress] = useState(null)
  const [errors, setErrors] = useState([])
  const abort = useRef(null)

  useEffect(() => () => abort.current?.abort(), [])

  // A file dropped just outside the zone would otherwise make the browser open it and leave the editor.
  useEffect(() => {
    const guard = (e) => {
      if (e.defaultPrevented || !hasFiles(e)) return
      e.preventDefault()
      e.dataTransfer.dropEffect = 'none'
    }
    window.addEventListener('dragover', guard)
    window.addEventListener('drop', guard)
    return () => {
      window.removeEventListener('dragover', guard)
      window.removeEventListener('drop', guard)
    }
  }, [])

  const handle = async (files) => {
    if (!files.length) return
    if (progress || disabled) {
      setErrors([`Wait for the ${progress ? 'current upload' : 'save'} to finish, then try again.`])
      return
    }
    const { accepted, errors: problems } = sortFiles(files, kind)
    const queue = multiple ? accepted : accepted.slice(0, 1)
    if (queue.length < accepted.length) problems.push('Only one image can be used here, so the first one was taken.')
    setErrors(problems)
    if (!queue.length) return

    const controller = new AbortController()
    abort.current = controller
    onBusyChange?.(true)
    for (const [i, file] of queue.entries()) {
      setProgress({ current: i + 1, total: queue.length })
      try {
        const media = await uploadMedia(file, { category, signal: controller.signal })
        if (controller.signal.aborted) break
        onUploaded(media)
      } catch (err) {
        if (controller.signal.aborted) break
        problems.push(`${file.name}: ${err.message}`)
        setErrors([...problems])
      }
    }
    setProgress(null)
    onBusyChange?.(false)
  }

  return (
    <div
      className={`dropzone dropzone-field${incoming?.onDrop ? ' incoming' : ''}${over ? ' over' : ''}`}
      aria-busy={Boolean(progress)}
      onDragOver={(e) => {
        if (!incoming?.onDrop && !hasFiles(e)) return
        e.preventDefault()
        e.dataTransfer.dropEffect = 'copy'
        setOver(true)
      }}
      onDragLeave={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) setOver(false) }}
      onDrop={(e) => {
        setOver(false)
        if (incoming?.onDrop) {
          e.preventDefault()
          incoming.onDrop()
          return
        }
        if (!hasFiles(e)) return
        e.preventDefault()
        handle(Array.from(e.dataTransfer.files))
      }}
    >
      {children}
      <div className="drop-prompt">
        {progress ? <span className="spinner" aria-hidden="true" /> : <Icon name="upload" />}
        <span role="status">
          {progress ? (progress.total > 1 ? `Uploading ${progress.current} of ${progress.total}…` : 'Uploading…') : incoming ? incoming.prompt : over ? 'Drop to upload' : prompt}
        </span>
        {!progress && !disabled && (
          <label className="drop-browse">
            or browse your computer
            <input type="file" className="visually-hidden" aria-label={browseLabel} multiple={multiple} accept={acceptAttr(kind)}
              onChange={(e) => {
                const files = Array.from(e.target.files)
                e.target.value = ''
                handle(files)
              }} />
          </label>
        )}
      </div>
      {errors.length > 0 && (
        <ul className="drop-errors" role="alert">
          {errors.map((msg, i) => <li key={`${i}-${msg}`}>{msg}</li>)}
        </ul>
      )}
    </div>
  )
}
