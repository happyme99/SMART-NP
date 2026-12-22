"""Compile, download and save checks. Uses a temporary project; needs tectonic only for the compile tests."""
import http.client
import io
import json
import os
import shutil
import struct
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from pathlib import Path

import server
from texdeps import make_zip, tex_deps


def png(path, size=300):
    """Write an incompressible RGBA image, large enough to go through the image cache."""
    rows = b"".join(b"\0" + os.urandom(size * 4) for _ in range(size))
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class StudioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project/paper"
        (self.root / "figs").mkdir(parents=True)
        (self.root.parent / "results").mkdir()
        old = server.ROOT, server.BUILD
        self.addCleanup(lambda: (setattr(server, "ROOT", old[0]), setattr(server, "BUILD", old[1])))
        server.ROOT, server.BUILD = self.root, self.root / ".build"

    def write(self, name, text):
        (self.root / name).write_text(text)

    def serve(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.port = httpd.server_port

    def request(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request(method, path, json.dumps(body) if body is not None else None, headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if r.getheader("Content-Type") == "application/json" else data

    def test_zip_is_self_contained(self):
        png(self.root / "figs/a.png")
        png(self.root.parent / "results/plot.png")
        (self.root / "plot.png").write_bytes(b"different file, same name")
        self.write("refs.bib", "")
        self.write("review.md", "private notes")
        self.write("figure.pdf", "not used by \\begin{figure}")
        self.write("sub.tex", r"\includegraphics{plot.png}")
        self.write("m.tex", "\\begin{figure}\\includegraphics[width=1cm]{figs/a}\\end{figure}\\input{sub}\n"
                   "\\safe{../results/plot.png}\\bibliography{refs}\\input{gone}\n% \\input{commented}\n"
                   "\\input{../../../outside}")
        data, missing = make_zip(self.root, "m.tex")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertEqual(set(z.namelist()), {"m.tex", "sub.tex", "figs/a.png", "refs.bib", "plot.png", "2_plot.png"})
            text = z.read("m.tex").decode() + z.read("sub.tex").decode()
            self.assertNotIn("results/plot.png", text)
            outside = text.split("\\safe{")[1].split("}")[0]
            self.assertEqual(z.read(outside), (self.root.parent / "results/plot.png").read_bytes())
            inside = text.split("\\includegraphics{")[1].split("}")[0]
            self.assertEqual(z.read(inside), (self.root / "plot.png").read_bytes())
        self.assertEqual(sorted(missing), ["../../../outside", "gone"])

    def test_save_refuses_to_overwrite_newer_file(self):
        self.serve()
        self.write("m.tex", "original")
        _, opened = self.request("GET", "/api/file?path=m.tex")
        time.sleep(0.05)  # file times have a resolution of a few milliseconds
        self.write("m.tex", "edited elsewhere")
        status, reply = self.request("PUT", "/api/file?path=m.tex", {"text": "mine", "base": opened["mtime"]})
        self.assertEqual((status, reply["conflict"]), (409, True))
        self.assertEqual((self.root / "m.tex").read_text(), "edited elsewhere")
        status, saved = self.request("PUT", "/api/file?path=m.tex", {"text": "mine", "base": reply["mtime"]})
        self.assertEqual(status, 200)
        self.assertEqual(saved["mtime"], (self.root / "m.tex").stat().st_mtime)
        self.assertEqual((self.root / "m.tex").read_text(), "mine")

    def test_other_sites_and_bad_input_are_refused(self):
        self.serve()
        self.write("m.tex", "x")
        for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "evil.example"},
                        {"Origin": "http://localhost:1"}):
            self.assertEqual(self.request("POST", "/api/claude", {"prompt": "x"}, headers)[0], 403, headers)
        self.assertEqual(self.request("GET", "/api/file?path=m.tex", None, {"Host": "evil.example"})[0], 403)
        own = f"127.0.0.1:{self.port}"
        self.assertEqual(self.request("PUT", "/api/file?path=n.tex", {"text": "y"}, {"Origin": f"http://{own}"})[0], 200)
        for method, path, body in (("POST", "/api/compile", []), ("POST", "/api/claude", {}), ("PUT", "/api/file?path=m.tex", {}),
                                   ("GET", "/api/file?path=../../x", None), ("GET", "/api/zip?file=../m.tex", None),
                                   ("GET", "/api/zip?file=none.tex", None)):
            self.assertEqual(self.request(method, path, body)[0], 400, path)
        (self.root / "latin.tex").write_bytes(b"\xe9")  # would be damaged by a save, so it must not open
        self.assertEqual(self.request("GET", "/api/file?path=latin.tex")[0], 400)

    def test_warnings(self):
        log = ("LaTeX Warning: Reference `fig:x' on page 1 undefined on input line 12.\n"
               "Package natbib Warning: Citation `k' on page 1 undefined on input line 5.\n"
               "Overfull \\hbox (50.06pt too wide) in paragraph at lines 891--915\n"
               "Overfull \\hbox (0.3pt too wide) in paragraph at lines 1--2\n")
        self.assertEqual([(w["line"], w["msg"]) for w in server.parse_warnings(log, "m.tex")],
                         [(12, "Undefined reference: fig:x"), (5, "Undefined citation: k"),
                          (891, "Text runs 50pt past the margin")])

    @unittest.skipUnless(shutil.which("tectonic"), "needs tectonic")
    def test_compile_cache_errors_and_recovery(self):
        png(self.root / "figs/a_b.png")
        body = "\\documentclass{article}\\usepackage{graphicx}\\begin{document}\n%s\n\\includegraphics{figs/a_b.png}\\includegraphics{figs/a_b}\\end{document}"
        self.write("m.tex", body % "ok")
        r = server.compile_tex("m.tex")
        self.assertTrue(r["ok"], r["log"])
        cached = list((server.BUILD / "cache").glob("studio-*.pdf"))
        self.assertEqual(len(cached), 1)
        self.assertIn(cached[0].stem, (server.BUILD / "m.log").read_text().replace("\n", ""))
        self.write("m.tex", body % "\\badcommand")
        r = server.compile_tex("m.tex")
        self.assertFalse(r["ok"])
        self.assertEqual([(e["file"], e["line"]) for e in r["errors"]], [("m.tex", 2)])
        # A broken helper file from an earlier run must not fail a correct document.
        self.write("m.tex", body % "ok")
        (server.BUILD / "m.aux").write_text("\\relax\n\\removedcommand{x}\n")
        r = server.compile_tex("m.tex")
        self.assertTrue(r["ok"], r["log"][-3000:])
        # The zip compiles on its own and carries the current PDF.
        data, _ = server.source_zip("m.tex")
        with tempfile.TemporaryDirectory() as d:
            zipfile.ZipFile(io.BytesIO(data)).extractall(d)
            self.assertTrue((Path(d) / "m.pdf").exists())
            server.ROOT, server.BUILD = Path(d).resolve(), Path(d).resolve() / ".build"
            self.assertTrue(server.compile_tex("m.tex")["ok"])


if __name__ == "__main__":
    unittest.main()
