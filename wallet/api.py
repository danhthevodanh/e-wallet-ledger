"""HTTP API. Run with:  uvicorn wallet.api:app --reload

Every request that moves money must carry an `Idempotency-Key` header: the
app on a flaky phone network will retry, and a retry must not pay twice.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import db
from .bank import FakeBank
from .ledger import IdempotencyConflict, InsufficientFunds, LedgerError, UnknownAccount
from .recon import reconcile
from .service import NotFound, WalletService


class NewWallet(BaseModel):
    owner: str = Field(min_length=1, max_length=100)


class TopupIn(BaseModel):
    wallet_id: int
    amount: int = Field(gt=0, le=100_000_000, description="dong")


class TransferIn(BaseModel):
    from_wallet_id: int
    to_wallet_id: int
    amount: int = Field(gt=0, le=100_000_000, description="dong")


class WithdrawIn(BaseModel):
    wallet_id: int
    amount: int = Field(gt=0, le=100_000_000, description="dong")


class BankOutcomes(BaseModel):
    outcomes: list[str]


def create_app(service: WalletService | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if service is None:  # running for real: own the pool
            pool = db.make_pool()
            db.apply_schema(pool)
            svc = WalletService(pool, FakeBank())
            svc.ensure_system_accounts()
            app.state.service = svc
            yield
            pool.close()
        else:                # tests hand in their own service
            app.state.service = service
            yield

    app = FastAPI(title="e-wallet-ledger", version="1.0.0", lifespan=lifespan)

    def svc(request: Request) -> WalletService:
        return request.app.state.service

    @app.exception_handler(LedgerError)
    async def ledger_error(_: Request, exc: LedgerError):
        status = {UnknownAccount: 404, NotFound: 404, InsufficientFunds: 422,
                  IdempotencyConflict: 409}.get(type(exc), 400)
        return JSONResponse({"detail": str(exc), "error": type(exc).__name__}, status_code=status)

    @app.post("/wallets", status_code=201)
    def open_wallet(body: NewWallet, request: Request):
        return svc(request).open_wallet(body.owner)

    @app.get("/wallets/{wallet_id}")
    def get_wallet(wallet_id: int, request: Request):
        return svc(request).wallet(wallet_id)

    @app.post("/topups")
    def topup(body: TopupIn, request: Request, idempotency_key: str = Header(min_length=8)):
        return svc(request).topup(body.wallet_id, body.amount, idempotency_key)

    @app.get("/topups/{topup_id}")
    def get_topup(topup_id: int, request: Request):
        return svc(request).get_topup(topup_id)

    @app.post("/transfers")
    def transfer(body: TransferIn, request: Request, idempotency_key: str = Header(min_length=8)):
        return svc(request).transfer(body.from_wallet_id, body.to_wallet_id, body.amount,
                                     idempotency_key)

    @app.post("/withdrawals")
    def withdraw(body: WithdrawIn, request: Request, idempotency_key: str = Header(min_length=8)):
        return svc(request).withdraw(body.wallet_id, body.amount, idempotency_key)

    @app.get("/withdrawals/{withdrawal_id}")
    def get_withdrawal(withdrawal_id: int, request: Request):
        return svc(request).get_withdrawal(withdrawal_id)

    # ---- operations endpoints (would sit behind staff auth in real life) ----
    @app.get("/admin/verify")
    def verify(request: Request):
        problems = svc(request).verify()
        return {"ok": not problems, "problems": problems}

    @app.post("/admin/reconcile")
    def run_reconcile(request: Request):
        s = svc(request)
        report = reconcile(s, s.bank.statement())
        return {"clean": report.clean, "matched": report.matched,
                "settled_succeeded": report.settled_succeeded,
                "settled_failed": report.settled_failed, "flagged": report.flagged}

    @app.post("/admin/fake-bank/next")
    def fake_bank_next(body: BankOutcomes, request: Request):
        try:
            svc(request).bank.queue(*body.outcomes)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"queued": body.outcomes}

    return app


app = create_app()
