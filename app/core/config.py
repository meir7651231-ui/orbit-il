"""Application settings. Everything comes from environment variables (see .env.example).

No secrets live in the repository. Defaults are safe for local development with
PROVIDER_MODE=mock only; production refuses to start with the development secret.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import ClassVar

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
DEV_SECRET = "dev-only-not-a-secret"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- general ---
    APP_ENV: str = "development"            # development | test | production
    BRAND_NAME: str = "ועדי"
    BASE_URL: str = "http://localhost:8000"
    PRIVACY_NOTICE_URL: str = "http://localhost:8000/privacy"
    TIMEZONE: str = "Asia/Jerusalem"
    SECRET_KEY: str = DEV_SECRET            # signs session cookies and OTP hashes

    # --- providers ---
    PROVIDER_MODE: str = "mock"             # mock | live
    ALLOW_MOCK_IN_PRODUCTION: bool = False  # mock mode opens /mock/* and unsigned webhooks

    # --- storage ---
    DATABASE_URL: str = "sqlite:///var/app.db"
    VAR_DIR: str = "var"                    # outbox.jsonl, mock provider state
    FILES_DIR: str = "var/files"            # uploaded and generated files (local disk)
    LEGAL_DIR: str = "01-legal"             # legal templates and fields.json

    # --- scheduler ---
    SCHEDULER_ENABLED: bool = False         # the web process starts APScheduler when true

    # --- proactive messaging window (plan 5.4) ---
    QUIET_START_HOUR: int = 21              # no proactive messages from this hour...
    QUIET_END_HOUR: int = 8                 # ...until this hour (local time)
    SHABBAT_EVE_START_HOUR: int = 14        # Friday / holiday eve cut-off

    # --- auth ---
    SESSION_TTL_HOURS: int = 12
    OTP_TTL_MINUTES: int = 10
    OTP_MAX_ATTEMPTS: int = 5
    AUTH_RATE_LIMIT_MAX: int = 30           # requests to /auth/* and the login screens per client address...
    AUTH_RATE_LIMIT_WINDOW_SECONDS: int = 300   # ...in this window (429 beyond it)
    AUTH_CODES_PER_PHONE_PER_HOUR: int = 5  # login codes one phone number may ask for in an hour

    # --- dashboard (package 6) ---
    BANK_STATEMENT_REMINDER_DAYS: int = 7   # remind the committee and the owner when no statement was uploaded for this long
    REPORT_REVIEW_MONTHS: int = 3           # the owner reviews a building's monthly report before sending in its first months
    # Estimates for the owner's cost screen (plan obstacle 18). NOT invoices: set them from the providers' price lists.
    COST_PER_TEMPLATE_MESSAGE_AGOROT: int = 10
    COST_PER_LLM_REPLY_AGOROT: int = 15
    MESSAGE_COST_ALERT_AGOROT: int = 2_500  # alert when a building's messages cost more than this in a month

    # --- resident agent (package 4) ---
    HANDOFF_SLA_TEXT: str = "עד סוף יום העסקים הבא"    # told to a resident whose request goes to a human
    AGENT_SESSION_GAP_HOURS: int = 24       # a reply after this much silence opens with the "automatic assistant" line
    AGENT_MAX_TOOL_ROUNDS: int = 4          # model/tool rounds per inbound message
    AGENT_HISTORY_MESSAGES: int = 12        # earlier messages of the conversation given to the model
    AGENT_MAX_MESSAGES_PER_HOUR: int = 40   # beyond this many messages from one number in an hour the model is not called (0 = no limit)

    # --- webhook verification (live mode; empty = not configured) ---
    WHATSAPP_APP_SECRET: str = ""
    PAYMENTS_WEBHOOK_SECRET: str = ""
    VOICE_WEBHOOK_SECRET: str = ""

    # --- live provider credentials (used by package 8 adapters only) ---
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = ""         # our own word for Meta's GET handshake of the webhook
    WHATSAPP_API_BASE: str = "https://graph.facebook.com"
    WHATSAPP_GRAPH_VERSION: str = "v23.0"
    GROW_API_KEY: str = ""                  # optional: only if Grow issued one for the account
    GROW_API_BASE: str = "https://secure.meshulam.co.il/api/light/server/1.0"   # sandbox: https://sandbox.meshulam.co.il/api/light/server/1.0
    GROW_VERIFY_CALLBACK: bool = True       # read every paid transaction back from Grow before recording it
    GROW_OFFER_STANDING_CHARGE: bool = False      # offer the standing monthly charge on the payment page (decide with Grow first)
    GROW_FEE_BP: int = 140                  # clearing fee, basis points (1.4%): Grow's update does not carry the fee
    GROW_FEE_FIXED_AGOROT: int = 120        # ...plus this per transaction
    GROW_BIT_EXTRA_BP: int = 30             # ...plus this for Bit
    MORNING_API_ID: str = ""
    MORNING_API_SECRET: str = ""
    MORNING_API_BASE: str = "https://api.greeninvoice.co.il/api/v1"            # sandbox: https://sandbox.d.greeninvoice.co.il/api/v1
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""             # also verifies X-Twilio-Signature on /webhooks/voice
    TWILIO_FROM_NUMBER: str = ""
    TWILIO_API_BASE: str = "https://api.twilio.com"
    ANTHROPIC_API_KEY: str = ""
    LLM_MODEL: str = "claude-opus-5-5"
    SENTRY_DSN: str = ""

    # --- bills and notices by e-mail (package 10, feature 1; docs/wp10-handoff.md) ---
    INBOUND_EMAIL_DOMAIN: str = ""          # the domain of the buildings' inbound addresses (<token>@<domain>); empty = feature off
    INBOUND_EMAIL_SIGNING_KEY: str = ""     # live: Mailgun's "HTTP webhook signing key" (verifies POST /webhooks/inbound-email)
    INBOUND_EMAIL_WEBHOOK_SECRET: str = ""  # mock mode only: when set, the JSON body must carry X-Signature (HMAC-SHA256)
    INBOUND_EMAIL_MAX_BYTES: int = 26_214_400       # a larger webhook body is refused (413)
    INBOUND_EMAIL_TIMESTAMP_TOLERANCE_SECONDS: int = 32_400   # a signed timestamp older than this is refused (Mailgun retries for 8 hours)
    MAIL_BILL_AUTO_RECORD: bool = False     # true: a bill read with high confidence and no open question becomes an expense by itself
    MAIL_BILL_MIN_CONFIDENCE: int = 85      # ...when its confidence is at least this (0-100). Below it a person confirms
    MAIL_LLM_EXTRACTION: bool = False       # true: text the fixed parsers could not read is sent to the LLM provider (no tools). Ask the lawyer first
    UTILITY_ANOMALY_RATIO_PCT: int = 150    # a bill above this percent of the building's own median is "clearly above the pattern"
    UTILITY_ANOMALY_MIN_HISTORY: int = 3    # ...judged only when at least this many earlier confirmed bills exist

    # --- the building warns in advance (package 10, feature 2) ---
    WEATHER_POLL_ENABLED: bool = False      # true: the job weather_warnings_poll reads the warnings feed every 15 minutes
    IMS_FEED_URLS: str = "https://ims.gov.il/sites/default/files/ims_data/rss/alert/rssAlert_general_country_he.xml"   # comma-separated
    INSPECTION_REMIND_DAYS: int = 30        # the committee and the tradesperson are reminded this many days before an inspection is due
    INSPECTION_OPEN_DAYS: int = 14          # the inspection's ticket opens this many days before it is due

    # --- data lifecycle (package 8; plan 2.6, 4.8) ---
    OFFBOARDING_NOTICE_DAYS: int = 30       # a building's service ends this many days after the committee's notice
    ANONYMIZE_AFTER_DAYS: int = 90          # residents' personal data is anonymised this long after the service ended
    LEAD_RETENTION_MONTHS: int = 12         # a lead's details are deleted this long after the form was sent (landing/privacy.html)

    @field_validator("PROVIDER_MODE")
    @classmethod
    def _mode(cls, v: str) -> str:
        v = v.lower()
        if v not in ("mock", "live"):
            raise ValueError("PROVIDER_MODE must be 'mock' or 'live'")
        return v

    # --- derived helpers ---
    def _abs(self, p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else REPO_ROOT / path

    @property
    def var_path(self) -> Path:
        return self._abs(self.VAR_DIR)

    @property
    def files_path(self) -> Path:
        return self._abs(self.FILES_DIR)

    @property
    def legal_path(self) -> Path:
        return self._abs(self.LEGAL_DIR)

    @property
    def database_url(self) -> str:
        url = self.DATABASE_URL
        # Render and others hand out postgres:// URLs; SQLAlchemy 2 wants a driver name.
        if url.startswith("postgres://"):
            url = "postgresql+psycopg://" + url[len("postgres://"):]
        elif url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        prefix = "sqlite:///"
        if url.startswith(prefix) and not url.startswith("sqlite:////") and ":memory:" not in url:
            url = prefix + str(self._abs(url[len(prefix):]))
        return url

    @property
    def is_mock(self) -> bool:
        return self.PROVIDER_MODE == "mock"

    # What live mode cannot run without: (setting, what breaks without it).
    LIVE_REQUIRED: ClassVar[tuple[tuple[str, str], ...]] = (
        ("WHATSAPP_ACCESS_TOKEN", "sending WhatsApp messages"),
        ("WHATSAPP_PHONE_NUMBER_ID", "sending WhatsApp messages"),
        ("WHATSAPP_APP_SECRET", "verifying the WhatsApp webhook signature"),
        ("WHATSAPP_VERIFY_TOKEN", "Meta's webhook handshake"),
        ("PAYMENTS_WEBHOOK_SECRET", "protecting the payments webhook"),
        ("TWILIO_ACCOUNT_SID", "emergency calls"),
        ("TWILIO_AUTH_TOKEN", "emergency calls and the voice webhook signature"),
        ("TWILIO_FROM_NUMBER", "emergency calls"),
        ("MORNING_API_ID", "issuing the company's tax invoices"),
        ("MORNING_API_SECRET", "issuing the company's tax invoices"),
        ("ANTHROPIC_API_KEY", "the automatic WhatsApp assistant"),
    )

    def missing_live_settings(self) -> list[str]:
        return [name for name, _why in self.LIVE_REQUIRED if not getattr(self, name)]

    def check_production_safety(self) -> None:
        if self.APP_ENV != "production":
            return
        if self.SECRET_KEY == DEV_SECRET or len(self.SECRET_KEY) < 32:
            raise RuntimeError("SECRET_KEY must be set to a random value of at least 32 characters in production")
        if self.is_mock and not self.ALLOW_MOCK_IN_PRODUCTION:
            raise RuntimeError(
                "PROVIDER_MODE=mock in production exposes /mock/* and accepts unsigned webhooks. "
                "Set PROVIDER_MODE=live, or ALLOW_MOCK_IN_PRODUCTION=true for a closed demo.")
        for name in ("BASE_URL", "PRIVACY_NOTICE_URL"):
            value = getattr(self, name)
            if not value.startswith("https://") or "localhost" in value or "127.0.0.1" in value:
                raise RuntimeError(f"{name} must be the public https:// address in production (links in messages, "
                                   "PDF reports and the providers' callbacks are built from it)")
        if not self.is_mock:
            missing = self.missing_live_settings()
            if missing:
                raise RuntimeError("PROVIDER_MODE=live but these settings are empty: " + ", ".join(missing))


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """For tests that change environment variables."""
    get_settings.cache_clear()
