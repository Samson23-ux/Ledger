from uuid import uuid4

import sentry_sdk
import sentry_sdk.logger as sentry_logger
from paystack import exceptions as PaystackException
from sqlalchemy.orm import Session

from app.api.models.enum import OutBoxEnum
from app.api.repo.outbox import OutBoxRepository
from app.api.services.circuit_breaker import CircuitBreaker
from app.api.services.outbox import OutBoxService
from app.worker import get_redis_repo
from app.worker.services.transactions import TaskRefund, TaskTransaction
from app.worker.services.webhooks import TaskWebhook


class OutBoxTask:
    def __init__(self, task_id: str, session: Session):
        self.task_id = task_id

        self._session = session
        self._redis_repo = get_redis_repo()
        self._circuit = CircuitBreaker(redis=self._redis_repo)

        self._task_refund = TaskRefund(self.task_id, self._session)
        self._task_webhook = TaskWebhook(self.task_id, self._session)
        self._task_transaction = TaskTransaction(self.task_id, self._session)

        self._outbox_service = OutBoxService(
            out_box_repo=OutBoxRepository(sync_session=self._session)
        )

    def _paystack_unavailable(self, state: dict) -> bool:
        if state["is_healthy"]:
            return False

        # this is a per-row check inside a batch poll, not a standalone task
        # dispatch - skip this row and leave it pending for the next poll
        # rather than rejecting the whole batch, since unrelated rows
        # (a different event type, or one that doesn't call Paystack at all)
        # shouldn't be held up by one row's outage.
        sentry_logger.info(
            "Paystack circuit open, leaving outbox row pending rather than "
            "attempting the call",
            extra={"task_id": self.task_id, "retry_after": state["retry_after"]},
        )
        return True

    def outbox_charge_authorization(self, out_box_id, payload: dict):
        if self._paystack_unavailable(self._circuit.check_sync()):
            return

        email = payload.get("email")
        amount = payload.get("amount")
        currency = payload.get("currency")
        reference = payload.get("reference")
        transaction_id = payload.get("transaction_id")
        authorization_code = payload.get("authorization_code")

        resource_token = str(uuid4())
        resource = self._redis_repo.access_resource_sync(
            f"charge:{transaction_id}", resource_token
        )

        if resource:
            try:
                self._task_transaction.charge_authorization(
                    email,
                    amount,
                    currency,
                    authorization_code,
                    transaction_id,
                    out_box_id,
                    reference,
                )
                self._circuit.record_success_sync()
            except Exception as exc:  # noqa: BLE001
                self._session.rollback()

                if isinstance(exc, PaystackException.ServiceException):
                    self._circuit.record_failure_sync()

                sentry_sdk.capture_exception(exc)
                sentry_logger.error(
                    "Error occured while charging authorization from outbox poller",
                    extra={"task_id": self.task_id, "transaction_id": transaction_id},
                )
            finally:
                self._redis_repo.release_lock_sync(
                    f"charge:{transaction_id}", resource_token
                )
        else:
            sentry_logger.info(
                "Lock not obtained for outbox charge authorization task - leaving "
                "the row pending for the next poll rather than assuming the "
                "current holder finished",
                extra={"task_id": self.task_id},
            )

    def outbox_request_refund(self, out_box_id, payload: dict):
        if self._paystack_unavailable(self._circuit.check_sync()):
            return

        amount = payload.get("amount")
        currency = payload.get("currency")
        transaction_reference = payload.get("transaction_reference")
        refund_id = payload.get("refund_id")
        customer_note = payload.get("customer_note")
        merchant_note = payload.get("merchant_note")
        reference = payload.get("reference")

        resource_token = str(uuid4())
        resource = self._redis_repo.access_resource_sync(
            f"refund:{refund_id}:request", resource_token
        )

        if resource:
            try:
                self._task_refund.request_refund(
                    amount,
                    currency,
                    refund_id,
                    transaction_reference,
                    customer_note,
                    merchant_note,
                    out_box_id,
                    reference,
                )
                self._circuit.record_success_sync()
            except Exception as exc:  # noqa: BLE001
                self._session.rollback()

                if isinstance(exc, PaystackException.ServiceException):
                    self._circuit.record_failure_sync()

                sentry_sdk.capture_exception(exc)
                sentry_logger.error(
                    "Error occured while requesting refund from outbox poller",
                    extra={"task_id": self.task_id, "refund_id": refund_id},
                )
            finally:
                self._redis_repo.release_lock_sync(
                    f"refund:{refund_id}:request", resource_token
                )
        else:
            sentry_logger.info(
                "Lock not obtained for outbox request refund task - leaving the "
                "row pending for the next poll rather than assuming the current "
                "holder finished",
                extra={"task_id": self.task_id},
            )

    def outbox_retry_refund(self, out_box_id, payload: dict):
        if self._paystack_unavailable(self._circuit.check_sync()):
            return

        bank_id = payload.get("bank_id")
        currency = payload.get("currency")
        refund_id = payload.get("refund_id")
        account_number = payload.get("account_number")
        existing_refund_id = payload.get("existing_refund_id")

        resource_token = str(uuid4())
        resource = self._redis_repo.access_resource_sync(
            f"refund:{refund_id}:retry", resource_token
        )

        if resource:
            try:
                self._task_refund.retry_refund(
                    bank_id,
                    refund_id,
                    existing_refund_id,
                    currency,
                    account_number,
                    out_box_id,
                )
                self._circuit.record_success_sync()
            except Exception as exc:  # noqa: BLE001
                # a failed Paystack call here (network hiccup, transient
                # 5xx/retryable 4xx, ...) shouldn't take down the rest of
                # this poll cycle's outbox rows, and the session needs to be
                # clean before the loop in process_outbox_task moves on to
                # the next one. Leave this row pending - the next poll (or
                # the original task's own retry) picks it back up.
                self._session.rollback()

                if isinstance(exc, PaystackException.ServiceException):
                    self._circuit.record_failure_sync()

                sentry_sdk.capture_exception(exc)
                sentry_logger.error(
                    "Error occured while retrying refund from outbox poller",
                    extra={"task_id": self.task_id, "refund_id": refund_id},
                )
            finally:
                self._redis_repo.release_lock_sync(
                    f"refund:{refund_id}:retry", resource_token
                )
        else:
            sentry_logger.info(
                "Lock not obtained for outbox retry refund task - leaving the "
                "row pending for the next poll rather than assuming the current "
                "holder finished",
                extra={"task_id": self.task_id},
            )

    def outbox_webhook_event(self, out_box_id, payload: dict):
        email_payload = None
        message_id = payload.get("message_id")

        resource_token = str(uuid4())
        resource = self._redis_repo.access_resource_sync(
            f"webhook:{message_id}", resource_token
        )

        if resource:
            email_payload = self._task_webhook._forward_to_webhook_event(
                payload, out_box_id
            )
            self._redis_repo.release_lock_sync(f"webhook:{message_id}", resource_token)
        else:
            sentry_logger.info(
                "Lock not obtained for outbox webhook event task - leaving the "
                "row pending for the next poll rather than assuming the current "
                "holder finished",
                extra={"task_id": self.task_id},
            )
        return email_payload

    def process_outbox_task(self):
        try:
            email_payload = None
            outbox_records = self._outbox_service._get_outbox_records(
                status=OutBoxEnum.PENDING
            )

            for outbox in outbox_records:
                if outbox.event_type == "charge_authorization":
                    self.outbox_charge_authorization(outbox.id, outbox.payload)
                elif outbox.event_type == "request_refund":
                    self.outbox_request_refund(outbox.id, outbox.payload)
                elif outbox.event_type == "retry_refund":
                    self.outbox_retry_refund(outbox.id, outbox.payload)
                elif outbox.event_type == "webhook":
                    email_payload = self.outbox_webhook_event(outbox.id, outbox.payload)

                # Each outbox_* call above only marks its row processed (via
                # OutBoxService.mark_processed_sync, shared with the original
                # task) once it actually acquires the lock and does the work.
                # A row left "pending" here means either it's still legitimately
                # in flight elsewhere, or its holder crashed before finishing -
                # either way the next poll will pick it back up.
            return email_payload
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while processing outbox rows",
                extra={"task_id": self.task_id},
            )

            raise
