"""Self-check for the SyncTeX parser: python3 studio_v2/test_server.py"""
import gzip, tempfile
from pathlib import Path
import server

SAMPLE = """SyncTeX Version:1
Input:1:./rebutal.tex
Output:pdf
Magnification:1000
Unit:1
X Offset:0
Y Offset:0
Content:
{1
[1,10:0,0:39158276,55380369,0
h1,20:4736286,10000000:30000000,655360,0
x1,21:4736286,12000000
}1
{2
h1,40:4736286,20000000:30000000,655360,0
}2
"""
with tempfile.TemporaryDirectory() as d:
    server.BUILD = Path(d)
    with gzip.open(Path(d) / "rebutal.synctex.gz", "wt") as f:
        f.write(SAMPLE)
    bp = lambda sp: sp / 65536 * 72 / 72.27
    r = server.sync_forward("rebutal", "rebutal.tex", 21)
    assert r["page"] == 1 and abs(r["y"] - bp(12000000)) < 1e-6, r
    assert server.sync_forward("rebutal", "rebutal.tex", 35)["page"] == 2  # nearest following line
    assert server.sync_inverse("rebutal", 2, 100, bp(20000000) - 2) == {"file": "rebutal.tex", "line": 40}
    assert server.sync_inverse("rebutal", 1, 100, bp(10000000))["line"] == 20
    assert server.parse_errors("./rebutal.tex:12: Undefined control sequence")[0]["line"] == 12
print("ok")
