import os
from dotenv import load_dotenv

load_dotenv()

RADARR_URL = os.environ.get("RADARR_URL", "http://localhost:7878")
RADARR_API_KEY = os.environ.get("RADARR_API_KEY", "")

SONARR_URL = os.environ.get("SONARR_URL", "http://localhost:8989")
SONARR_API_KEY = os.environ.get("SONARR_API_KEY", "")

TAUTULLI_URL = os.environ.get("TAUTULLI_URL", "http://localhost:8181")
TAUTULLI_API_KEY = os.environ.get("TAUTULLI_API_KEY", "")

RADARR_PUBLIC_URL = os.environ.get("RADARR_PUBLIC_URL", "").rstrip("/")
SONARR_PUBLIC_URL = os.environ.get("SONARR_PUBLIC_URL", "").rstrip("/")
TAUTULLI_PUBLIC_URL = os.environ.get("TAUTULLI_PUBLIC_URL", "").rstrip("/")

# Optional: Maintainerr, to show which items are already queued for deletion
MAINTAINERR_URL = os.environ.get("MAINTAINERR_URL", "").rstrip("/")
MAINTAINERR_PUBLIC_URL = os.environ.get("MAINTAINERR_PUBLIC_URL", "").rstrip("/")

# Optional: Seerr (or Overseerr/Jellyseerr), to show who requested each title
SEERR_URL = os.environ.get("SEERR_URL", "").rstrip("/")
SEERR_API_KEY = os.environ.get("SEERR_API_KEY", "")
SEERR_PUBLIC_URL = os.environ.get("SEERR_PUBLIC_URL", "").rstrip("/")
