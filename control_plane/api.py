from datetime import UTC, datetime
import hmac
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt

from server.errors import ServiceError


def bearer(request):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 512:
        raise ServiceError(401, "unauthorized", "Bearer authorization required")
    return token


def user(request: Request):
    return request.app.state.store.authenticate(bearer(request))


def admin(request: Request):
    key = request.app.state.admin_key
    if not key:
        raise ServiceError(403, "admin_disabled", "Management API is disabled")
    if not hmac.compare_digest(key.encode(), bearer(request).encode()):
        raise ServiceError(401, "unauthorized", "Administrator authorization required")


def idempotency(request, *, required=False):
    value = request.headers.get("Idempotency-Key")
    if value is None and not required:
        return None
    if value is None or not value.strip() or len(value) > 128:
        raise ServiceError(400, "invalid_idempotency_key", "Provide an Idempotency-Key of 1–128 characters")
    return request.app.state.store.digest(value)


def at(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds") if value else None


Name = Annotated[str, Field(min_length=1, max_length=160)]
Money = Annotated[StrictInt, Field(ge=0, le=10**15)]
Quota = Annotated[StrictInt, Field(ge=0, le=10**12)]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TenantCreate(StrictBody):
    name: Name
    balance_micro_usd: Money
    token_limit: Quota
    rpm_limit: Quota
    concurrency_limit: Quota


class TenantPatch(StrictBody):
    status: Literal["active", "disabled"] | None = None
    token_limit: Quota | None = None
    rpm_limit: Quota | None = None
    concurrency_limit: Quota | None = None


class RotateKey(StrictBody):
    expires_at: AwareDatetime | None = None


class NewKey(RotateKey):
    name: Name


class Credit(StrictBody):
    reason: Name
    delta_micro_usd: Annotated[StrictInt, Field(ge=-(10**15), le=10**15)]


class Price(StrictBody):
    model: str
    input_micro_usd_per_token: Annotated[StrictInt, Field(ge=0, le=10**9)]
    output_micro_usd_per_token: Annotated[StrictInt, Field(ge=0, le=10**9)]


router = APIRouter(prefix="/admin", dependencies=[Depends(admin)])


@router.post("/tenants", status_code=201)
def create(request: Request, fields: TenantCreate):
    return request.app.state.store.create_tenant(fields.model_dump())


@router.get("/tenants")
def tenants(request: Request):
    return {"items": request.app.state.store.rows("SELECT * FROM tenants ORDER BY created_at")}


@router.patch("/tenants/{tenant}")
def update(request: Request, tenant: str, fields: TenantPatch):
    return request.app.state.store.update_tenant(tenant, fields.model_dump(exclude_none=True))


@router.post("/tenants/{tenant}/credits")
def credits(request: Request, tenant: str, body: Credit):
    return request.app.state.store.credit(tenant, idempotency(request, required=True), body.delta_micro_usd, body.reason)


@router.post("/tenants/{tenant}/keys", status_code=201)
def issue(request: Request, tenant: str, body: NewKey):
    return request.app.state.store.issue(tenant, body.name, at(body.expires_at))


@router.get("/tenants/{tenant}/keys")
def keys(request: Request, tenant: str):
    return {"items": request.app.state.store.keys(tenant)}


@router.post("/keys/{key_id}/rotate")
def rotate(request: Request, key_id: str, body: Annotated[RotateKey | None, Body()] = None):
    return request.app.state.store.change_key(key_id, rotate=True, expires=at(body.expires_at) if body else None)


@router.post("/keys/{key_id}/revoke")
def revoke(request: Request, key_id: str):
    return request.app.state.store.change_key(key_id)


@router.get("/pricing")
def pricing(request: Request):
    return request.app.state.store.price_history()


@router.put("/pricing")
def set_pricing(request: Request, body: Price):
    from control_plane.storage import ident
    store = request.app.state.store
    if body.model != store.model:
        raise ServiceError(404, "model_not_found", "Unknown model")
    with store.write() as db:
        return store.insert_price(db, body.model_dump(), ident())


@router.get("/usage")
def usage(request: Request, tenant_id: str | None = None, cursor: str | None = None,
          start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
          end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
          limit: Annotated[int, Query(ge=1, le=500)] = 100):
    return request.app.state.store.usage(tenant_id, at(start), at(end), cursor, limit)


@router.get("/audit")
def audit(request: Request, tenant_id: str | None = None):
    sql = "SELECT * FROM audit"
    return {"items": request.app.state.store.rows(
        sql + (" WHERE tenant_id=?" if tenant_id else "") + " ORDER BY audit_id DESC LIMIT 200",
        (tenant_id,) if tenant_id else (),
    )}


def own_usage(request: Request, identity=Depends(user), cursor: str | None = None,
              limit: Annotated[int, Query(ge=1, le=500)] = 100):
    if set(request.query_params) - {"cursor", "limit"}:
        raise ServiceError(403, "tenant_scope_forbidden", "Only cursor and limit are allowed")
    return request.app.state.store.usage(identity["tenant_id"], cursor=cursor, limit=limit)
