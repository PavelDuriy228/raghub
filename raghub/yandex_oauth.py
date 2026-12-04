import base64
import hashlib
import re
import secrets
from dataclasses import dataclass, field, replace
from threading import Lock
from time import monotonic
from urllib.parse import urlencode, urlsplit

import httpx

from .config import Settings
from .policy import HubError


DISK_SCOPE = "cloud_api:disk.read"
YANDEX_SESSION_COOKIE = "raghub_yandex_session"
SESSION_COOKIE_PATH = "/api/v1/admin"
CONSENT_TTL = 300
MAX_SESSION_TTL = 3600
MAX_SESSIONS = 128
NONCE = re.compile(r"[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class Consent:
    principal_id: str
    browser_id: str
    verifier: str = field(repr=False)
    expires: float
    exchanging: bool = False


@dataclass(frozen=True)
class AccessToken:
    value: str = field(repr=False)
    expires: float


class YandexOAuth:
    """Keep Яндекс access tokens bound to one Hub principal and browser."""

    def __init__(self, settings: Settings, transport=None):
        self.settings = settings
        self.transport = transport
        self._lock = Lock()
        self._pending: dict[str, Consent] = {}
        self._tokens: dict[tuple[str, str], AccessToken] = {}

    @property
    def origin(self):
        url = urlsplit(self.settings.yandex_redirect_uri)
        return f"{url.scheme}://{url.netloc}"

    def _purge(self):
        now = monotonic()
        self._pending = {state: consent for state, consent in self._pending.items() if consent.expires > now}
        self._tokens = {key: token for key, token in self._tokens.items() if token.expires > now}

    def status(self, principal_id: str, browser_id: str):
        with self._lock:
            self._purge()
            return {
                "configured": self.settings.yandex_configured,
                "connected": (principal_id, browser_id) in self._tokens,
                "pending": any(
                    (consent.principal_id, consent.browser_id) == (principal_id, browser_id)
                    for consent in self._pending.values()
                ),
                "origin": self.origin if self.settings.yandex_configured else None,
            }

    def start(self, principal_id: str, browser_id: str, request_origin: str):
        if not self.settings.yandex_configured:
            raise HubError(503, "OAuth-клиент Яндекс ещё не настроен.")
        if request_origin != self.origin:
            raise HubError(422, "Откройте RAG Hub по адресу " + self.origin + " для входа в Яндекс.")
        if not NONCE.fullmatch(browser_id):
            browser_id = secrets.token_urlsafe(32)
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        with self._lock:
            self._purge()
            for existing_state, consent in list(self._pending.items()):
                if (consent.principal_id, consent.browser_id) == (principal_id, browser_id):
                    del self._pending[existing_state]
            if len(self._pending) >= MAX_SESSIONS:
                raise HubError(429, "Слишком много попыток входа. Повторите позже.")
            self._pending[state] = Consent(principal_id, browser_id, verifier, monotonic() + CONSENT_TTL)
        query = urlencode({
            "client_id": self.settings.yandex_client_id,
            "redirect_uri": self.settings.yandex_redirect_uri,
            "response_type": "code",
            "scope": DISK_SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "force_confirm": "yes",
        })
        return "https://oauth.yandex.ru/authorize?" + query, browser_id

    def complete(self, state: str, browser_id: str, code: str, error: bool) -> bool:
        if not self.settings.yandex_configured or not NONCE.fullmatch(state) or not NONCE.fullmatch(browser_id):
            return False
        with self._lock:
            self._purge()
            consent = self._pending.get(state)
            if consent is None or consent.exchanging or not secrets.compare_digest(consent.browser_id, browser_id):
                return False
            if error or not code or len(code) > 2048:
                del self._pending[state]
                return False
            consent = replace(consent, exchanging=True)
            self._pending[state] = consent
        token = self._exchange(code, consent.verifier)
        with self._lock:
            self._purge()
            if self._pending.get(state) is not consent:
                return False
            del self._pending[state]
            if token is None:
                return False
            key = (consent.principal_id, consent.browser_id)
            if key not in self._tokens and len(self._tokens) >= MAX_SESSIONS:
                oldest = min(self._tokens, key=lambda key: self._tokens[key].expires)
                del self._tokens[oldest]
            self._tokens[key] = token
        return True

    def _exchange(self, code: str, verifier: str) -> AccessToken | None:
        try:
            with httpx.Client(timeout=12, trust_env=False, transport=self.transport) as client:
                response = client.post("https://oauth.yandex.ru/token", data={
                    "client_id": self.settings.yandex_client_id,
                    "client_secret": self.settings.yandex_client_secret,
                    "code": code,
                    "code_verifier": verifier,
                    "grant_type": "authorization_code",
                })
                response.raise_for_status()
                data = response.json()
            token = data["access_token"]
            duration = min(int(data["expires_in"]), MAX_SESSION_TTL)
            if (
                data.get("token_type", "").lower() != "bearer"
                or DISK_SCOPE not in data.get("scope", DISK_SCOPE).split()
                or not isinstance(token, str) or not 1 <= len(token) <= 4096
                or any(char.isspace() for char in token) or duration <= 0
            ):
                return None
        except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
            return None
        return AccessToken(token, monotonic() + duration)

    def access_token(self, principal_id: str, browser_id: str) -> str:
        with self._lock:
            self._purge()
            token = self._tokens.get((principal_id, browser_id))
        if token is None:
            raise HubError(409, "Войдите через Яндекс, чтобы продолжить.")
        return token.value

    def disconnect(self, principal_id: str, browser_id: str):
        with self._lock:
            self._tokens.pop((principal_id, browser_id), None)
            self._pending = {
                state: consent for state, consent in self._pending.items()
                if (consent.principal_id, consent.browser_id) != (principal_id, browser_id)
            }
