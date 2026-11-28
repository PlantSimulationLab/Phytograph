// The app publishes its backend's address and token for `phytograph.Backend.attach_app()`
// (src/main/connectionFile.ts) and withdraws it on quit.
//
// One launch per test, by design (E2E rule 6's exception): what is under test is the
// app's own start and quit, and the check after quit must run before the helper's
// close() removes the profile folder the file lives in.
import { test, expect } from '@playwright/test';
import { access, readFile, rm, stat } from 'node:fs/promises';
import { join } from 'node:path';
import { launchApp } from './helpers/launchApp';

const exists = (p: string) => access(p).then(() => true, () => false);

test('the running app publishes its backend connection and withdraws it on quit', async () => {
  test.setTimeout(180_000);
  const ctx = await launchApp();
  const file = join(ctx.userDataDir, 'backend-connection.json');
  let quit = false;
  try {
    // Written once the backend is up, which launchApp has already waited for.
    await expect.poll(() => exists(file), { timeout: 30_000 }).toBe(true);
    const doc = JSON.parse(await readFile(file, 'utf8'));
    const info = await ctx.page.evaluate(() =>
      (window as unknown as { electronAPI: { backend: { getInfo(): Promise<{ url: string; token: string }> } } })
        .electronAPI.backend.getInfo());

    // The same backend and token the window itself uses...
    expect(doc.url).toBe(info.url);
    expect(doc.token).toBe(info.token);
    expect(doc.version).toBe(ctx.backendVersion);
    expect(doc.pid).toBe(ctx.app.process().pid);
    // ...readable by its owner only, since it holds the token...
    if (process.platform !== 'win32') expect((await stat(file)).mode & 0o777).toBe(0o600);
    // ...and a token the backend actually accepts (a wrong one is refused).
    const ok = await fetch(`${doc.url}/api/token-check`, { headers: { 'X-Phytograph-Token': doc.token } });
    expect(ok.status).toBe(200);
    const wrong = await fetch(`${doc.url}/api/token-check`, { headers: { 'X-Phytograph-Token': 'nope' } });
    expect(wrong.status).toBe(401);

    // Quit as a user does (nothing loaded, so no prompt), then look before close()
    // removes the profile: a file left behind would point a script at a dead port.
    const proc = ctx.app.process();
    const exited = new Promise<void>((resolve) => {
      if (proc.exitCode !== null) resolve();
      else proc.once('exit', () => resolve());
    });
    await ctx.app.close();
    await exited;
    quit = true;
    expect(await exists(file)).toBe(false);
  } finally {
    if (quit) {
      // The app is gone, and the helper's close() needs a live app handle; remove
      // what it would have removed (this launch's profile and octree cache).
      await rm(ctx.userDataDir, { recursive: true, force: true }).catch(() => {});
      await rm(ctx.octreeCacheRoot, { recursive: true, force: true }).catch(() => {});
    } else {
      await ctx.close();
    }
  }
});
