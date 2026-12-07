import { api } from '../api/client'

const IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/gif', 'image/webp']
const VIDEO_TYPES = ['video/mp4', 'video/webm']

export const acceptedTypes = (kind) => (kind === 'image' ? IMAGE_TYPES : [...IMAGE_TYPES, ...VIDEO_TYPES])

export const acceptAttr = (kind) => acceptedTypes(kind).join(',')

/** Split files into ones the server can take and messages for the ones it cannot. */
export function sortFiles(files, kind) {
  const types = acceptedTypes(kind)
  const allowed = kind === 'image' ? 'JPEG, PNG, GIF or WebP images' : 'JPEG, PNG, GIF, WebP images or MP4, WebM videos'
  const accepted = files.filter((f) => types.includes(f.type))
  const errors = files.filter((f) => !types.includes(f.type)).map((f) => `${f.name}: only ${allowed} can be used here.`)
  return { accepted, errors }
}

export async function uploadMedia(file, { category, alt = '', signal } = {}) {
  const form = new FormData()
  form.append('file', file)
  form.append('category', category)
  form.append('alt_text', alt)
  const res = await api.upload('/api/admin/media', form, { signal })
  return res.data
}
