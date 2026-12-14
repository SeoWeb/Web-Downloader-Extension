"""Seed a google-only-shaped user + session into the integration stack.

The IT harness's replacement for the removed ``/auth/register`` +
``/auth/login`` warm-up (google-only-auth hard cut: those routes now refuse
403/401 by design). Runs INSIDE the auth-service container — not on the
host:

    docker compose -p pagepocket-it exec -T \
        -e IT_SEED_EMAIL="warmup_<ts>@warmup.test" \
        auth-service python - < tests/it_seed_user.py

Why inside the container: JWT_SECRET and DB_URL are already configured
there and the exact issuance helpers the services use are importable
(``shared/jwt_utils.py`` + the auth-service models), so the minted session
is byte-for-byte what GoogleAuth's ``_auth_response_for`` would issue — the
gateway's Verify (signature + AuthService.GetTokenVersion) accepts it with
no harness-side secret copying, and ``PASSWORD_AUTH_DISABLED`` stays "true".

The user is Google-shaped on purpose (``password_hash=NULL``,
``created_via="google"``, verified): exercising the stack with a real
post-hard-cut account, not a legacy password row.

Output: ONE JSON line on stdout (parsed by the Makefile, which exports the
values to ``services/api-gateway/tests/test_gateway_integration.py``):

    {"access_token": ..., "refresh_token": ..., "expires_at": ...,
     "user_id": ..., "email": ...}

Idempotent on IT_SEED_EMAIL (re-runs attach another refresh row to the
existing user instead of failing on the unique index).
"""

import json
import os
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from db import db_session, get_engine
from jwt_utils import issue_access_token, issue_refresh_token
from models import RefreshToken, User


def main() -> None:
    email = (os.environ.get("IT_SEED_EMAIL") or "").strip().lower() or (
        f"it-warmup-{uuid.uuid4().hex[:12]}@warmup.test"
    )

    engine = get_engine()
    with db_session(engine) as session:
        user = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if user is None:
            # Same shape GoogleAuth's new-user branch creates (no password,
            # verified, created_via="google").
            user = User(
                email=email,
                password_hash=None,
                google_sub=f"it-warmup-{uuid.uuid4().hex[:24]}",
                created_via="google",
                name="IT Warmup",
                plan="free",
                is_verified=True,
                token_version=1,
            )
            session.add(user)
            session.flush()

        # The servicer's own issuance path (_auth_response_for): jwt_utils
        # access JWT carrying ver=token_version + a persisted rotating
        # refresh row — so gateway Verify AND POST /auth/refresh both work.
        access_token, expires_at = issue_access_token(
            user.id, user.email, user.plan, user.token_version or 1
        )
        raw_refresh, refresh_hash, refresh_expires = issue_refresh_token()
        session.add(
            RefreshToken(
                user_id=user.id,
                token_hash=refresh_hash,
                expires_at=datetime.fromtimestamp(refresh_expires, tz=UTC),
            )
        )
        user_id = user.id

    # Exactly one JSON line on stdout — db.py logs go to stderr.
    print(
        json.dumps(
            {
                "access_token": access_token,
                "refresh_token": raw_refresh,
                "expires_at": expires_at,
                "user_id": user_id,
                "email": email,
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
