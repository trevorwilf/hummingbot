#!/bin/bash
# Retired. The API repository builds its own image now.
cat >&2 <<'EOF'
Build_hummingbot_api_nonkyc.sh is retired and did nothing. What replaced it:
  1. scripts/owner/build_engine_package.sh in this repository packs the code of the bot
  2. scripts/build_image.sh in the API repository builds the image of the API from that package
  The controllers are copied by sync_controllers.sh.
EOF
exit 1
