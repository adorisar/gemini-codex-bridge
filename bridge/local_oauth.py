"""Single-owner OAuth issuer with local CLI and loopback WebUI pairing approval."""

import hashlib
import html
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import HTMLResponse

GOOGLE_REDIRECT = re.compile(
    r"https://oauth-redirect(?:-sandbox|-test)?\.googleusercontent\.com/"
    r"[ar]/[A-Za-z0-9_~.-]+\Z"
)
SCOPE = "bridge"
PAIR_SECONDS = 600
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 86400
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    # A same-origin form POST needs its Origin for the consent check.
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; form-action 'self' https://oauth-redirect.googleusercontent.com https://oauth-redirect-sandbox.googleusercontent.com https://oauth-redirect-test.googleusercontent.com; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
}


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class LocalIssuer:
    def __init__(self, settings):
        self.issuer = settings.oauth["issuer"].rstrip("/")
        self.resource = settings.oauth["resource"]
        url = urlsplit(self.issuer)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.path
            or url.username
            or url.fragment
            or url.query
            or self.resource != self.issuer + "/mcp"
        ):
            raise ValueError("Local OAuth requires one HTTPS origin with resource /mcp")
        self.subject = settings.web_owner
        self.path = settings.state / "oauth.sqlite"
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS clients(
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, registered INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS requests(
                    browser TEXT PRIMARY KEY, reference TEXT UNIQUE NOT NULL,
                    client TEXT NOT NULL, params TEXT NOT NULL, resource TEXT NOT NULL,
                    expires INTEGER NOT NULL, approved INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS codes(
                    hash TEXT PRIMARY KEY, client TEXT NOT NULL, params TEXT NOT NULL,
                    resource TEXT NOT NULL, expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS grants(
                    refresh TEXT PRIMARY KEY, access TEXT UNIQUE NOT NULL, client TEXT NOT NULL,
                    resource TEXT NOT NULL, refresh_exp INTEGER NOT NULL, access_exp INTEGER NOT NULL);
            """)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def prune(self, db, now):
        db.execute("DELETE FROM requests WHERE expires<=?", (now,))
        db.execute("DELETE FROM codes WHERE expires<=?", (now,))
        db.execute("DELETE FROM grants WHERE refresh_exp<=?", (now,))
        db.execute(
            """
            DELETE FROM clients WHERE registered<? AND id NOT IN
              (SELECT client FROM grants UNION SELECT client FROM requests UNION SELECT client FROM codes)
        """,
            (now - 7 * 86400,),
        )

    async def register_client(self, client_info):
        redirects = client_info.redirect_uris or []
        if not 1 <= len(redirects) <= 12 or any(
            not GOOGLE_REDIRECT.fullmatch(str(uri)) for uri in redirects
        ):
            raise RegistrationError(
                "invalid_redirect_uri", "Expected a registered Google callback"
            )
        if client_info.token_endpoint_auth_method not in (
            "none",
            "client_secret_post",
            "client_secret_basic",
        ):
            raise RegistrationError(
                "invalid_client_metadata", "Unsupported authentication method"
            )
        data = client_info.model_dump_json()
        now = int(time.time())
        with self.transaction() as db:
            self.prune(db, now)
            if (
                len(data) > 8192
                or db.execute("SELECT count(*) FROM clients").fetchone()[0] >= 512
            ):
                raise RegistrationError(
                    "invalid_client_metadata", "Registration limit reached"
                )
            db.execute(
                "INSERT INTO clients VALUES (?,?,?)", (client_info.client_id, data, now)
            )

    async def get_client(self, client_id):
        with self.transaction() as db:
            row = db.execute(
                "SELECT data FROM clients WHERE id=?", (client_id,)
            ).fetchone()
        return OAuthClientInformationFull.model_validate_json(row[0]) if row else None

    async def authorize(self, client, params):
        if params.resource not in (None, self.resource):
            raise AuthorizeError("invalid_request", "Unknown resource")
        if set(params.scopes or [SCOPE]) != {SCOPE}:
            raise AuthorizeError("invalid_scope", "Expected bridge scope")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "Invalid S256 challenge")
        if str(params.redirect_uri) not in {str(uri) for uri in client.redirect_uris}:
            raise AuthorizeError("invalid_request", "Unknown callback")
        now = int(time.time())
        browser = secrets.token_urlsafe(32)
        reference = secrets.token_hex(8).upper()
        data = params.model_dump_json()
        with self.transaction() as db:
            self.prune(db, now)
            if (
                len(data) > 8192
                or db.execute("SELECT count(*) FROM requests").fetchone()[0] >= 512
            ):
                raise AuthorizeError("temporarily_unavailable", "Pairing limit reached")
            db.execute(
                "INSERT INTO requests VALUES (?,?,?,?,?,?,0)",
                (
                    digest(browser),
                    reference,
                    client.client_id,
                    data,
                    self.resource,
                    now + PAIR_SECONDS,
                ),
            )
        return self.issuer + "/pair/" + browser

    def list_pending(self):
        with self.transaction() as db:
            self.prune(db, int(time.time()))
            rows = db.execute(
                """
                SELECT r.reference, r.client AS client_id,
                       json_extract(c.data, '$.client_name') AS client_name,
                       r.expires - ? AS created_at, r.expires AS expires_at
                FROM requests r LEFT JOIN clients c ON c.id = r.client
                WHERE r.approved = 0 AND r.resource = ?
                ORDER BY r.expires DESC, r.rowid DESC LIMIT 20
                """,
                (PAIR_SECONDS, self.resource),
            )
            return [dict(row, approved=False) for row in rows]

    def approve(self, reference):
        with self.transaction() as db:
            result = db.execute(
                "UPDATE requests SET approved=1 WHERE reference=? AND expires>? AND resource=?",
                (reference.upper(), int(time.time()), self.resource),
            )
            if result.rowcount != 1:
                raise ValueError("此配对请求已失效，请从 Gemini 重新发起连接")

    async def consent(self, request):
        browser = request.path_params["browser"]
        now = int(time.time())
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM requests WHERE browser=? AND expires>? AND resource=?",
                (digest(browser), now, self.resource),
            ).fetchone()
            if not row:
                return HTMLResponse(
                    "此请求已结束，请返回 Gemini 重新连接。", 410, headers=PAGE_HEADERS
                )
            params = AuthorizationParams.model_validate_json(row["params"])
            if request.method == "POST":
                if request.headers.get("origin") != self.issuer:
                    return HTMLResponse("请求来源不匹配。", 403, headers=PAGE_HEADERS)
                if row["approved"]:
                    code = secrets.token_urlsafe(32)
                    db.execute(
                        "DELETE FROM requests WHERE browser=?", (row["browser"],)
                    )
                    db.execute(
                        "INSERT INTO codes VALUES (?,?,?,?,?)",
                        (
                            digest(code),
                            row["client"],
                            row["params"],
                            self.resource,
                            now + 90,
                        ),
                    )
                    target = construct_redirect_uri(
                        str(params.redirect_uri), code=code, state=params.state
                    )
                    # End the form submission here. Google's callback itself redirects
                    # across origins, which Chrome would still check against form-action.
                    link = html.escape(target, quote=True)
                    return HTMLResponse(
                        f'<!doctype html><html lang="zh"><meta charset="utf-8">'
                        f'<meta http-equiv="refresh" content="0; url={link}">'
                        f"<title>正在返回 Gemini</title><p>本机已批准本次连接。</p>"
                        f'<a href="{link}">继续到 Google 完成连接</a></html>',
                        headers={**PAGE_HEADERS, "Referrer-Policy": "no-referrer"},
                    )
        reminder = "<p>仍在等待 Mac 确认。</p>" if request.method == "POST" else ""
        return HTMLResponse(
            f"""<!doctype html><html lang="zh"><meta charset="utf-8">
            <title>将 Gemini 连接到本机 Codex</title><h1>将 Gemini 连接到本机 Codex</h1>
            <p>连接后，Gemini 可在此工作区创建任务、执行计划，并读取已授权的任务资料。</p>
            <p>请在 Mac 上核对这次连接的配对编号，再批准本次请求。编号十分钟有效。</p>
            <p>配对编号 <strong>{html.escape(row["reference"])}</strong></p>
            <p>回调地址 <code>{html.escape(str(params.redirect_uri))}</code></p>
            {reminder}<form method="post"><button>已在 Mac 确认，返回 Gemini</button></form></html>""",
            headers=PAGE_HEADERS,
        )

    async def load_authorization_code(self, client, authorization_code):
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM codes WHERE hash=? AND client=? AND resource=? AND expires>?",
                (
                    digest(authorization_code),
                    client.client_id,
                    self.resource,
                    int(time.time()),
                ),
            ).fetchone()
        if row:
            p = AuthorizationParams.model_validate_json(row["params"])
            return AuthorizationCode(
                code=authorization_code,
                client_id=client.client_id,
                code_challenge=p.code_challenge,
                redirect_uri=p.redirect_uri,
                redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,
                scopes=[SCOPE],
                subject=self.subject,
                resource=self.resource,
                expires_at=row["expires"],
            )

    def issue(self, db, client_id, refresh=None):
        refresh = refresh or secrets.token_urlsafe(48)
        access = secrets.token_urlsafe(48)
        now = int(time.time())
        db.execute(
            "INSERT INTO grants VALUES (?,?,?,?,?,?)",
            (
                digest(refresh),
                digest(access),
                client_id,
                self.resource,
                now + REFRESH_SECONDS,
                now + ACCESS_SECONDS,
            ),
        )
        return OAuthToken(
            access_token=access,
            refresh_token=refresh,
            token_type="Bearer",
            expires_in=ACCESS_SECONDS,
            scope=SCOPE,
        )

    async def exchange_authorization_code(self, client, authorization_code):
        with self.transaction() as db:
            used = db.execute(
                "DELETE FROM codes WHERE hash=? AND client=? AND resource=? AND expires>?",
                (
                    digest(authorization_code.code),
                    client.client_id,
                    self.resource,
                    int(time.time()),
                ),
            )
            if used.rowcount != 1:
                raise TokenError("invalid_grant", "Expired or consumed code")
            return self.issue(db, client.client_id)

    async def load_access_token(self, token):
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM grants WHERE access=? AND resource=? AND access_exp>?",
                (digest(token), self.resource, int(time.time())),
            ).fetchone()
        if row:
            return AccessToken(
                token=token,
                client_id=row["client"],
                scopes=[SCOPE],
                subject=self.subject,
                resource=self.resource,
                expires_at=row["access_exp"],
            )

    async def load_refresh_token(self, client, refresh_token):
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM grants WHERE refresh=? AND client=? AND resource=? AND refresh_exp>?",
                (
                    digest(refresh_token),
                    client.client_id,
                    self.resource,
                    int(time.time()),
                ),
            ).fetchone()
        if row:
            return RefreshToken(
                token=refresh_token,
                client_id=client.client_id,
                scopes=[SCOPE],
                subject=self.subject,
                resource=self.resource,
                expires_at=row["refresh_exp"],
            )

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        with self.transaction() as db:
            used = db.execute(
                "DELETE FROM grants WHERE refresh=? AND client=? AND resource=? AND refresh_exp>?",
                (
                    digest(refresh_token.token),
                    client.client_id,
                    self.resource,
                    int(time.time()),
                ),
            )
            if used.rowcount != 1 or set(scopes) != {SCOPE}:
                raise TokenError("invalid_grant", "Invalid refresh grant")
            # Google requests persistent links for confidential clients. Public clients rotate.
            keep = (
                refresh_token.token
                if client.token_endpoint_auth_method != "none"
                else None
            )
            return self.issue(db, client.client_id, keep)

    async def revoke_token(self, token):
        key = digest(token.token)
        with self.transaction() as db:
            db.execute(
                "DELETE FROM grants WHERE (access=? OR refresh=?) AND client=?",
                (key, key, token.client_id),
            )
