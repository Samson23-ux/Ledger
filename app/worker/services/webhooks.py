from datetime import UTC, datetime

import sentry_sdk
import sentry_sdk.logger as sentry_logger
from sqlalchemy.orm import Session

from app.api.models.enum import (
    ChannelEnum,
    RefundStatus,
    SourceEnum,
    TransactionStatus,
    WalletCreditType,
)
from app.api.models.refunds import Refund
from app.api.models.transactions import PaymentTransaction
from app.api.repo.authorization_codes import AuthCodeRepository
from app.api.repo.email import EmailRepository
from app.api.repo.outbox import OutBoxRepository
from app.api.repo.refund_state import RefundStateRepository
from app.api.repo.refunds import RefundRepository
from app.api.repo.transaction_state import TransactionStateRepository
from app.api.repo.transactions import TransactionRepository
from app.api.repo.wallet_credits import WalletCreditRepository
from app.api.repo.webhook_events import WebhookEventRepository
from app.api.schemas.authorization_codes import AuthCodesCreate
from app.api.schemas.refund_state import RefundStateCreate
from app.api.schemas.transaction_state import TransactionStateCreate
from app.api.schemas.wallet_credits import WalletCreditCreate
from app.api.services.authorization_codes import AuthCodeService
from app.api.services.email import EmailService
from app.api.services.outbox import OutBoxService
from app.api.services.payment_gateway import Transaction
from app.api.services.refund_state import RefundStateService
from app.api.services.refunds import RefundService
from app.api.services.thread_pool import ThreadPool
from app.api.services.transaction_state import TransactionStateService
from app.api.services.transactions import TransactionService
from app.api.services.wallet_credits import WalletCreditService
from app.api.services.webhook_events import WebhookEventService
from app.core.config import get_settings
from app.email_texts import (
    refund_failed_message,
    refund_needs_attention_message,
    refund_processed_message,
    rejected_transaction_message,
    successful_transaction_message,
)
from app.worker.core import http_client
from app.worker.services.email import TaskEmail

SETTINGS = get_settings()


class TaskWebhook:
    def __init__(self, task_id: str, session: Session):
        self.task_id = task_id
        self._session = session

        self._refund_service = RefundService(
            pool=ThreadPool(), refund_repo=RefundRepository(sync_session=self._session)
        )
        self._refund_state_service = RefundStateService(
            state_repo=RefundStateRepository(sync_session=self._session)
        )
        self._email_service = EmailService(
            email_repo=EmailRepository(sync_session=self._session)
        )

        self._task_email = TaskEmail(self._session)
        self._auth_code_service = AuthCodeService(
            code_repo=AuthCodeRepository(sync_session=self._session)
        )
        self._gateway = Transaction(
            api_key=SETTINGS.PAYSTACK_API_KEY, client=http_client()
        )

        self._transaction_service = TransactionService(
            pool=ThreadPool(),
            transaction_repo=TransactionRepository(sync_session=self._session),
        )
        self._transaction_state_service = TransactionStateService(
            state_repo=TransactionStateRepository(sync_session=self._session)
        )
        self._out_box_service = OutBoxService(
            out_box_repo=OutBoxRepository(sync_session=self._session)
        )
        self._wallet_credit_service = WalletCreditService(
            credit_repo=WalletCreditRepository(sync_session=self._session)
        )
        self._webhook_event_service = WebhookEventService(
            webhook_repo=WebhookEventRepository(sync_session=self._session)
        )

    def _process_success_event(
        self, transaction: PaymentTransaction, payload: dict, source: str = SourceEnum.WEBHOOK
    ):
        wallet = transaction.wallet
        wallet.balance += transaction.amount

        wallet_credit_create = WalletCreditCreate(
            wallet_id=wallet.id,
            payment_transaction_id=transaction.id,
            type=WalletCreditType.CREDIT,
            amount=transaction.amount,
        )
        self._wallet_credit_service._create_wallet_credit_sync(wallet_credit_create)

        transaction.wallet_credited = True
        transaction.paid_at = datetime.now(UTC)

        transaction.status = TransactionStatus.SUCCESS
        transaction.card_expires_at = datetime(
            int(payload.get("expiry_year")),
            int(payload.get("expiry_month")),
            1,
            tzinfo=UTC,
        )
        transaction.gateway_response = payload.get("gateway_response")

        if transaction.channel == ChannelEnum.CARD:
            transaction.authorization_code = payload.get("authorization_code")

            auth_code = AuthCodesCreate(
                wallet_id=transaction.wallet_id,
                code=payload.get("authorization_code"),
                exp_month=payload.get("expiry_month"),
                exp_year=payload.get("expiry_year"),
                card_type=payload.get("card_type"),
                country_code=payload.get("country_code"),
                reusable=payload.get("code_reusable"),
            )

            self._auth_code_service._create_auth_code(auth_code)
        elif transaction.channel == ChannelEnum.BANK_TRANSFER:
            transaction.bank_transfer_account_number = payload.get(
                "sender_bank_account_number"
            )

        wallet.updated_at = datetime.now(UTC)
        transaction.updated_at = datetime.now(UTC)

        state_create: TransactionStateCreate = TransactionStateCreate(
            transaction_id=transaction.id,
            status=TransactionStatus.SUCCESS,
            source=source,
        )

        return transaction, state_create

    def transaction_success_event(self, payload: dict):
        try:
            transaction = self._transaction_service._get_transaction_sync(
                paystack_reference=payload.get("reference")
            )

            if transaction and not transaction.wallet_credited:
                transaction, state_create = self._process_success_event(
                    transaction, payload
                )

                self._transaction_service._update_transaction_sync(transaction)
                self._transaction_state_service._create_transaction_state_sync(
                    state_create
                )

                email_message = successful_transaction_message(
                    transaction.amount,
                    transaction.currency,
                    transaction.paystack_reference,
                )

                user_email = transaction.user.email or transaction.user.google_email
                email_payload = self._task_email.create_email(
                    "Wallet Funded", email_message, user_email
                )

                sentry_logger.info(
                    "Transaction success event received successfully",
                    extra={"task_id": self.task_id},
                )
                return email_payload
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while crediting wallet on sucessful transaction in task",
                extra={"task_id": self.task_id},
            )

            raise

    def transfer_reject_event(self, payload: dict):
        try:
            transaction_id = payload.get("transaction_id")

            received_transaction = self._gateway.fetch_transaction(transaction_id)

            if received_transaction:
                transaction = self._transaction_service._get_transaction_sync(
                    paystack_reference=received_transaction["data"]["reference"]
                )

                if transaction:
                    transaction.status = TransactionStatus.REJECTED
                    transaction.updated_at = datetime.now(UTC)

                    state_create: TransactionStateCreate = TransactionStateCreate(
                        transaction_id=transaction.id,
                        status=TransactionStatus.REJECTED,
                        source=SourceEnum.WEBHOOK,
                    )

                    self._transaction_service._update_transaction_sync(transaction)
                    self._transaction_state_service._create_transaction_state_sync(
                        state_create
                    )

                    email_message = rejected_transaction_message(
                        transaction.amount,
                        transaction.currency,
                        transaction.paystack_reference,
                    )

                    user_email = transaction.user.email or transaction.user.google_email
                    email_payload = self._task_email.create_email(
                        "Transfer Rejected", email_message, user_email
                    )

                    sentry_logger.info(
                        "Transaction rejected event received successfully",
                        extra={"task_id": self.task_id},
                    )
                    return email_payload
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while processing rejected transaction in task",
                extra={"task_id": self.task_id},
            )

            raise

    def refund_processing_event(self, payload: dict):
        try:
            transaction = self._transaction_service._get_transaction_sync(
                paystack_reference=payload.get("reference")
            )

            if transaction:
                refund = self._refund_service._get_refund_sync(
                    payment_transaction_id=transaction.id
                )

                if refund:
                    state_create = RefundStateCreate(
                        refund_id=refund.id,
                        status=RefundStatus.PROCESSING,
                        source=SourceEnum.WEBHOOK,
                    )

                    refund.status = RefundStatus.PROCESSING
                    refund.updated_at = datetime.now(UTC)

                    self._refund_service._update_refund_sync(refund)
                    self._refund_state_service._create_refund_state_sync(state_create)

                    sentry_logger.info(
                        "Refund processing event received successfully",
                        extra={"task_id": self.task_id},
                    )
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while processing processing refund event in task",
                extra={"task_id": self.task_id},
            )

            raise

    def refund_needs_attention_event(self, payload: dict):
        try:
            transaction = self._transaction_service._get_transaction_sync(
                paystack_reference=payload.get("reference")
            )

            if transaction:
                refund = self._refund_service._get_refund_sync(
                    payment_transaction_id=transaction.id
                )

                if refund:
                    state_create = RefundStateCreate(
                        refund_id=refund.id,
                        status=RefundStatus.NEEDS_ATTENTION,
                        source=SourceEnum.WEBHOOK,
                    )

                    refund.status = RefundStatus.NEEDS_ATTENTION
                    refund.updated_at = datetime.now(UTC)

                    self._refund_service._update_refund_sync(refund)
                    self._refund_state_service._create_refund_state_sync(state_create)

                    email_message = refund_needs_attention_message(
                        refund.amount, refund.currency, transaction.paystack_reference
                    )

                    user_email = refund.user.email or refund.user.google_email
                    email_payload = self._task_email.create_email(
                        "Refund Needs Attention", email_message, user_email
                    )

                    sentry_logger.info(
                        "Refund needs attention event received successfully",
                        extra={"task_id": self.task_id},
                    )
                    return email_payload
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while processing needs attention refund event in task",
                extra={"task_id": self.task_id},
            )

            raise

    def _refund_processed(
        self, transaction: PaymentTransaction, refund: Refund, source: str = SourceEnum.WEBHOOK
    ):
        wallet = transaction.wallet

        wallet.balance -= refund.amount
        wallet.updated_at = datetime.now(UTC)

        wallet_credit_create = WalletCreditCreate(
            wallet_id=wallet.id,
            payment_transaction_id=transaction.id,
            type=WalletCreditType.DEBIT,
            amount=refund.amount,
        )
        self._wallet_credit_service._create_wallet_credit_sync(wallet_credit_create)

        state_create = RefundStateCreate(
            refund_id=refund.id,
            status=RefundStatus.PROCESSED,
            source=source,
        )

        refund.status = RefundStatus.PROCESSED
        refund.wallet_debited = True

        refund.refunded_at = datetime.now(UTC)
        refund.updated_at = datetime.now(UTC)

        return refund, state_create

    def refund_processed_event(self, payload: dict):
        try:
            transaction = self._transaction_service._get_transaction_sync(
                paystack_reference=payload.get("reference")
            )

            if transaction:
                refund = self._refund_service._get_refund_sync(
                    payment_transaction_id=transaction.id
                )

                if refund and not refund.wallet_debited:
                    refund, state_create = self._refund_processed(transaction, refund)

                    self._refund_service._update_refund_sync(refund)
                    self._refund_state_service._create_refund_state_sync(state_create)

                    email_message = refund_processed_message(
                        refund.amount, refund.currency, transaction.paystack_reference
                    )

                    user_email = refund.user.email or refund.user.google_email
                    email_payload = self._task_email.create_email(
                        "Refund Processed", email_message, user_email
                    )

                    sentry_logger.info(
                        "Refund processed event received successfully",
                        extra={"task_id": self.task_id},
                    )
                    return email_payload
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while processing processed refund event in task",
                extra={"task_id": self.task_id},
            )

            raise

    def refund_failed_event(self, payload: dict):
        try:
            transaction = self._transaction_service._get_transaction_sync(
                paystack_reference=payload.get("reference")
            )

            if transaction:
                refund = self._refund_service._get_refund_sync(
                    payment_transaction_id=transaction.id
                )

                if refund:
                    state_create = RefundStateCreate(
                        refund_id=refund.id,
                        status=RefundStatus.FAILED,
                        source=SourceEnum.WEBHOOK,
                    )

                    refund.status = RefundStatus.FAILED
                    refund.updated_at = datetime.now(UTC)

                    self._refund_service._update_refund_sync(refund)
                    self._refund_state_service._create_refund_state_sync(state_create)

                    email_message = refund_failed_message(
                        refund.amount, refund.currency, transaction.paystack_reference
                    )

                    user_email = refund.user.email or refund.user.google_email
                    email_payload = self._task_email.create_email(
                        "Refund Failed", email_message, user_email
                    )

                    sentry_logger.info(
                        "Refund failed event received successfully",
                        extra={"task_id": self.task_id},
                    )
                    return email_payload
        except Exception as exc:
            sentry_sdk.capture_exception(exc)
            sentry_logger.error(
                "Error occured while processing failed refund event in task",
                extra={"task_id": self.task_id},
            )

            raise

    def _forward_to_webhook_event(self, payload: dict, out_box_id: str):
        res = None
        event = payload.get("event")

        if event == "charge.success":
            res = self.transaction_success_event(payload)
        elif event == "bank.transfer.rejected":
            res = self.transfer_reject_event(payload)
        elif event == "refund.processing":
            res = self.refund_processing_event(payload)
        elif event == "refund.processed":
            res = self.refund_processed_event(payload)
        elif event == "refund.failed":
            res = self.refund_failed_event(payload)
        elif event == "refund.needs-attention":
            res = self.refund_needs_attention_event(payload)

        self._out_box_service.mark_processed_sync(out_box_id)

        webhook_event_id = payload.get("webhook_event_id")
        if webhook_event_id:
            webhook_event = self._webhook_event_service._get_webhook_event_sync(
                id=webhook_event_id
            )
            if webhook_event:
                self._webhook_event_service.mark_processed_sync(webhook_event)

        return res
