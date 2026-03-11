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
