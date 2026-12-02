from pathlib import Path
import sys

SERVICE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVICE_ROOT.parents[1]

for path in (
    SERVICE_ROOT,
    REPO_ROOT / "bobogen-protocol" / "src",
    REPO_ROOT / "bobogen-service-kit" / "src",
):
    text = str(path)
    if text in sys.path:
        sys.path.remove(text)
    sys.path.insert(0, text)
