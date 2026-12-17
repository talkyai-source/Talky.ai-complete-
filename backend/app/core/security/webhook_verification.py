"""
Webhook Signature Verification (Day 6)

OWASP API Security: Verify webhook authenticity using HMAC-SHA256.
Standard implementation following Stripe's webhook verification pattern.

References:
- https://stripe.com/docs/webhooks/signatures
- OWASP API Security Top 10 2023 - API8: Security Misconfiguration
"""

import hashlib
import hmac
import logging
import os
import secrets
import time
from typing import Optional, Tuple

from fastapi import HTTPException, Request, status

from app.core.db_utils import acquire_with_tenant

logger = logging.getLogger(__name__)

# Constants
SIGNATURE_VERSION = "v1"
MAX_TIMESTAMP_AGE_SECONDS = 300  # 5 minutes - replay protection

# At-rest format of webhook_configs.secret_key: "enc:v1:<Fernet token>". A stored
# value without the prefix is a legacy plaintext secret (still accepted on read).
WEBHOOK_SECRET_ENC_PREFIX = "enc:v1:"
_ENCRYPTION_KEY_ENV = "CONNECTOR_ENCRYPTION_KEY"


class WebhookVerificationError(Exception):
    """Raised when webhook signature verification fails."""
    pass


class WebhookSecretEncryptionUnavailable(Exception):
    """The encryption key is missing or unusable, so a secret cannot be stored."""


def generate_webhook_secret() -> str:
    """Generate a secure random webhook secret."""
    return secrets.token_urlsafe(32)


def encrypt_webhook_secret(secret: str) -> str:
    """Encrypt a webhook HMAC secret for storage: ``enc:v1:<Fernet token>``.

    Uses the project's connector encryption service (Fernet keyed by
    CONNECTOR_ENCRYPTION_KEY; rotated-out keys in CONNECTOR_ENCRYPTION_KEYS_OLD).
    Fails closed with WebhookSecretEncryptionUnavailable rather than storing
    plaintext - or encrypting under the service's per-process development key,
    which no other worker (or the next restart) could read back.
    """
    if not (os.getenv(_ENCRYPTION_KEY_ENV) or "").strip():
        raise WebhookSecretEncryptionUnavailable(f"{_ENCRYPTION_KEY_ENV} is not set")
    try:
        from app.infrastructure.connectors.encryption import get_encryption_service

        token = get_encryption_service().encrypt(secret)
    except Exception as exc:  # RuntimeError (production, no key) / TokenEncryptionError (bad key)
        raise WebhookSecretEncryptionUnavailable(type(exc).__name__) from exc
    return WEBHOOK_SECRET_ENC_PREFIX + token


def decrypt_stored_webhook_secret(
    stored: str, *, tenant_id: str, webhook_name: str
) -> Optional[str]:
    """Turn a ``webhook_configs.secret_key`` value into the raw HMAC secret.

    ``enc:v1:`` values are decrypted. A value that cannot be decrypted (key
    missing/rotated away, corrupt) is "not configured": None, with an ERROR log
    that carries no secret material. Anything else is a legacy plaintext secret:
    still accepted, with one WARNING per read.
    """
    if stored.startswith(WEBHOOK_SECRET_ENC_PREFIX):
        try:
            from app.infrastructure.connectors.encryption import get_encryption_service

            secret = get_encryption_service().decrypt(stored[len(WEBHOOK_SECRET_ENC_PREFIX):])
            if not secret:
                raise ValueError("empty secret")
        except Exception as exc:
            logger.error(
                "Webhook secret cannot be decrypted (tenant=%s webhook=%s, %s): "
                "treating the webhook as not configured",
                tenant_id, webhook_name, type(exc).__name__,
            )
            return None
        return secret
    logger.warning(
        "Webhook secret for tenant=%s webhook=%s is stored as legacy plaintext; "
        "it still verifies, and re-running webhook configure rotates it and "
        "stores the new secret encrypted",
        tenant_id, webhook_name,
    )
    return stored


def compute_signature(payload: bytes, secret: str) -> str:
    """
    Compute HMAC-SHA256 signature for webhook payload.

    Args:
        payload: Raw request body bytes
        secret: Webhook signing secret

    Returns:
        Hex-encoded HMAC-SHA256 signature
    """
    return hmac.new(
        secret.encode("utf-8"),
        payload,
        hashlib.sha256
    ).hexdigest()


def compute_signature_with_timestamp(
    payload: bytes,
    secret: str,
    timestamp: int
) -> str:
    """
    Compute signature including timestamp for replay protection.

    Format: timestamp.payload (same as Stripe)
    """
    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    return compute_signature(signed_payload, secret)


def verify_signature(
    payload: bytes,
    signature_header: str,
    secret: str,
    timestamp_header: Optional[str] = None,
    max_age_seconds: int = MAX_TIMESTAMP_AGE_SECONDS
) -> Tuple[bool, Optional[str]]:
    """
    Verify webhook signature.

    Requires signature = hmac-sha256(timestamp.payload, secret).
    An unsigned or missing timestamp cannot provide replay protection.

    Args:
        payload: Raw request body
        signature_header: Value from X-Webhook-Signature header
        secret: Webhook signing secret
        timestamp_header: Required timestamp for replay protection
        max_age_seconds: Maximum acceptable age for timestamp

    Returns:
        Tuple of (is_valid, error_message)
    """
    if not signature_header:
        return False, "Missing signature header"

    if not secret:
        return False, "Webhook secret not configured"

    # Check the timestamp that is included in the signed bytes.
    if timestamp_header:
        try:
            timestamp = int(timestamp_header)
            now = int(time.time())
            age = now - timestamp

            if age > max_age_seconds:
                return False, f"Webhook timestamp too old ({age}s)"

            if age < -max_age_seconds:
                return False, "Webhook timestamp too far in future"

            # Compute expected signature with timestamp
            expected_sig = compute_signature_with_timestamp(payload, secret, timestamp)
        except ValueError:
            return False, "Invalid timestamp format"
    else:
        return False, "Missing timestamp header"

    # Use constant-time comparison to prevent timing attacks
    try:
        presented_sig = signature_header.lower().encode("ascii")
    except UnicodeEncodeError:
        return False, "Invalid signature"
    is_valid = secrets.compare_digest(
        presented_sig,
        expected_sig.encode("ascii")
    )

    if not is_valid:
        return False, "Invalid signature"

    return True, None


async def verify_webhook_request(
    request: Request,
    secret: str,
    signature_header: str = "X-Webhook-Signature",
    timestamp_header: str = "X-Webhook-Timestamp",
    max_age_seconds: int = MAX_TIMESTAMP_AGE_SECONDS
) -> bytes:
    """
    FastAPI helper to verify incoming webhook request.

    Args:
        request: FastAPI Request object
        secret: Webhook signing secret
        signature_header: Header name containing signature
        timestamp_header: Header name containing timestamp
        max_age_seconds: Maximum acceptable timestamp age

    Returns:
        Request body bytes if verification succeeds

    Raises:
        HTTPException: If verification fails
    """
    # Read body
    body = await request.body()

    # Get headers
    signature = request.headers.get(signature_header)
    timestamp = request.headers.get(timestamp_header)

    # Verify
    is_valid, error = verify_signature(
        payload=body,
        signature_header=signature or "",
        secret=secret,
        timestamp_header=timestamp,
        max_age_seconds=max_age_seconds
    )

    if not is_valid:
        logger.warning(f"Webhook verification failed: {error}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Webhook verification failed: {error}"
        )

    return body


def create_webhook_signature_headers(
    payload: bytes,
    secret: str,
    include_timestamp: bool = True
) -> dict:
    """
    Create webhook signature headers for outgoing webhooks.

    Use this when sending webhooks to external systems.

    Args:
        payload: Webhook payload bytes
        secret: Signing secret
        include_timestamp: Whether to include timestamp header

    Returns:
        Dictionary of headers to include in webhook request
    """
    headers = {}

    if include_timestamp:
        timestamp = int(time.time())
        signature = compute_signature_with_timestamp(payload, secret, timestamp)
        headers["X-Webhook-Timestamp"] = str(timestamp)
    else:
        signature = compute_signature(payload, secret)

    headers["X-Webhook-Signature"] = signature
    headers["X-Webhook-Version"] = SIGNATURE_VERSION

    return headers


# FastAPI Dependency Factory
def require_webhook_signature(secret: str):
    """
    Create a FastAPI dependency that requires valid webhook signature.

    Usage:
        @router.post("/webhook/provider")
        async def webhook_endpoint(
            request: Request,
            _=Depends(require_webhook_signature("my-secret"))
        ):
            body = await request.body()
            ...
    """
    async def verify(request: Request):
        await verify_webhook_request(request, secret)
    return verify


class WebhookSecretManager:
    """
    Manages webhook secrets from database configuration.

    Looks up secrets by tenant_id and webhook_name.
    """

    def __init__(self):
        self._cache = {}
        self._cache_ttl = 300  # 5 minutes

    async def get_secret(
        self,
        tenant_id: str,
        webhook_name: str,
        db_pool=None
    ) -> Optional[str]:
        """
        Get webhook secret for tenant/webhook combination.

        Args:
            tenant_id: Tenant identifier
            webhook_name: Webhook endpoint name
            db_pool: Optional database pool for lookup

        Returns:
            Webhook secret (decrypted when stored as ``enc:v1:``; a legacy
            plaintext row is returned as-is) or None if not found/undecryptable
        """
        cache_key = f"{tenant_id}:{webhook_name}"
        from app.core.cache_generation import generation

        version = await generation(tenant_id, webhook_name)
        cached = self._cache.get(cache_key)

        if cached and len(cached) == 3:
            secret, expiry, cached_version = cached
            if version is not None and version == cached_version and time.time() < expiry:
                return secret
            self._cache.pop(cache_key, None)

        if not db_pool:
            return None

        try:
            async with acquire_with_tenant(db_pool, str(tenant_id)) as conn:
                row = await conn.fetchrow(
                    """
                    SELECT secret_key FROM webhook_configs
                    WHERE tenant_id = $1 AND webhook_name = $2 AND is_active = TRUE
                    """,
                    tenant_id, webhook_name
                )

                if row:
                    secret = decrypt_stored_webhook_secret(
                        row["secret_key"], tenant_id=tenant_id, webhook_name=webhook_name
                    )
                    if secret and version is not None:
                        self._cache[cache_key] = (secret, time.time() + self._cache_ttl, version)
                    return secret
        except Exception as e:
            logger.error(f"Failed to lookup webhook secret: {e}")

        return None

    def invalidate_cache(self, tenant_id: str, webhook_name: str) -> None:
        """Invalidate cached secret for tenant/webhook."""
        cache_key = f"{tenant_id}:{webhook_name}"
        self._cache.pop(cache_key, None)
