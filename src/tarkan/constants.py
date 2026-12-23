"""Values shared by the whole CLI."""

import os
from pathlib import Path

# The user's tarkan directory: agents, own blocks, config.yaml and var/.
HOME = Path(os.environ.get("TARKAN_HOME") or Path.home() / ".tarkan")
