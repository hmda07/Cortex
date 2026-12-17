import subprocess
import sys
from pathlib import Path

base = Path(__file__).parent
result = subprocess.run(
    [sys.executable, '-m', 'pip', 'install', '-r', str(base / 'requirements.txt')],
    cwd=base,
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
)
(base / 'install.log').write_text(result.stdout + f'\nEXIT={result.returncode}\n', encoding='utf-8')
