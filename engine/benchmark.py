"""Compare JSON-lines engines on the same synthetic invoices (Windows)."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile


def synthetic(count):
    return [
        dict(id=f"inv{i}", number=f"{i:020}", seller="教学供应商", state="recognized",
             complete=True, total_net="50.00", total_tax="0.50", total_gross="50.50",
             items=[dict(id=f"i{i}-{j}", name="模拟材料", unit="个", quantity="2", net="10.00", tax="0.10")
                    for j in range(5)])
        for i in range(count)
    ]


def call(proc, op, **kwargs):
    start = time.perf_counter()
    proc.stdin.write((json.dumps(dict(op=op, **kwargs)) + "\n").encode())
    proc.stdin.flush()
    while data := proc.stdout.readline():
        elapsed = time.perf_counter() - start
        msg = json.loads(data)
        if "error" in msg:
            raise RuntimeError(msg["error"])
        if "result" in msg:
            return round(elapsed * 1000, 1), len(data)
    raise RuntimeError("engine terminated")


def sample(proc, commands):
    results = [call(proc, **args) for args in commands]
    times = [row[0] for row in results]
    return round(statistics.median(times), 1), times[0], max(times), results[-1][1]


def run(proc, root):
    print("milliseconds (median, first, max, last response bytes)")
    print("startup and settings ms", call(proc, "settings")[0], flush=True)
    for count in (10, 50, 200):
        folder = root / str(count)
        folder.mkdir()
        data = dict(version=3, invoices=synthetic(count))
        (folder / "project.json").write_text(json.dumps(data), encoding="utf8")
        print(count, "open", call(proc, "open", path=str(folder)), flush=True)
        for action, commands in [
            ("step", [dict(op="step", step=1+(n % 2)) for n in range(6)]),
            ("state", [dict(op="state")]*5),
            ("edit", [dict(op="item", id="inv0", item="i0-0",
                           values=dict(page=1, quantity=str(n+2))) for n in range(5)]),
            ("save", [dict(op="save")]*5),
        ]:
            print(count, action, sample(proc, commands), flush=True)
    with zipfile.ZipFile(Path(__file__).resolve().parents[1] / "desktop/Trial.zip") as archive:
        pdf = root / "demo.pdf"
        pdf.write_bytes(archive.read("练习素材/待导入发票/芯片.pdf"))
    print("repeated PDF", sample(proc, [dict(op="image", path=str(pdf), page=0)]*5), flush=True)


if __name__ == "__main__":
    exe = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="invoice-bench-") as temp:
        engine = subprocess.Popen([str(exe)], env=dict(os.environ, LOCALAPPDATA=temp),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            run(engine, Path(temp))
        finally:
            engine.stdin.close()
            engine.wait(timeout=20)
