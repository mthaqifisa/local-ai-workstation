/**
 * Images and other files are stored inside the board as data URLs, so a `.tldr` file is complete on its own
 * (opens on tldraw.com, survives a move to another folder) and nothing is uploaded anywhere.
 * Bookmarks keep only their URL: no page is fetched to unfurl them (tldraw's default asks tldraw's servers).
 */
import { AssetRecordType, getHashForString, type TLAssetStore, type TLBookmarkAsset } from 'tldraw'

export function fileToDataUrl(file: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error ?? new Error('could not read the file'))
    reader.readAsDataURL(file)
  })
}

export const inlineAssets: TLAssetStore = {
  async upload(_asset, file) {
    return { src: await fileToDataUrl(file) }
  },
  resolve(asset) {
    return asset.props.src
  },
}

export async function localBookmark({ url }: { url: string }): Promise<TLBookmarkAsset> {
  return {
    id: AssetRecordType.createId(getHashForString(url)),
    typeName: 'asset',
    type: 'bookmark',
    meta: {},
    props: { src: url, description: '', image: '', favicon: '', title: url },
  }
}
