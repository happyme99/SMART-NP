# Rebuttal Studio v2

A local, Overleaf-style LaTeX editor: source on the left, PDF on the right, Codex and Claude in the sidebar.
It edits the `.tex`, `.bib` and `.md` files in the folder above this one.

```bash
python3 studio_v2/server.py            # http://localhost:8878
```

Python 3.11+ standard library only. The page loads CodeMirror and pdf.js from a CDN, so the browser needs internet access.
Compiling needs [`tectonic`](https://tectonic-typesetting.github.io) (or `latexmk`) on `PATH` or in `~/.local/bin`.
Documents that use `biblatex` also need `biber` 2.17, the version that matches tectonic's biblatex 3.17.

## What it does

- **Auto compile** after each save (turn off with the *Auto* checkbox); `Ctrl+S` compiles at once.
- **↓ PDF / ↓ ZIP** download the compiled PDF, or a zip that compiles on its own: the open `.tex`, the figures and
  bibliography it uses, and the PDF. Files from outside the folder are copied in and their paths rewritten.
  Other files, such as `review.md`, are not included. LaTeX comments stay in the source.
- **Warnings** for undefined references or citations and text that runs past the margin; click the status to list them.
- **Safe saves**: if another program changed the file, the save stops and asks which version to keep.
- `Ctrl+J` source → PDF, double-click PDF → source, `Ctrl+L` ask the assistant about the selection.
  `Ctrl+Z` undoes an assistant's edit while the page stays open.

## Why compiling is fast

Large PNGs were recompressed on every run, which took most of the time. Each PNG is now converted once, without loss, into
`.studio-v2-build/cache`, and the previous `.aux` is reused to skip a TeX pass. Delete `.studio-v2-build` to start clean.

## Tests

```bash
cd studio_v2 && for t in test_*.py; do python3 $t; done
```
