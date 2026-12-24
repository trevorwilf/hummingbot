#!/bin/bash
# Retired. It built both images at once and then copied the controllers to both stacks.
cat >&2 <<'EOF'
build_hummingbot.sh is retired and did nothing. What replaced it:
  the image of the bot:   build_hummingbot_nonkyc.sh
  the controllers:        sync_controllers.sh, once for each stack
  the image of the API:   scripts/owner/build_engine_package.sh here, then
                          scripts/build_image.sh in the API repository
Each of them explains its arguments with --help.
EOF
exit 1
