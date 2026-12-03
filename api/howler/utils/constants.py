import os
import sys

TESTING = os.getenv("TESTING", "false").lower() in ["true", "1", "yes"] or "pytest" in sys.modules
DEBUG_FORCE_REFRESH = os.getenv("DEBUG_FORCE_REFRESH", "false").lower() in ["true", "1", "yes"] or TESTING

# Defaults for core.ai.lucene, which administrators can override in config.yml
AI_LUCENE_MAX_ATTEMPTS = 3
AI_LUCENE_MAX_PROMPT_CHARS = 2000
AI_LUCENE_MAX_ERROR_CHARS = 1000
AI_LUCENE_TIMEOUT_SECONDS = 60
