"""Find the local files a .tex document needs, and pack them into a self-contained zip."""
import io
import re
import zipfile
from pathlib import Path

COMMENT = re.compile(r"(?<!\\)%.*")
EXPLICIT = re.compile(r"\{\s*([^{}#\\]+\.(?:png|jpe?g|pdf|eps|bib|bst|sty|cls|tex))\s*\}", re.I)
COMMAND = re.compile(
    r"\\(includegraphics|input|include|bibliographystyle|bibliography|addbibresource|usepackage|RequirePackage|documentclass)"
    r"\*?\s*(?:\[[^\]]*\])?\s*\{([^{}#\\]+)\}")
GRAPHICSPATH = re.compile(r"\\graphicspath\s*\{((?:\s*\{[^{}]*\})+)\s*\}")
IMAGES = (".pdf", ".png", ".jpg", ".jpeg", ".eps")
EXTENSIONS = {"includegraphics": IMAGES, "input": (".tex",), "include": (".tex",), "bibliography": (".bib",),
              "addbibresource": (".bib",), "bibliographystyle": (".bst",), "usepackage": (".sty",),
              "RequirePackage": (".sty",), "documentclass": (".cls",)}
MUST_EXIST = {"includegraphics", "input", "include", "bibliography", "addbibresource"}


def tex_deps(root, name):
    """Return ({reference as written: file}, [references that do not exist]).

    Only files inside the project (the parent of root) are followed.
    """
    root = Path(root).resolve()
    deps, missing, folders = {}, [], [root]
    todo, seen = [root / name], set()

    def find(ref, extensions):
        for folder in folders:
            for ext in ("", *extensions):
                p = (folder / (ref + ext)).resolve()
                if p.is_file() and p.is_relative_to(root.parent):
                    return p
        return None

    while todo:
        source = todo.pop()
        if source in seen:
            continue
        seen.add(source)
        text = COMMENT.sub("", source.read_text(encoding="utf-8", errors="replace"))
        for group in GRAPHICSPATH.findall(text):
            folders += [root / d for d in re.findall(r"\{([^{}]*)\}", group)]
        refs = [("", r) for r in EXPLICIT.findall(text)]
        for command, value in COMMAND.findall(text):
            refs += [(command, r) for r in (value.split(",") if command != "includegraphics" else [value])]
        for command, ref in refs:
            ref = ref.strip()
            if not ref or ref in deps:
                continue
            path = find(ref, EXTENSIONS.get(command, ()))
            if path:
                deps[ref] = path
                if path.suffix in (".tex", ".sty", ".cls"):
                    todo.append(path)
            elif command in MUST_EXIST and ref not in missing:
                missing.append(ref)
    return deps, missing


def make_zip(root, name, extra=()):
    """Zip a document and what it needs. References that leave root are moved to the top level and rewritten."""
    root = Path(root).resolve()
    main = root / name
    deps, missing = tex_deps(root, name)
    arcnames, renamed = {main: name}, {}
    # Files inside root keep their names, so place them first.
    for ref, path in sorted(deps.items(), key=lambda d: not d[1].is_relative_to(root)):
        if path not in arcnames:
            arc = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name
            stem, n = arc, 1
            while arc in arcnames.values():
                n += 1
                arc = f"{n}_{stem}"
            arcnames[path] = arc
        if not path.is_relative_to(root):
            renamed[ref] = arcnames[path]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for path, arc in arcnames.items():
            data = path.read_bytes()
            if path.suffix == ".tex":
                for ref, new in renamed.items():
                    data = data.replace(b"{" + ref.encode() + b"}", b"{" + new.encode() + b"}")
            z.writestr(arc, data)
        for path in extra:
            if path.name not in arcnames.values():
                z.write(path, path.name)
    return buffer.getvalue(), missing
