import subprocess
import sys

result = subprocess.run([sys.executable, "-m", "pip", "install", "cryptography>=43.0.0"], text=True, capture_output=True)
print(result.stdout)
print(result.stderr)
raise SystemExit(result.returncode)
