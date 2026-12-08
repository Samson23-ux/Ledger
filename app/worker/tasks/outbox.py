import psycopg2
import sentry_sdk
from celery.exceptions import Reject
from paystack import exceptions as PaystackException

from app.core.config import get_settings
from app.core.exceptions import MaxRetriesError
from app.worker.celery_app import celery_app
from app.worker.core import get_db_session, get_redis_repo
from app.worker.services.outbox import OutBoxTask
from app.worker.tasks.base import BaseTaskWithFailure
from app.worker.tasks.email import send_email

SETTINGS = get_settings()


@celery_app.task(bind=True, base=BaseTaskWithFailure)
def outbox_task(self):
    try:
        task_id = self.request.id

        redis_repo = get_redis_repo()
        session = next(get_db_session())

        idempotency_key = redis_repo.get_idempotency_key(f"outbox:{task_id}")

        if not idempotency_key:
            outbox = OutBoxTask(task_id, session)
            email_payload = outbox.process_outbox_task()

            session.commit()

            if email_payload:
                send_email.apply_async(priority=3, kwargs=email_payload)

            redis_repo.mark_idempotency_key(
                f"outbox:{task_id}", "1", SETTINGS.IDEMPOTENCY_KEY_TTL
            )
    except (
        psycopg2.InternalError,
        psycopg2.InterfaceError,
        PaystackException.ServiceException,
        psycopg2.extensions.TransactionRollbackError,
    ) as exc:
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
