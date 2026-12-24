"""Authenticated app controls; mounted under the existing backend token middleware."""
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,StrictBool,StrictInt
import t212_account_control as c

router=APIRouter(prefix='/ai')

class ModeRequest(BaseModel):
    mode:str
    revision:StrictInt
    confirm_live:StrictBool=False
    class Config:extra='forbid'

@router.get('/control')
def control():
    return dict(c.state(),live_readiness=c.readiness(),worker=c.read(c.ROOT/'worker-status.json',{}))

@router.post('/control')
def change(body:ModeRequest):
    try:return c.request_mode(body.mode,body.revision,body.confirm_live)
    except c.ControlError as exc:raise HTTPException(status_code=409,detail=str(exc))

@router.get('/accounts/{mode}')
def account(mode:str):
    try:return c.account_view(mode)
    except c.ControlError as exc:raise HTTPException(status_code=400,detail=str(exc))

@router.post('/accounts/{mode}/refresh')
def refresh(mode:str):
    if mode not in ('practice','live'):raise HTTPException(status_code=400,detail='Unknown account')
    try:
        from t212_account_worker import refresh_account
        with c.locked('account-worker.lock',nonblocking=True):refresh_account(mode)
    except BlockingIOError:
        return dict(c.account_view(mode),refresh_pending=True)
    except Exception:
        raise HTTPException(status_code=502,detail='Broker account refresh failed; existing data may be stale')
    return c.account_view(mode)


class FundingRequest(BaseModel):
    funding_gbp:float
    revision:StrictInt
    class Config:extra='forbid'

@router.post('/funding')
def funding(body:FundingRequest):
    try:return c.set_funding(body.funding_gbp,body.revision)
    except c.ControlError as exc:raise HTTPException(status_code=409,detail=str(exc))
