import os
from dotenv import load_dotenv

load_dotenv()


class Settings:
    # DeepSeek web login (used for the one-time browser auto-login).
    DEEPSEEK_EMAIL = os.getenv("DEEPSEEK_EMAIL")
    DEEPSEEK_PASSWORD = os.getenv("DEEPSEEK_PASSWORD")

    # Browser / login timeouts (seconds).
    BROWSER_LAUNCH_TIMEOUT = int(os.getenv("BROWSER_LAUNCH_TIMEOUT", 30))
    CHALLENGE_TIMEOUT = int(os.getenv("CHALLENGE_TIMEOUT", 120))
    LOGIN_TIMEOUT = int(os.getenv("LOGIN_TIMEOUT", 90))

    # User-agent for the persistent Chromium profile.
    DEFAULT_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )


settings = Settings()
