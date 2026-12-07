import { act, createEvent, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import DropZone from '../components/admin/DropZone'
import { MediaField } from '../components/admin/MediaPicker'

const file = (name, type) => new File(['x'], name, { type })
const drag = (files) => ({ dataTransfer: { types: ['Files'], files } })

/** Server stub: stores every file, except names listed in `reject`. */
function mockUpload(reject = []) {
  let id = 0
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, opts) => {
    const f = opts.body.get('file')
    if (reject.includes(f.name)) return { ok: false, status: 413, json: async () => ({ error: { message: 'Images must be at most 10 MB.' } }) }
    id += 1
    return { ok: true, status: 201, json: async () => ({ data: { id, kind: 'image', thumb_url: `/media/${f.name}`, alt_text: f.name } }) }
  })
}

const zone = (container) => container.querySelector('.dropzone')

function Gallery(props) {
  const [items, setItems] = useState([])
  return (
    <DropZone category="blogs" multiple prompt="Drop here" browseLabel="Upload gallery" {...props} onUploaded={(m) => setItems((s) => [...s, m])}>
      {items.map((m) => <img key={m.id} alt={m.alt_text} src={m.thumb_url} />)}
    </DropZone>
  )
}

describe('drag and drop uploads', () => {
  it('uploads every dropped gallery file in order and reports busy state', async () => {
    const fetchMock = mockUpload()
    const onBusyChange = vi.fn()
    const { container } = render(<Gallery onBusyChange={onBusyChange} />)
    fireEvent.drop(zone(container), drag([file('a.png', 'image/png'), file('b.mp4', 'video/mp4')]))
    await waitFor(() => expect(screen.getAllByRole('img').map((i) => i.alt)).toEqual(['a.png', 'b.mp4']))
    await waitFor(() => expect(onBusyChange.mock.calls).toEqual([[true], [false]]))
    expect(fetchMock.mock.calls[0][0]).toBe('/api/admin/media')
    expect(fetchMock.mock.calls[0][1].body.get('category')).toBe('blogs')
  })

  it('keeps the good files when others are the wrong type or refused by the server', async () => {
    const fetchMock = mockUpload(['big.png'])
    const { container } = render(<Gallery />)
    fireEvent.drop(zone(container), drag([file('notes.pdf', 'application/pdf'), file('big.png', 'image/png'), file('ok.png', 'image/png')]))
    expect(await screen.findByAltText('ok.png')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent('notes.pdf: only')
    expect(screen.getByRole('alert')).toHaveTextContent('big.png: Images must be at most 10 MB.')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('uses only the first image for a cover and never a video', async () => {
    const fetchMock = mockUpload()
    const onChange = vi.fn()
    const { container } = render(<MediaField label="Cover" category="events" droppable onChange={onChange} />)
    fireEvent.drop(zone(container), drag([file('v.mp4', 'video/mp4'), file('1.png', 'image/png'), file('2.png', 'image/png')]))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ alt_text: '1.png' })))
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('alert')).toHaveTextContent('v.mp4: only')
    expect(screen.getByRole('alert')).toHaveTextContent('Only one image')
  })

  it('uploads files chosen with the browse control', async () => {
    mockUpload()
    render(<Gallery />)
    fireEvent.change(screen.getByLabelText('Upload gallery'), { target: { files: [file('a.png', 'image/png')] } })
    expect(await screen.findByAltText('a.png')).toBeInTheDocument()
  })

  it('refuses drops while the form is saving and ignores dragged text', async () => {
    const fetchMock = mockUpload()
    const { container } = render(<Gallery disabled />)
    fireEvent.drop(zone(container), { dataTransfer: { types: ['text/plain'], files: [] } })
    expect(screen.queryByRole('alert')).toBeNull()
    fireEvent.drop(zone(container), drag([file('a.png', 'image/png')]))
    expect(screen.getByRole('alert')).toHaveTextContent('Wait for the save to finish')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('stops the browser opening a file that misses the zone', () => {
    render(<Gallery />)
    const miss = createEvent.drop(document.body, drag([file('a.png', 'image/png')]))
    fireEvent(document.body, miss)
    expect(miss.defaultPrevented).toBe(true)
  })

  it('drops the result when the editor closes during an upload', async () => {
    let finish
    let signal
    vi.spyOn(globalThis, 'fetch').mockImplementation((url, opts) => {
      signal = opts.signal
      return new Promise((resolve) => { finish = () => resolve({ ok: true, status: 201, json: async () => ({ data: { id: 1 } }) }) })
    })
    const onUploaded = vi.fn()
    const { container, unmount } = render(<DropZone category="blogs" prompt="Drop" browseLabel="Upload" onUploaded={onUploaded} />)
    fireEvent.drop(zone(container), drag([file('a.png', 'image/png')]))
    unmount()
    expect(signal.aborted).toBe(true)
    await act(async () => finish())
    expect(onUploaded).not.toHaveBeenCalled()
  })
})
