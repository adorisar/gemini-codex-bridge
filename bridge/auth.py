"""OAuth protected resource with a pinned issuer, JWKS endpoint and resource audience."""

import asyncio
import hashlib
from urllib.parse import urlsplit

import jwt
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.transport_security import TransportSecuritySettings

from .domain import OWNER, require

OWNER_SUBJECT = "mac-owner"


def principal(issuer, subject):
    return "remote:" + hashlib.sha256(issuer.encode()).hexdigest()[:16] + ":" + subject


class Verifier:
    def __init__(self, cfg):
        self.cfg = cfg
        for key in ("issuer", "jwks", "resource"):
            url = urlsplit(cfg[key])
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.fragment
                or url.query
            ):
                raise ValueError(f"{key} must be an HTTPS URL")
        self.keys = jwt.PyJWKClient(cfg["jwks"], timeout=5)

    async def verify_token(self, token):
        try:
            key = await asyncio.to_thread(self.keys.get_signing_key_from_jwt, token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256", "ES256"],
                issuer=self.cfg["issuer"],
                audience=self.cfg["resource"],
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
            scopes = claims.get("scope", "").split()
            return AccessToken(
                token=token,
                client_id=claims.get("client_id") or claims.get("azp") or "oauth",
                subject=principal(self.cfg["issuer"], claims["sub"]),
                scopes=scopes,
                resource=self.cfg["resource"],
                expires_at=claims["exp"],
            )
        except (jwt.PyJWTError, ValueError, TypeError, AttributeError, OSError):
            return None


def http_options(settings):
    cfg = settings.oauth
    resource = urlsplit(cfg["resource"])
    require(resource.path == "/mcp", "config", "公网资源地址必须指向 /mcp")
    if cfg.get("mode") == "local":
        from .local_oauth import LocalIssuer

        credentials = {"auth_server_provider": LocalIssuer(settings)}
        auth_options = {
            "client_registration_options": ClientRegistrationOptions(
                enabled=True,
                valid_scopes=["bridge"],
                default_scopes=["bridge"],
            ),
            "revocation_options": RevocationOptions(enabled=True),
        }
    else:
        credentials = {"token_verifier": Verifier(cfg)}
        auth_options = {}
    return {
        "host": "127.0.0.1",
        "port": settings.port,
        **credentials,
        "auth": AuthSettings(
            issuer_url=cfg["issuer"],
            resource_server_url=cfg["resource"],
            required_scopes=["bridge"],
            validate_token_resource=True,
            **auth_options,
        ),
        "transport_security": TransportSecuritySettings(
            allowed_hosts=[resource.netloc, "127.0.0.1:" + str(settings.port)],
            allowed_origins=["https://" + resource.netloc, "https://gemini.google.com"],
        ),
    }


def actor(remote):
    if not remote:
        return OWNER
    token = get_access_token()
    require(token and token.subject, "unauthorized", "请重新授权")
    return token.subject
