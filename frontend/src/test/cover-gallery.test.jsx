import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, RouterProvider } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { ConfirmProvider } from '../components/admin/ui'
import { AuthProvider } from '../context/AuthContext'
import ContentEditor from '../pages/admin/ContentEditor'

const media = (id, kind = 'image') => ({ id, kind, url: `/m/${id}`, thumb_url: `/m/${id}`, alt_text: `pic${id}` })

async function openEditor({ cover = null, gallery = [] }) {
  const item = { id: 5, title: 'Post', slug: 'post', body_md: 'Body text that is long enough', status: 'draft', cover, gallery }
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, opts = {}) => ({
    ok: true, status: 200, json: async () => ({ data: url.startsWith('/api/admin/content') ? item : opts.method === 'POST' ? { html: '' } : {} }),
  }))
  const router = createMemoryRouter([{ path: '/admin/content/:type/:id', element: <ContentEditor /> }], { initialEntries: ['/admin/content/blog/5'] })
  const { container } = render(<AuthProvider><ConfirmProvider><RouterProvider router={router} /></ConfirmProvider></AuthProvider>)
  await screen.findByText('Cover image')
  const [coverZone, galleryZone] = container.querySelectorAll('.dropzone-field')
  return {
    fetchMock, coverZone, galleryZone,
    cover: () => within(coverZone).queryAllByRole('img').map((i) => i.alt),
    gallery: () => within(galleryZone).queryAllByRole('img').map((i) => i.alt),
    saved: async () => {
      fireEvent.click(screen.getByRole('button', { name: /save draft/i }))
      await waitFor(() => expect(fetchMock.mock.calls.some(([, o]) => o?.method === 'PUT')).toBe(true))
      return JSON.parse(fetchMock.mock.calls.find(([, o]) => o?.method === 'PUT')[1].body)
    },
  }
}

function dragTo(source, target) {
  const dataTransfer = { types: ['application/x-vglug-media'], files: [], setData: vi.fn() }
  fireEvent.dragStart(source, { dataTransfer })
  const accepted = !fireEvent.dragOver(target, { dataTransfer }) // false means preventDefault, i.e. the zone takes it
  if (accepted) fireEvent.drop(target, { dataTransfer })
  else fireEvent.dragEnd(source, { dataTransfer })
  return accepted
}

describe('copying images between cover and gallery', () => {
  it('copies a gallery image to an empty cover and saves it in both places', async () => {
    const ed = await openEditor({ gallery: [media(1), media(2)] })
    expect(dragTo(screen.getByAltText('pic2'), ed.coverZone)).toBe(true)
    expect([ed.cover(), ed.gallery()]).toEqual([['pic2'], ['pic1', 'pic2']])
    expect(await ed.saved()).toMatchObject({ cover_media_id: 2, gallery_ids: [1, 2] })
  })

  it('replaces an existing cover and leaves the gallery unchanged', async () => {
    const ed = await openEditor({ cover: media(9), gallery: [media(1), media(2)] })
    dragTo(screen.getByAltText('pic2'), ed.coverZone)
    expect([ed.cover(), ed.gallery()]).toEqual([['pic2'], ['pic1', 'pic2']])
  })

  it('copies the cover to the gallery, keeps the cover, and saves it', async () => {
    const ed = await openEditor({ cover: media(9), gallery: [media(1)] })
    expect(dragTo(screen.getByAltText('pic9'), ed.galleryZone)).toBe(true)
    expect([ed.cover(), ed.gallery()]).toEqual([['pic9'], ['pic1', 'pic9']])
    expect(await ed.saved()).toMatchObject({ cover_media_id: 9, gallery_ids: [1, 9] })
  })

  it('does not copy an image that is already in the other box', async () => {
    const ed = await openEditor({ cover: media(1), gallery: [media(1), media(2)] })
    expect(dragTo(within(ed.coverZone).getByAltText('pic1'), ed.galleryZone)).toBe(false)
    expect(dragTo(within(ed.galleryZone).getByAltText('pic1'), ed.coverZone)).toBe(false)
    expect([ed.cover(), ed.gallery()]).toEqual([['pic1'], ['pic1', 'pic2']])
    expect(screen.getByRole('button', { name: 'Copy to gallery' })).toBeDisabled()
  })

  it('does not accept a video as cover, or a drop back on the same box', async () => {
    const ed = await openEditor({ cover: media(9), gallery: [media(1), media(2, 'video')] })
    const videoTile = ed.galleryZone.querySelectorAll('.g')[1]
    expect(dragTo(videoTile, ed.coverZone)).toBe(false)
    expect(dragTo(screen.getByAltText('pic1'), ed.galleryZone)).toBe(false)
    expect(dragTo(screen.getByAltText('pic9'), ed.coverZone)).toBe(false)
    expect([ed.cover(), ed.gallery()]).toEqual([['pic9'], ['pic1']])
    expect(within(videoTile).queryByRole('button', { name: 'Use as cover' })).toBeNull()
  })

  it('offers the same copies as buttons', async () => {
    const user = userEvent.setup()
    const ed = await openEditor({ gallery: [media(1)] })
    await user.click(screen.getByRole('button', { name: 'Use as cover' }))
    expect([ed.cover(), ed.gallery()]).toEqual([['pic1'], ['pic1']])
    await user.click(screen.getByRole('button', { name: 'Remove from gallery' }))
    await user.click(screen.getByRole('button', { name: 'Copy to gallery' }))
    expect([ed.cover(), ed.gallery()]).toEqual([['pic1'], ['pic1']])
  })
})
