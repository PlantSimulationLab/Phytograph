import { afterEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { confirmReplaceInFolder, replacePrompt } from './confirmReplace';

function stubApi(existing: string[], response: number) {
  const messageBox = vi.fn(async (_opts: { message: string; detail: string }) => ({ response }));
  vi.stubGlobal('window', { electronAPI: {
    fs: { exists: async (p: string) => existing.includes(p) }, dialog: { messageBox },
  } });
  return messageBox;
}
afterEach(() => vi.unstubAllGlobals());

describe('confirmReplaceInFolder', () => {
  it('goes ahead without asking when nothing is in the way', async () => {
    const box = stubApi(['/out/other.tif'], 1);
    expect(await confirmReplaceInFolder('/out', ['a.tif', 'b.tif'])).toBe(true);
    expect(box).not.toHaveBeenCalled();
  });

  it('asks once, naming only the files in the way, and obeys the answer', async () => {
    for (const [response, go] of [[0, true], [1, false]] as const) {
      const box = stubApi(['C:\\out\\b.tif', 'C:\\out\\c.tif'], response);
      expect(await confirmReplaceInFolder('C:\\out', ['a.tif', 'b.tif', 'c.tif', 'c.tif'])).toBe(go);
      expect(box).toHaveBeenCalledTimes(1);
      expect(box.mock.calls[0][0].message).toBe('2 files already exist. Replace them?');
      expect(box.mock.calls[0][0].detail).toContain('b.tif, c.tif.');
    }
  });

  it('says when a file is one an open scan came from, and defaults to Cancel', () => {
    const p = replacePrompt(['bean.xyz'], ['bean.xyz']);
    expect(p.message).toBe('"bean.xyz" already exists. Replace it?');
    expect(p.detail).toContain('bean.xyz is a file an open scan was imported from.');
    expect(p.buttons[p.defaultId]).toBe('Cancel');
  });
});

it('every export that picks a folder in the viewer asks before replacing', () => {
  const src = readFileSync(join(__dirname, '../components/PointCloudViewer.tsx'), 'utf-8');
  const picks = [...src.matchAll(/directory: true/g)].map((m) => m.index!);
  expect(picks.length).toBeGreaterThan(3);
  for (const at of picks) {
    expect(src.slice(at, at + 5000), src.slice(at, at + 90))
      .toMatch(/confirmReplaceInFolder\(|askToReplace\(/);
  }
});
