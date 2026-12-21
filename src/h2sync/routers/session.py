import hmac

from fastapi import APIRouter, HTTPException, Request, Response

from h2sync.deps import SESSION_COOKIE, StateDep
from h2sync.schemas import SessionIn

router = APIRouter(prefix="/api/session", tags=["session"])


@router.get("")
def session(request: Request, state: StateDep) -> dict:
    return {"required": state.password is not None, "signed_in": state.signed_in(request)}


@router.post("")
def sign_in(body: SessionIn, request: Request, response: Response, state: StateDep) -> dict:
    if state.password is None:
        return {"required": False, "signed_in": True}
    if not hmac.compare_digest(body.password, state.password):
        raise HTTPException(status_code=401, detail="Wrong password")
    response.set_cookie(
        SESSION_COOKIE,
        state.session_value(),
        max_age=400 * 24 * 3600,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return {"required": True, "signed_in": True}


@router.delete("")
def sign_out(response: Response) -> dict:
    response.delete_cookie(SESSION_COOKIE)
    return {"signed_in": False}
