from decimal import Decimal
from functools import wraps

import paystack
import sentry_sdk
from httpx import Client, HTTPStatusError, Response
from paystack import exceptions as PaystackException
from sentry_sdk import logger as sentry_logger

from app.core.config import get_settings

SETTINGS = get_settings()


def to_subunit(amount: Decimal | str) -> int:
    """Paystack expects amounts in the smallest currency subunit
    (e.g. kobo for NGN), not the major unit stored/displayed."""
    return int(Decimal(str(amount)) * 100)


def from_subunit(amount: int) -> Decimal:
    """Convert a Paystack subunit amount back to the major currency unit."""
    return Decimal(amount) / 100


def handle_paystack_errors(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except PaystackException.ApiKeyError:  # noqa: TRY203
            raise
        except PaystackException.UnauthorizedException:  # noqa: TRY203
            raise
        except PaystackException.ServiceException:  # noqa: TRY203
            raise

    return wrapper


class PaymentGateway:
    def __init__(self, api_key: str, client: Client = None):
        self._api_key = api_key

        if client:
            self._client = client

    @property
    def api_key(self):
        return self._api_key

    def set_api_key(self):
        paystack.api_key = self._api_key


class Transaction(PaymentGateway):
    @handle_paystack_errors
    def initialize_transaction(
        self,
        email: str,
        amount: Decimal | str,
        currency: str,
        channel: str,
        reference: str,
    ):
        self.set_api_key()

        res = paystack.Transaction.initialize(
            email=email,
            amount=to_subunit(amount),
            currency=currency,
            channels=[channel],
            reference=reference,
        )
        return res.to_dict()

    @handle_paystack_errors
    def charge_authorization(
        self,
        email: str,
        amount: Decimal | str,
        currency: str,
        authorization_code: str,
        reference: str,
    ):
        self.set_api_key()

        res = paystack.Transaction.charge_authorization(
            email=email,
            amount=to_subunit(amount),
            currency=currency,
            authorization_code=authorization_code,
            reference=reference,
        )
        return res.to_dict()

    @handle_paystack_errors
    def fetch_transaction(self, id: int):
        self.set_api_key()

        try:
            res = paystack.Transaction.fetch(id=id)
            return res.to_dict()
        except PaystackException.NotFoundException as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Transaction not found with the provided id",
                extra={"exc": str(exc), "id": id},
            )

            raise

    @handle_paystack_errors
    def verify_transaction(self, reference: str):
        self.set_api_key()

        try:
            res = paystack.Transaction.verify(reference=reference)
            return res.to_dict()
        except PaystackException.NotFoundException as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Transaction not found with the provided reference",
                extra={"exc": str(exc), "reference": reference},
            )

            raise


class Refund(PaymentGateway):
    @property
    def client(self):
        return self._client

    @handle_paystack_errors
    def request_refund(
        self,
        transaction_reference: str,
        amount: Decimal | str,
        currency: str,
        customer_note: str,
        merchant_note: str,
        reference: str,
    ):
        self.set_api_key()

        res = paystack.Refund.create(
            transaction=transaction_reference,
            amount=to_subunit(amount),
            currency=currency,
            customer_note=customer_note,
            merchant_note=merchant_note,
            reference=reference,
        )
        return res.to_dict()

    @handle_paystack_errors
    def get_refund(self, refund_id: int):
        self.set_api_key()

        try:
            res = paystack.Refund.fetch(id=refund_id)
            return res.to_dict()
        except PaystackException.NotFoundException as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Refund not found with the provided id",
                extra={"exc": str(exc), "id": refund_id},
            )

            raise

    @handle_paystack_errors
    def retry_refund(
        self, refund_id: int, currency: str, account_number: str, bank_id: str
    ):
        body: dict = {
            "refund_account_details": {
                "currency": currency,
                "account_number": account_number,
                "bank_id": bank_id,
            }
        }
        refund_url: str = f"{SETTINGS.PAYSTACK_RETRY_REFUND_URL}/{refund_id}"

        try:
            res: Response = self._client.post(
                url=refund_url,
                json=body,
                headers={
                    "Authorization": f"Bearer {SETTINGS.PAYSTACK_API_KEY}",
                    "content-type": "application/json",
                },
            )
            return res.json()
        except HTTPStatusError as exc:
            error_body = exc.response.json()
            reason = error_body.get("message")
            status_code = exc.response.status_code

            if status_code == 401:
                if (
                    reason == "Invalid key"
                    or reason == "No Authorization Header was found"
                ):
                    raise PaystackException.ApiKeyError(msg=reason)

                raise PaystackException.UnauthorizedException(
                    status=status_code, reason=reason
                )
            if status_code == 404:
                raise PaystackException.NotFoundException(
                    status=status_code, reason=reason
                )
            # Paystack flags some 4xx responses (e.g. a transient failure on
            # their end while retrying a refund) as retryable via
            # meta.nextStep rather than a 5xx - treat those the same as a
            # service outage so the task's existing backoff-retry kicks in
            # instead of rejecting outright.
            retryable = error_body.get("meta", {}).get("nextStep") == "Try again later"
            if status_code >= 500 or retryable:
                raise PaystackException.ServiceException(
                    status=status_code, reason=reason
                )
            raise
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while retrying refund", extra={"refund_id": refund_id}
            )

            raise
