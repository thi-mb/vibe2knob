#!/usr/bin/env bash
# Refresh the vendored AbletonOSC (live_bridge/vendor/AbletonOSC) at a pinned commit.
#   scripts/vendor-abletonosc.sh <commit>
# Then set ABLETONOSC_COMMIT in live_bridge/remote_script.py and the commit in NOTICE, and
# check the reads on a real Live (scripts/probe_session_view.py, python3 -m live_bridge).
set -euo pipefail
cd "$(dirname "$0")/.."
commit="${1:?usage: scripts/vendor-abletonosc.sh <commit>}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
git clone --quiet https://github.com/ideoforms/AbletonOSC "$tmp/AbletonOSC"
git -C "$tmp/AbletonOSC" checkout --quiet "$commit"
dest=live_bridge/vendor/AbletonOSC
cp "$dest/vibe2knob_api.py" "$tmp/AbletonOSC/"
python3 - "$tmp/AbletonOSC/manager.py" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
manager = path.read_text()
imports = "from . import abletonosc\n"
guard = "        with self.component_guard():"
if manager.count(imports) != 1 or manager.count(guard) != 1:
    raise SystemExit("Review the AbletonOSC manager before reinstalling the write extension.")
manager = manager.replace(imports, imports + "from . import vibe2knob_api\n")
register = (
    "        vibe2knob_api.register(self.osc_server, "
    "lambda: Live.Application.get_application().get_document())\n\n"
)
path.write_text(manager.replace(guard, register + guard))
PY
rm -rf "$dest" && mkdir -p "$dest"
# Only what Live runs, plus the license and README.
cp -r "$tmp"/AbletonOSC/{__init__.py,manager.py,vibe2knob_api.py,abletonosc,pythonosc,LICENSE.md,README.md} "$dest/"
echo "Vendored AbletonOSC $(git -C "$tmp/AbletonOSC" rev-parse HEAD) in $dest"
