import asyncio
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID, uuid4, uuid7

import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from paystack import exceptions as PaystackException
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import sessionmaker as sync_sessionmaker

from app.api.models.enum import ChannelEnum, OutBoxEnum, TransactionStatus
from app.api.models.outbox import OutBox
from app.api.models.transactions import PaymentTransaction
from app.api.models.user import User
from app.api.models.wallet_credits import WalletCredit
from app.api.models.wallets import Wallet
from app.api.services.circuit_breaker import CircuitBreaker
from app.core.config import get_settings
from app.core.security import Security
from app.database.session import get_session
from app.deps import get_redis_client
from app.main import app
from app.worker.services.webhooks import TaskWebhook
from app.worker.tasks.outbox import outbox_task
from test.test_wallets import mock_paystack_response

TEST_PASSWORD = "test_password123"


def unique_initialize_transaction_res() -> dict:
    """Real-commit tests (real_commit_client) persist for real, unlike the
    rollback-isolated ones - reusing test_wallets.py's fixed reference
    across more than one of them collides on payment_transactions'
    reference unique constraint. Each caller needs its own."""
    reference = str(uuid4())
    return {
        "status": True,
        "message": "Authorization URL created",
        "data": {
            "authorization_url": f"https://checkout.paystack.com/{reference}",
            "access_code": reference,
            "reference": reference,
        },
    }


def _sync_test_engine():
    """A plain sync engine against the same physical test database the
    async fixtures create/drop - needed to exercise worker-side (sync
    session) code directly, since Celery tasks never run sync in tests."""
    sync_url = get_settings().ASYNC_TEST_DB_URL.replace(
        "postgresql+asyncpg", "postgresql+psycopg2"
    )
    return create_engine(sync_url)


@pytest_asyncio.fixture
async def real_commit_client(async_engine: AsyncEngine, test_redis_client):
    maker = async_sessionmaker(
        bind=async_engine, class_=AsyncSession, expire_on_commit=False
    )

    async def get_test_session():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_session] = get_test_session
    app.dependency_overrides[get_redis_client] = lambda: test_redis_client

    async with LifespanManager(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://localhost/api/v1"
    ) as client:
        yield client

    app.dependency_overrides.clear()


async def create_and_login_user(client: httpx.AsyncClient, email: str) -> tuple:
    """Bypasses the OTP/email signup flow entirely - inserts an
    already-verified user + empty wallet directly (same trick
    test_wallets.py's own fixtures use for a ready-made row), then logs
    in for real to get a working access token."""
    security = Security()
    hashed = await security.hash_password(TEST_PASSWORD)

    engine = _sync_test_engine()
    Session = sync_sessionmaker(bind=engine)
    with Session() as session:
        user = User(
            id=uuid7(),
            type="email",
            first_name="test",
            last_name="user",
            email=email,
            hashed_password=hashed,
            is_active=True,
            is_verified=True,
        )
        session.add(user)
        session.flush()

        wallet = Wallet(id=uuid7(), user_id=user.id, balance=Decimal(0))
        session.add(wallet)
        session.commit()

        user_id, wallet_id = user.id, wallet.id
    engine.dispose()

    res = await client.post(
        "/auth/login",
        json={"email": email, "password": TEST_PASSWORD},
        headers={"env": "test"},
    )
    token = res.json()["data"]["access_token"]
    return token, user_id, wallet_id


class TestConcurrentDuplicateFundRequest:
    """The insert-and-compare fix in fund_wallet exists specifically to
    guarantee this: two requests racing on the same idempotency_key must
    still only ever call Paystack once, because Postgres blocks the
    second INSERT...ON CONFLICT until the first's transaction resolves."""

    @pytest.mark.asyncio
    async def test_concurrent_duplicate_request_calls_paystack_once(
        self, real_commit_client: httpx.AsyncClient
    ):
        token, _, _ = await create_and_login_user(
            real_commit_client, f"concurrent-{uuid4()}@example.com"
        )

        response = unique_initialize_transaction_res()
        idempotency_key = str(uuid4())
        fund_payload = {"channel": "card", "amount": "500.00"}
        headers = {
            "Authorization": f"Bearer {token}",
            "x-idempotency-key": idempotency_key,
            "env": "test",
        }

        with patch("app.api.services.payment_gateway.paystack") as paystack_mock:
            paystack_mock.Transaction.initialize.return_value = mock_paystack_response(
                response
            )

            results = await asyncio.gather(
                real_commit_client.post(
                    "/wallets/me/fund", json=fund_payload, headers=headers
                ),
                real_commit_client.post(
                    "/wallets/me/fund", json=fund_payload, headers=headers
                ),
            )

        paystack_mock.Transaction.initialize.assert_called_once()

        for res in results:
            assert res.status_code == 302
            assert res.headers["location"] == response["data"]["authorization_url"]


class TestSequentialDuplicateFundRequest:
    @pytest.mark.asyncio
    async def test_second_real_request_does_not_call_paystack_again(
        self, real_commit_client: httpx.AsyncClient
    ):
        token, _, _ = await create_and_login_user(
            real_commit_client, f"sequential-{uuid4()}@example.com"
        )

        response = unique_initialize_transaction_res()
        idempotency_key = str(uuid4())
        fund_payload = {"channel": "card", "amount": "500.00"}
        headers = {
            "Authorization": f"Bearer {token}",
            "x-idempotency-key": idempotency_key,
            "env": "test",
        }

        with patch("app.api.services.payment_gateway.paystack") as paystack_mock:
            paystack_mock.Transaction.initialize.return_value = mock_paystack_response(
                response
            )

            first = await real_commit_client.post(
                "/wallets/me/fund", json=fund_payload, headers=headers
            )
            second = await real_commit_client.post(
                "/wallets/me/fund", json=fund_payload, headers=headers
            )

        paystack_mock.Transaction.initialize.assert_called_once()
        assert first.status_code == 302
        assert second.status_code == 302
        assert first.headers["location"] == second.headers["location"]


class TestCircuitBreakerTripsFromRealFailures:
    """test_fund_wallet_service_unavailable_when_circuit_open (test_wallets.py)
    covers "given an already-open circuit, reject" via a pre-seeded redis
    hash. This covers the other half: repeated real failures must actually
    drive the breaker open in the first place."""

    @pytest.mark.asyncio
    async def test_repeated_paystack_failures_trip_circuit_open(
        self, async_client: httpx.AsyncClient, login: httpx.Response, wallet, paystack
    ):
        access_token = login.json()["data"]["access_token"]
        paystack.Transaction.initialize.side_effect = (
            PaystackException.ServiceException(status=503, reason="Service Unavailable")
        )

        for _ in range(CircuitBreaker.FAILURE_THRESHOLD):
            res = await async_client.post(
                "/wallets/me/fund",
                json={"channel": "card", "amount": "500.00"},
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "x-idempotency-key": str(uuid4()),
                    "env": "test",
                },
            )
            assert res.status_code == 503

        # the breaker should now be open - the next attempt is rejected
        # without ever touching paystack again
        paystack.Transaction.initialize.reset_mock()
        paystack.Transaction.initialize.side_effect = (
            PaystackException.ServiceException(status=503, reason="Service Unavailable")
        )

        res = await async_client.post(
            "/wallets/me/fund",
            json={"channel": "card", "amount": "500.00"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "x-idempotency-key": str(uuid4()),
                "env": "test",
            },
        )

        assert res.status_code == 503
        paystack.Transaction.initialize.assert_not_called()


class TestDuplicateWebhookDoesNotDoubleCredit:
    """Router-level dedup (webhook_events unique index) stops a second
    identical POST from even dispatching a task. This covers the deeper,
    independent guard: even if TaskWebhook.transaction_success_event ran
    twice for the same transaction, the wallet must only be credited once."""

    def test_duplicate_charge_success_event_credits_wallet_once(self):
        engine = _sync_test_engine()
        Session = sync_sessionmaker(bind=engine)

        with Session() as session:
            user = User(
                id=uuid7(),
                type="email",
                first_name="test",
                last_name="user",
                email=f"dup-webhook-{uuid4()}@example.com",
                hashed_password="unused",
                is_active=True,
                is_verified=True,
            )
            session.add(user)
            session.flush()

            wallet = Wallet(id=uuid7(), user_id=user.id, balance=Decimal(0))
            session.add(wallet)
            session.flush()

            reference = str(uuid4())
            transaction = PaymentTransaction(
                id=uuid7(),
                idempotency_key=str(uuid4()),
                user_id=user.id,
                wallet_id=wallet.id,
                reference=reference,
                amount=Decimal("500.00"),
                channel=ChannelEnum.BANK_TRANSFER,
                status=TransactionStatus.PENDING,
            )
            session.add(transaction)
            session.commit()

            payload = {
                "reference": reference,
                "gateway_response": "Successful",
                "expiry_year": "2030",
                "expiry_month": "12",
            }

            task_webhook = TaskWebhook("test-task", session)

            task_webhook.transaction_success_event(payload)
            session.commit()

            # the exact same event, arriving again
            task_webhook.transaction_success_event(payload)
            session.commit()

            session.refresh(wallet)
            assert wallet.balance == Decimal("500.00")

            credits = (
                session.execute(
                    select(WalletCredit).where(
                        WalletCredit.payment_transaction_id == transaction.id
                    )
                )
                .scalars()
                .all()
            )
            assert len(credits) == 1
        engine.dispose()


class TestBankTransferRejectedDoesNotCreditWallet:
    def test_bank_transfer_rejected_event_leaves_wallet_untouched(self):
        engine = _sync_test_engine()
        Session = sync_sessionmaker(bind=engine)

        with Session() as session:
            user = User(
                id=uuid7(),
                type="email",
                first_name="test",
                last_name="user",
                email=f"reject-{uuid4()}@example.com",
                hashed_password="unused",
                is_active=True,
                is_verified=True,
            )
            session.add(user)
            session.flush()

            wallet = Wallet(id=uuid7(), user_id=user.id, balance=Decimal(0))
            session.add(wallet)
            session.flush()

            reference = str(uuid4())
            transaction = PaymentTransaction(
                id=uuid7(),
                idempotency_key=str(uuid4()),
                user_id=user.id,
                wallet_id=wallet.id,
                reference=reference,
                amount=Decimal("500.00"),
                channel=ChannelEnum.BANK_TRANSFER,
                status=TransactionStatus.PENDING,
            )
            session.add(transaction)
            session.commit()

            task_webhook = TaskWebhook("test-task", session)

            with patch(
                "app.api.services.payment_gateway.paystack"
            ) as paystack_mock:
                paystack_mock.Transaction.fetch.return_value = mock_paystack_response(
                    {"data": {"reference": reference}}
                )
                task_webhook.transfer_reject_event({"transaction_id": 12345})
            session.commit()

            session.refresh(wallet)
            session.refresh(transaction)

            assert wallet.balance == Decimal(0)
            assert transaction.status == TransactionStatus.REJECTED
        engine.dispose()


class TestOutboxChargeRetry:
    """A worker can crash after sending a charge to Paystack but before it
    marked the outbox row processed, so the poller retries the charge with
    the same reference. A 409 (Paystack already has that reference) must
    close the row without recharging or counting as an outage; a real
    Paystack outage must leave the row pending and count against the
    circuit breaker."""

    @staticmethod
    def _seed_crashed_charge(session_factory) -> tuple[str, UUID, UUID]:
        """What a crash leaves behind: transaction and outbox row both still
        pending, sharing the reference already sent to Paystack."""
        with session_factory() as session:
            user = User(
                id=uuid7(),
                type="email",
                first_name="test",
                last_name="user",
                email=f"outbox-retry-{uuid4()}@example.com",
                hashed_password="unused",
                is_active=True,
                is_verified=True,
            )
            session.add(user)
            session.flush()

            wallet = Wallet(id=uuid7(), user_id=user.id, balance=Decimal(0))
            session.add(wallet)
            session.flush()

            reference = str(uuid4())
            transaction = PaymentTransaction(
                id=uuid7(),
                idempotency_key=str(uuid4()),
                user_id=user.id,
                wallet_id=wallet.id,
                reference=reference,
                authorization_code="AUTH_test",
                amount=Decimal("500.00"),
                channel=ChannelEnum.CARD,
                status=TransactionStatus.PENDING,
            )
            session.add(transaction)
            session.flush()

            outbox = OutBox(
                id=uuid7(),
                event_type="charge_authorization",
                payload={
                    "email": user.email,
                    "amount": "500.00",
                    "currency": "NGN",
                    "authorization_code": "AUTH_test",
                    "transaction_id": str(transaction.id),
                    "reference": reference,
                },
                status=OutBoxEnum.PENDING,
            )
            session.add(outbox)
            session.commit()

            return reference, transaction.id, outbox.id

    @staticmethod
    def _run_poller(session_factory) -> None:
        # the task opens its own DB session via get_db_session(); point it
        # at the test database so it sees (and commits) the seeded rows
        def test_db_session():
            with session_factory() as session:
                yield session

        with patch("app.worker.tasks.outbox.get_db_session", test_db_session):
            result = outbox_task.apply()

        assert result.successful(), result.traceback

    @staticmethod
    def _calls_for(charge_mock, reference: str) -> list:
        # other real-commit tests can leave pending rows behind for the
        # poller, so only count the calls made for this test's reference
        return [
            c for c in charge_mock.call_args_list if c.kwargs["reference"] == reference
        ]

    @pytest.mark.asyncio
    async def test_conflict_marks_outbox_processed_and_is_not_charged_again(
        self, async_engine: AsyncEngine, test_redis_client
    ):
        engine = _sync_test_engine()
        Session = sync_sessionmaker(bind=engine)
        reference, transaction_id, outbox_id = self._seed_crashed_charge(Session)

        # patch the SDK the gateway wrapper calls, so the worker's own
        # gateway (and its error-handling decorator) still runs for real
        with patch("app.api.services.payment_gateway.paystack") as paystack_mock:
            charge = paystack_mock.Transaction.charge_authorization
            charge.side_effect = PaystackException.ApiException(
                status=409, reason="Duplicate Transaction Reference"
            )

            self._run_poller(Session)

            assert len(self._calls_for(charge, reference)) == 1

            with Session() as session:
                outbox = session.get(OutBox, outbox_id)
                transaction = session.get(PaymentTransaction, transaction_id)

                assert outbox.status == OutBoxEnum.COMPLETED
                assert outbox.processed_at is not None
                # a 409 only proves Paystack has the charge, not its outcome -
                # the webhook / reconciliation path settles the transaction
                assert transaction.status == TransactionStatus.PENDING

            assert await test_redis_client.get(f"charge:{transaction_id}") is None
            circuit = await test_redis_client.hgetall("paystack:circuit")
            assert circuit["failures"] == "0"
            assert circuit["state"] == "closed"

            charge.reset_mock()
            self._run_poller(Session)

            assert not self._calls_for(charge, reference)

        engine.dispose()

    @pytest.mark.asyncio
    async def test_outage_leaves_outbox_pending_and_counts_as_failure(
        self, async_engine: AsyncEngine, test_redis_client
    ):
        engine = _sync_test_engine()
        Session = sync_sessionmaker(bind=engine)
        reference, transaction_id, outbox_id = self._seed_crashed_charge(Session)

        with patch("app.api.services.payment_gateway.paystack") as paystack_mock:
            charge = paystack_mock.Transaction.charge_authorization
            # ServiceException subclasses ApiException - it must not be
            # mistaken for the 409 "already processed" case
            charge.side_effect = PaystackException.ServiceException(
                status=503, reason="Service Unavailable"
            )

            self._run_poller(Session)

            assert len(self._calls_for(charge, reference)) == 1

        with Session() as session:
            outbox = session.get(OutBox, outbox_id)
            transaction = session.get(PaymentTransaction, transaction_id)

            # still pending, so the next poll retries it with the same reference
            assert outbox.status == OutBoxEnum.PENDING
            assert outbox.processed_at is None
            assert transaction.status == TransactionStatus.PENDING

        assert await test_redis_client.get(f"charge:{transaction_id}") is None
        circuit = await test_redis_client.hgetall("paystack:circuit")
        assert circuit["failures"] == "1"
        assert circuit["state"] == "closed"

        engine.dispose()
