from uuid import uuid4

import psycopg2
import sentry_sdk
import sentry_sdk.logger as sentry_logger
from celery.exceptions import Reject
from paystack import exceptions as PaystackException

from app.api.services.circuit_breaker import CircuitBreaker
from app.core.config import get_settings
from app.core.exceptions import MaxRetriesError
from app.worker.celery_app import celery_app
from app.worker.core import get_db_session, get_redis_repo
from app.worker.services.transactions import TaskTransaction
from app.worker.tasks.base import BaseTaskWithFailure

SETTINGS = get_settings()


@celery_app.task(bind=True, base=BaseTaskWithFailure)
def charge_authorization(
    self,
    out_box_id: str,
    email: str,
    amount: str,
    currency: str,
    message_id: str,
    transaction_id: str,
    authorization_code: str,
    reference: str,
):
    task_id = self.request.id
    redis_repo = get_redis_repo()

    # checked before touching the DB/lock at all - if paystack is already
    # known to be down, don't spend a lock acquisition and a DB round trip
    # attempting a call that's going to fail anyway
    circuit = CircuitBreaker(redis=redis_repo)
    state = circuit.check_sync()
    if not state["is_healthy"]:
        sentry_logger.info(
            "Paystack circuit open, rejecting without attempting the call",
            extra={"task_id": task_id, "retry_after": state["retry_after"]},
        )
        raise Reject(reason=f"Paystack circuit open until {state['retry_after']}")

    try:
        session = next(get_db_session())

        task_transaction = TaskTransaction(task_id, session)

        resource_token = str(uuid4())
        resource = redis_repo.access_resource_sync(
            f"charge:{transaction_id}", resource_token
        )  # acquire resource with redis lock

        # idempotency check against retries
        idempotency_key = redis_repo.get_idempotency_key(f"charge:{message_id}")

        if resource and not idempotency_key:
            task_transaction.charge_authorization(
                email,
                amount,
                currency,
                authorization_code,
                transaction_id,
                out_box_id,
                reference,
            )
            session.commit()
            circuit.record_success_sync()

            redis_repo.release_lock_sync(f"charge:{transaction_id}", resource_token)
            redis_repo.mark_idempotency_key(
                f"charge:{message_id}", "1", SETTINGS.IDEMPOTENCY_KEY_TTL
            )

        if not resource:
            sentry_logger.info(
                "Lock not obtained for charge authorization task",
                extra={"task_id": task_id},
            )
    except (
        psycopg2.InternalError,
        psycopg2.InterfaceError,
        PaystackException.ServiceException,
        psycopg2.extensions.TransactionRollbackError,
    ) as exc:
        if isinstance(exc, PaystackException.ServiceException):
            circuit.record_failure_sync()

        try:
            session.rollback()

            raise self.retry(
                exc=MaxRetriesError(str(exc)), countdown=self._backoff_countdown()
            )
        except MaxRetriesError as exc:
            session.rollback()

            sentry_sdk.capture_exception(exc)
            raise Reject(reason=exc)
    except Exception as exc:  # noqa: BLE001
        session.rollback()

        sentry_sdk.capture_exception(exc)
        raise Reject(reason=exc)
