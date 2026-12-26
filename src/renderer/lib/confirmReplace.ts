import { joinExportPath } from './crownExport';

/**
 * Asking before an export replaces files.
 *
 * A save dialog asks for the one file it names. An export of several files asks
 * for a FOLDER, and the OS then says nothing about what is already in it, so
 * every folder export has to ask for itself.
 */
export interface ReplacePrompt {
  type: 'warning';
  title: string;
  message: string;
  detail: string;
  buttons: string[];
  defaultId: number;
  cancelId: number;
}

/** The question for `files`; `originals` are those an open scan was imported from. */
export function replacePrompt(files: string[], originals: string[] = []): ReplacePrompt {
  const shown = (names: string[]) => names.slice(0, 5).join(', ')
    + (names.length > 5 ? ` and ${names.length - 5} more` : '');
  const one = files.length === 1;
  return {
    type: 'warning',
    title: 'Export',
    message: one ? `"${files[0]}" already exists. Replace it?`
      : `${files.length} files already exist. Replace them?`,
    detail: (one ? '' : `${shown(files)}.\n\n`)
      + (originals.length > 0
        ? `${shown(originals)} ${originals.length === 1 ? 'is a file' : 'are files'} an open scan was imported from. `
        : '')
      + 'Replacing cannot be undone.',
    buttons: ['Replace', 'Cancel'],
    defaultId: 1,
    cancelId: 1,
  };
}

/** Ask about `files`. True only when the user chose Replace. */
export async function askToReplace(files: string[], originals: string[] = []): Promise<boolean> {
  const answer = await window.electronAPI?.dialog.messageBox(replacePrompt(files, originals));
  return answer?.response === 0;
}

/** Ask before writing `names` into `dir`, if any are already there. True to go on. */
export async function confirmReplaceInFolder(dir: string, names: string[]): Promise<boolean> {
  const unique = [...new Set(names)];
  const there = await Promise.all(
    unique.map((name) => window.electronAPI?.fs.exists(joinExportPath(dir, name)) ?? false));
  const existing = unique.filter((_, i) => there[i]);
  return existing.length === 0 || askToReplace(existing);
}
