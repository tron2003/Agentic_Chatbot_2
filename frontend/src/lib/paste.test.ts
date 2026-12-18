import { describe, expect, it } from 'vitest';
import { classifyClipboard, isFirefox, LONG_TEXT_CHARS, readClipboard, stamp, tableRows, TABLE_ROWS, type ClipboardSnapshot } from './paste';

const now = new Date(2026, 11, 17, 16, 40, 5);
const file = (name: string, type: string, body = 'x') => new File([body], name, { type });
const clip = (patch: Partial<ClipboardSnapshot>): ClipboardSnapshot => ({ files: [], folders: [], text: '', ...patch });
const names = (d: ReturnType<typeof classifyClipboard>) => (d.kind === 'files' ? d.files.map((f) => f.name) : []);

describe('classifyClipboard', () => {
  it('uploads files copied in a file manager, all of them, with their own names', () => {
    const d = classifyClipboard(clip({ files: [file('report.pdf', 'application/pdf'), file('chart.png', 'image/png')] }), now);
    expect(d.kind === 'files' && d.reason).toBe('files');
    expect(names(d)).toEqual(['report.pdf', 'chart.png']);
  });

  it('names a screenshot after the time, and numbers several', () => {
    expect(names(classifyClipboard(clip({ files: [file('image.png', 'image/png')] }), now)))
      .toEqual(['Screenshot 2026-12-17 16.40.05.png']);
    expect(names(classifyClipboard(clip({ files: [file('image.png', 'image/png'), file('', 'image/jpeg')] }), now)))
      .toEqual(['Screenshot 2026-12-17 16.40.05 (1).png', 'Screenshot 2026-12-17 16.40.05 (2).jpg']);
  });

  it("keeps the text and drops the picture Excel puts next to copied cells", () => {
    const d = classifyClipboard(clip({ files: [file('image.png', 'image/png')], text: 'region\tamount\nNorth\t120' }), now);
    expect(d.kind).toBe('text');
  });

  it('turns a big pasted table into a .tsv the spreadsheet tools can calculate on', () => {
    const rows = ['region\tamount', ...Array.from({ length: TABLE_ROWS }, (_, i) => `R${i}\t${i}`)].join('\r\n');
    const d = classifyClipboard(clip({ text: rows }), now);
    expect(d.kind === 'files' && d.reason).toBe('table');
    expect(names(d)).toEqual(['Pasted table 2026-12-17 16.40.05.tsv']);
    // 20 rows or fewer stay in the box
    const small = ['a\tb', ...Array.from({ length: TABLE_ROWS - 1 }, () => '1\t2')].join('\n');
    expect(classifyClipboard(clip({ text: small }), now).kind).toBe('text');
  });

  it('turns long text into a .txt file and pastes short text as usual', async () => {
    const long = 'word '.repeat(LONG_TEXT_CHARS / 5 + 1);
    const d = classifyClipboard(clip({ text: long }), now);
    expect(names(d)).toEqual(['Pasted text 2026-12-17 16.40.05.txt']);
    expect(d.kind === 'files' && (await d.files[0].text())).toBe(long);
    expect(classifyClipboard(clip({ text: 'what does this error mean?' }), now)).toEqual({ kind: 'text' });
  });

  it('refuses folders with a note, and still uploads the files next to them', () => {
    expect(classifyClipboard(clip({ folders: ['invoices'] }), now)).toEqual({
      kind: 'none', note: "Folders can't be pasted (invoices). Open the folder and copy the files inside.",
    });
    const d = classifyClipboard(clip({ folders: ['invoices'], files: [file('a.pdf', 'application/pdf')] }), now);
    expect(d.kind === 'files' && d.note).toMatch(/Folders can't be pasted/);
    expect(names(d)).toEqual(['a.pdf']);
  });

  it('does nothing special with an empty clipboard', () => {
    expect(classifyClipboard(clip({}), now)).toEqual({ kind: 'text' });
  });
});

describe('helpers', () => {
  it('counts table rows only when the columns line up', () => {
    expect(tableRows('a\tb\n1\t2\n3\t4\n')).toBe(3);
    expect(tableRows('one line\twith a tab')).toBe(0);
    expect(tableRows('prose with\na tab\there')).toBe(0);
  });

  it('stamps times without colons, so the name is valid on Windows', () => {
    expect(stamp(now)).toBe('2026-12-17 16.40.05');
  });

  it('spots Firefox, which pastes only the first of several files', () => {
    expect(isFirefox('Mozilla/5.0 (Windows NT 10.0; rv:146.0) Gecko/20100101 Firefox/146.0')).toBe(true);
    expect(isFirefox('Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/143.0 Safari/537.36 Edg/143.0')).toBe(false);
  });

  it('reads files, folders and text from a paste event synchronously', () => {
    const items = [
      { kind: 'file', getAsFile: () => file('a.pdf', 'application/pdf'), webkitGetAsEntry: () => ({ isDirectory: false, name: 'a.pdf' }) },
      { kind: 'file', getAsFile: () => new File([], 'invoices'), webkitGetAsEntry: () => ({ isDirectory: true, name: 'invoices' }) },
      { kind: 'file', getAsFile: () => new File([], 'Drafts'), webkitGetAsEntry: () => null }, // entry unavailable on paste
      { kind: 'string', getAsFile: () => null },
    ];
    const data = { items, files: [], getData: (t: string) => (t === 'text/plain' ? 'hello' : '') } as unknown as DataTransfer;
    const snap = readClipboard(data);
    expect(snap.files.map((f) => f.name)).toEqual(['a.pdf']);
    expect(snap.folders).toEqual(['invoices', 'Drafts']);
    expect(snap.text).toBe('hello');
    expect(readClipboard(null)).toEqual({ files: [], folders: [], text: '' });
  });
});
