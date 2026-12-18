/**
 * What Ctrl+V does in the composer, decided from what's on the clipboard.
 *
 * | Clipboard                                    | Result                                           |
 * |----------------------------------------------|--------------------------------------------------|
 * | Files copied in Explorer / Finder            | uploaded like Attach                             |
 * | A screenshot or "Copy image" (image only)    | an image file named after the time               |
 * | Cells from Excel / Sheets, over 20 rows      | `Pasted table <time>.tsv` (spreadsheet tools)    |
 * | Text over 4,000 characters                   | `Pasted text <time>.txt`                         |
 * | Anything shorter                             | pasted into the box as usual (plain text)        |
 * | A folder                                     | refused with a note: copy the files inside       |
 *
 * Excel and Word put a picture of the copied cells on the clipboard next to the text, so an image that
 * comes with text is that picture: the text wins and the picture is dropped.
 *
 * Pure: the composer passes a snapshot of the clipboard (see ``readClipboard``), so every rule is
 * tested without a browser (paste.test.ts).
 */

export const LONG_TEXT_CHARS = 4000;
export const TABLE_ROWS = 20;

export interface ClipboardSnapshot {
  files: File[];
  /** Names of folders on the clipboard (browsers list them as entries, not files). */
  folders: string[];
  text: string;
}

export type PasteDecision =
  | { kind: 'text' } // let the browser paste the text
  | { kind: 'files'; files: File[]; note?: string; reason: 'files' | 'image' | 'table' | 'long-text' }
  | { kind: 'none'; note: string };

const pad = (n: number) => String(n).padStart(2, '0');

/** "2026-12-17 16.40.05": sortable, and valid in a Windows file name (no colons). */
export function stamp(now: Date): string {
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(now.getHours())}.${pad(now.getMinutes())}.${pad(now.getSeconds())}`;
}

const IMAGE_EXT: Record<string, string> = {
  'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp', 'image/bmp': 'bmp',
};

const isImage = (f: File) => f.type.startsWith('image/');

/** Pasted images come named "image.png" (or nothing): give each a name that says what and when. */
function nameImages(images: File[], now: Date): File[] {
  return images.map((f, i) => {
    const ext = IMAGE_EXT[f.type] ?? 'png';
    const suffix = images.length > 1 ? ` (${i + 1})` : '';
    return new File([f], `Screenshot ${stamp(now)}${suffix}.${ext}`, { type: f.type || 'image/png', lastModified: now.getTime() });
  });
}

/** Rows of tab-separated cells with the same number of columns: what Excel, Sheets and Numbers copy. */
export function tableRows(text: string): number {
  const lines = text.replace(/\r\n?/g, '\n').replace(/\n+$/, '').split('\n');
  if (lines.length < 2) return 0;
  const widths = lines.map((l) => l.split('\t').length);
  const columns = widths[0];
  if (columns < 2) return 0;
  const matching = widths.filter((w) => w === columns).length;
  return matching / lines.length >= 0.8 ? lines.length : 0;
}

function textFile(text: string, name: string, type: string, now: Date): File {
  return new File([text], name, { type, lastModified: now.getTime() });
}

export function classifyClipboard(clip: ClipboardSnapshot, now: Date = new Date()): PasteDecision {
  const folderNote = clip.folders.length
    ? `Folders can't be pasted (${clip.folders.join(', ')}). Open the folder and copy the files inside.`
    : undefined;
  const others = clip.files.filter((f) => !isImage(f));
  const images = clip.files.filter(isImage);
  const text = clip.text;

  // Files from Explorer: upload them all (images among them keep their own names).
  if (others.length) return { kind: 'files', files: clip.files, reason: 'files', note: folderNote };

  // An image with no text is a screenshot or a copied picture. With text, it's Excel's picture of the cells.
  if (images.length && !text.trim()) {
    const named = images.every((f) => f.name && !/^image\.\w+$/i.test(f.name)) ? images : nameImages(images, now);
    return { kind: 'files', files: named, reason: 'image', note: folderNote };
  }

  if (folderNote && !text.trim()) return { kind: 'none', note: folderNote };

  const rows = tableRows(text);
  if (rows > TABLE_ROWS) {
    return { kind: 'files', reason: 'table', note: folderNote,
      files: [textFile(text, `Pasted table ${stamp(now)}.tsv`, 'text/tab-separated-values', now)] };
  }
  if (text.length > LONG_TEXT_CHARS) {
    return { kind: 'files', reason: 'long-text', note: folderNote,
      files: [textFile(text, `Pasted text ${stamp(now)}.txt`, 'text/plain', now)] };
  }
  return { kind: 'text' };
}

/** A snapshot of a paste event's clipboard. Reads everything synchronously: the data is gone after the event. */
export function readClipboard(data: DataTransfer | null): ClipboardSnapshot {
  if (!data) return { files: [], folders: [], text: '' };
  const folders: string[] = [];
  const files: File[] = [];
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind !== 'file') continue;
    const entry = (item as DataTransferItem & { webkitGetAsEntry?: () => FileSystemEntry | null }).webkitGetAsEntry?.();
    if (entry?.isDirectory) {
      folders.push(entry.name);
      continue;
    }
    const file = item.getAsFile();
    if (!file) continue;
    // A folder that the browser couldn't open as an entry: no type, no extension, no bytes.
    if (!file.size && !file.type && !/\.[^.\\/]+$/.test(file.name)) folders.push(file.name);
    else files.push(file);
  }
  if (!files.length && !folders.length && data.files?.length) files.push(...Array.from(data.files)); // `items` left empty
  return { files, folders, text: data.getData('text/plain') ?? '' };
}

/** Firefox passes only the first of several files copied in a file manager (Mozilla bug 864052). */
export function isFirefox(userAgent: string = typeof navigator === 'undefined' ? '' : navigator.userAgent): boolean {
  return /firefox\//i.test(userAgent) && !/seamonkey/i.test(userAgent);
}
