// Keep BACKEND_VERSION in sync with backend-api/main.py BACKEND_VERSION.
// Bump when backend changes require users to receive a new build.
export const EXPECTED_BACKEND_VERSION = '0.101.0';

// Backend port. Historically fixed; now chosen dynamically per app instance by
// the main process (src/main/backend.ts findFreePort/resolvePort) so concurrent
// dev sessions, E2E runs, and co-developed apps never collide on one port. This
// constant is only the standalone-launch fallback (backend_wrapper.py default
// and the renderer's pre-getInfo default in backendApi.ts). The real port flows
// renderer←getInfo IPC←main, and main→backend via PHYTOGRAPH_BACKEND_PORT.
export const BACKEND_PORT_PROD = 8008;
// Renderer dev-server fallback. scripts/dev.mjs picks a free port per session
// and passes it via PHYTOGRAPH_RENDERER_PORT; this is the bare-`electron .` default.
export const RENDERER_DEV_PORT = 1427;

// Smallest "Memory budget (MB)" setting the app honors. Below this the figure is
// almost certainly gigabytes typed into a megabytes field: 15 (issue #11) cut every
// leaf-area inversion into many blocks and queued all other heavy work. Settings
// refuses to save less, and both backend launch paths ignore a smaller stored value
// (src/main/backend.ts, and scripts/dev.mjs, which cannot import this file).
export const MIN_MEMORY_BUDGET_MB = 1024;

// GitHub repository — base for the "Phytograph on GitHub" link and the
// pre-filled new-issue URL used by the in-app feedback dialog.
export const REPO_URL = 'https://github.com/PlantSimulationLab/phytograph';

// Published MkDocs site (docs/ → GitHub Pages via .github/workflows/docs.yml).
// Base for the "Phytograph Documentation" Help-menu link.
export const DOCS_URL = 'https://plantsimulationlab.github.io/Phytograph/';

// Destination for the "Continue without a GitHub account" feedback path.
export const FEEDBACK_EMAIL = 'baileylabshared@gmail.com';

// Lowercase, dot-less extensions Phytograph can import. Shared by: the OS
// file-association registration (package.json build.fileAssociations), the
// main-process "Open With" guard (src/main/main.ts isImportablePath), and any
// renderer filtering.
//
// Must agree with package.json's fileAssociations and with POINT_CLOUD_FORMATS
// in src/renderer/lib/pointCloudParsers.ts (plus Helios scan 'xml'). That is no
// longer a promise in prose: pointCloudParsers.test.ts ASSERTS it, because
// keeping these in step by hand failed twice — 'ptx', then '.ascii'.
export const IMPORTABLE_EXTENSIONS = [
  // point clouds
  'las', 'laz', 'e57', 'ptx', 'ply', 'pcd', 'xyz', 'txt', 'csv', 'pts', 'asc', 'ascii',
  // PyTorch tensor dict (Pointcept / Point Transformer datasets)
  'pth',
  // meshes (ply already listed)
  'obj', 'stl',
  // skeletons
  'json',
  // Helios scan XML
  'xml',
] as const;

// A Phytograph project. Opened, not imported: the OS routes (double-click,
// Open With, a launch argument) and a drop onto the window send it to File →
// Open Project, which replaces the scene. Kept out of IMPORTABLE_EXTENSIONS,
// whose members all feed the importer.
export const PROJECT_EXTENSION = 'phyto';

export function isProjectPath(p: string): boolean {
  return p.toLowerCase().endsWith(`.${PROJECT_EXTENSION}`);
}
