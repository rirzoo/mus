"""Run every tests/test_*.py at once, each in its own process: python3 tests/run.py"""
import subprocess
import sys
import time
from pathlib import Path

here = Path(__file__).parent
t = time.time()
procs = {f.name: subprocess.Popen([sys.executable, f], cwd=here.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
         for f in sorted(here.glob("test_*.py"))}
bad = 0
for name, p in procs.items():
    out, _ = p.communicate()
    print(f"{'ok  ' if p.returncode == 0 else 'FAIL'} {name}" + ("" if p.returncode == 0 else "\n" + out))
    bad += p.returncode != 0
print(f"{len(procs) - bad} of {len(procs)} passed in {time.time() - t:.1f} s")
sys.exit(bool(bad))
