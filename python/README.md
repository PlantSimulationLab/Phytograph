# phytograph (Python)

A headless scripting API for [Phytograph](https://plantsimulationlab.github.io/Phytograph/).
It needs only `httpx` and `numpy`. The processing itself runs in the backend that the
installed Phytograph app ships with.

```python
import phytograph as pg

with pg.Backend(progress=True) as be:
    cloud = be.open("plot.laz")
    cloud.crop([0, 0, -5], [20, 20, 40])
    cloud.export("plot-cropped.laz")
```

```bash
pip install phytograph
```

The desktop app doesn't need to be installed. On first use the package downloads the
matching processing engine (about 400 MB, verified, cached per user). Run
`python -m phytograph download` to fetch it ahead of time. If a Phytograph app of the
same version is installed, its engine is used instead. See
[Scripting with Python](https://plantsimulationlab.github.io/Phytograph/guide/scripting/) for
the user guide, and `docs/docs/developers/architecture/scripting-client.md` for how it works.

**AI coding agents.** The package ships an agent skill that matches its version.
The most reliable way to give it to an agent is to run `python -m phytograph agent-files`
in your project: it writes an `AGENTS.md` (and a `CLAUDE.md` that imports it), which
Claude Code, Codex and Cursor read at the start of every session. Alternatively,
`python -m phytograph skills install` copies the skill into `.claude/skills/`, and
`uvx library-skills` finds it at `phytograph/.agents/skills/` in the installed package.

Run the tests with `npm run test:python` from the repo root. They launch a real backend.
