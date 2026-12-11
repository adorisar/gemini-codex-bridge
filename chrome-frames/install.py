"""Generate the unpacked Gemini extension for one bridge HTTPS origin."""

import argparse
import json
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

p = argparse.ArgumentParser()
p.add_argument("--origin", required=True)
p.add_argument("--chat", help="Enable automatic images by default in this one chat")
p.add_argument("--destination", type=Path, required=True)
args = p.parse_args()
origin = urlsplit(args.origin)
if (
    origin.scheme != "https"
    or not origin.hostname
    or origin.netloc != origin.hostname
    or origin.path not in ("", "/")
    or origin.query
    or origin.fragment
):
    p.error("Expected a dedicated HTTPS origin")
if args.chat and not re.fullmatch(r"/(?:u/\d+/)?app/[A-Za-z0-9_-]+", args.chat):
    p.error("Expected a Gemini chat path")
dest = args.destination.expanduser()
dest.mkdir(mode=0o700, parents=True, exist_ok=True)
public = "https://" + origin.netloc
manifest = {
    "manifest_version": 3,
    "name": "Gemini 成果收图",
    "version": "1.1.0",
    "minimum_chrome_version": "110",
    "description": "在指定的 Gemini 对话里接收本机 Codex 预览与任务状态。",
    "permissions": ["storage"],
    "host_permissions": [public + "/*"],
    "background": {"service_worker": "worker.js"},
    "action": {"default_popup": "popup.html", "default_title": "Gemini 成果收图"},
    "content_scripts": [
        {
            "matches": ["https://gemini.google.com/*"],
            "js": ["settings.js", "shared.js", "receive.js"],
            "run_at": "document_idle",
        }
    ],
}
(dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
(dest / "settings.js").write_text(
    "const FRAME_CONFIG = Object.freeze("
    + json.dumps({"origin": public, "defaultChat": args.chat})
    + ");\n"
)
for filename in ("shared.js", "worker.js", "receive.js", "popup.html", "popup.js"):
    shutil.copyfile(Path(__file__).with_name(filename), dest / filename)
print(dest)
