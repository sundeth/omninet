"""The auth routes answer a wrong code with its reason, and do not wait on e-mail.

verify-login, verify-registration and validate-pairing-code returned three
values on a refused code where their routes unpack four: the ValueError made
every wrong, expired or replaced code an HTTP 500, which the game shows as
"Omninet is not answering properly" (2026-10-31). And register, login, resend
and verify-registration answered only after the SMTP exchange, long enough for
players far from the server to time out while their code was being sent.

Neither path touches the database: the refused code fails in the in-memory
code cache before any query.
"""
import asyncio
import time

import pytest
from fastapi import HTTPException

from omninet.routes import auth as routes
from omninet.schemas.user import PairingValidateRequest, VerificationRequest
from omninet.services import email as email_service_module


class _Request:
    headers = {}
    client = type("Client", (), {"host": "127.0.0.1"})()


@pytest.mark.parametrize("route, data, detail", [
    (routes.verify_login, VerificationRequest(email="nobody@example.com", code="123456"),
     "Invalid or expired verification code"),
    (routes.verify_registration, VerificationRequest(email="nobody@example.com", code="123456"),
     "Invalid or expired verification code"),
    (routes.validate_pairing_code, PairingValidateRequest(code="ZZ99"),
     "Invalid or expired pairing code"),
])
def test_a_refused_code_answers_400_with_the_reason(route, data, detail):
    with pytest.raises(HTTPException) as refused:
        asyncio.run(route(_Request(), data, None))
    assert refused.value.status_code == 400
    assert refused.value.detail == detail


def test_an_email_is_sent_without_holding_the_answer():
    async def scenario():
        finished = []

        async def slow_send():
            await asyncio.sleep(0.3)
            finished.append(True)

        start = time.monotonic()
        email_service_module.send_in_background(slow_send())
        returned_after = time.monotonic() - start
        await asyncio.sleep(0.5)
        return returned_after, finished, len(email_service_module._background_sends)

    returned_after, finished, still_pending = asyncio.run(scenario())
    assert returned_after < 0.1
    assert finished == [True]
    assert still_pending == 0
