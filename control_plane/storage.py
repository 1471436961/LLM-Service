from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
import secrets
import sqlite3
from uuid import uuid4

from server.config import ROOT
from server.errors import ServiceError


def now():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def ident():
    return uuid4().hex


def missing():
    return ServiceError(404, "not_found", "The resource does not exist")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Store:
    def __init__(self, directory, model, pepper, benchmark_key):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "ledger.sqlite3"
        self.model = model
        self.pepper = pepper.encode()
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript((ROOT / "migrations/001_initial.sql").read_text(encoding="utf-8"))
        default = json.loads((ROOT / "configs/pricing.json").read_text(encoding="utf-8"))
        with self.write() as db:
            if not db.execute("SELECT 1 FROM prices WHERE model=?", (model,)).fetchone():
                self.insert_price(db, default, default["pricing_version"] + "-" + ident())
            db.execute(
                """INSERT OR IGNORE INTO tenants
                (tenant_id,name,balance_micro_usd,token_limit,rpm_limit,concurrency_limit,created_at)
                VALUES ('benchmark','benchmark',1000000000,100000000,60000,120,?)""", (now(),)
            )
            digest = self.digest(benchmark_key)
            row = db.execute("SELECT tenant_id FROM keys WHERE digest=?", (digest,)).fetchone()
            if row and row["tenant_id"] != "benchmark":
                raise ValueError("API_KEY is already assigned to a non-benchmark tenant")
            if not row:
                db.execute("UPDATE keys SET status='revoked' WHERE tenant_id='benchmark' AND name='bootstrap'")
                self.insert_key(db, "benchmark", "bootstrap", None, benchmark_key)
        self.recover()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def write(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    def rows(self, sql, args=()):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(sql, args)]

    def digest(self, key):
        return hmac.new(self.pepper, key.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def audit(db, action, tenant, resource, detail=""):
        db.execute("INSERT INTO audit(action,tenant_id,resource_id,detail,created_at) VALUES (?,?,?,?,?)",
                   (action, tenant, resource, detail, now()))

    @staticmethod
    def require_active_key(row):
        if not row or row["status"] != "active" or (row["expires_at"] and row["expires_at"] <= now()):
            raise ServiceError(401, "unauthorized", "A valid inference key is required")

    def authenticate(self, key):
        rows = self.rows(
            """SELECT k.key_id,k.tenant_id,k.status,k.expires_at,t.status AS tenant_status
               FROM keys k JOIN tenants t USING(tenant_id) WHERE digest=?""",
            (self.digest(key),),
        )
        self.require_active_key(rows[0] if rows else None)
        user = rows[0]
        if user["tenant_status"] != "active":
            raise ServiceError(403, "tenant_disabled", "Tenant disabled")
        return user

    def tenant(self, db, tenant):
        row = db.execute("SELECT * FROM tenants WHERE tenant_id=?", (tenant,)).fetchone()
        if row is None:
            raise missing()
        return dict(row)

    def create_tenant(self, fields):
        tenant = ident()
        with self.write() as db:
            db.execute(
                """INSERT INTO tenants (tenant_id,name,balance_micro_usd,token_limit,rpm_limit,concurrency_limit,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (tenant, fields["name"], fields["balance_micro_usd"], fields["token_limit"],
                 fields["rpm_limit"], fields["concurrency_limit"], now()),
            )
            self.audit(db, "tenant_create", tenant, tenant)
            return self.tenant(db, tenant)

    def update_tenant(self, tenant, fields):
        with self.write() as db:
            self.tenant(db, tenant)
            for key in ("status", "token_limit", "rpm_limit", "concurrency_limit"):
                if key in fields:
                    db.execute(f"UPDATE tenants SET {key}=? WHERE tenant_id=?", (fields[key], tenant))
            self.audit(db, "tenant_update", tenant, tenant, json.dumps(fields))
            return self.tenant(db, tenant)

    def insert_key(self, db, tenant, name, expires, raw):
        key_id = ident()
        row = {"key_id": key_id, "tenant_id": tenant, "name": name, "masked_key": raw[:5] + "…" + raw[-4:],
               "expires_at": expires, "status": "active", "created_at": now()}
        db.execute(
            """INSERT INTO keys(key_id,tenant_id,name,masked_key,expires_at,status,created_at,digest)
               VALUES (:key_id,:tenant_id,:name,:masked_key,:expires_at,:status,:created_at,:digest)""",
            {**row, "digest": self.digest(raw)},
        )
        return {**row, "api_key": raw}

    def issue(self, tenant, name, expires):
        with self.write() as db:
            self.tenant(db, tenant)
            key = self.insert_key(db, tenant, name, expires, "llm_" + secrets.token_urlsafe(32))
            self.audit(db, "key_create", tenant, key["key_id"])
            return key

    def keys(self, tenant):
        with closing(self.connect()) as db:
            self.tenant(db, tenant)
            return [dict(row) for row in db.execute(
                """SELECT key_id,name,masked_key,CASE WHEN status='active' AND expires_at<=?
                       THEN 'expired' ELSE status END AS status,created_at,expires_at
                   FROM keys WHERE tenant_id=? ORDER BY created_at""", (now(), tenant)
            )]

    def change_key(self, key_id, rotate=False, expires=None):
        with self.write() as db:
            old = db.execute("SELECT * FROM keys WHERE key_id=?", (key_id,)).fetchone()
            if old is None:
                raise missing()
            if old["status"] == "revoked":
                if rotate:
                    raise ServiceError(409, "key_revoked", "Key has already been revoked")
                return {"key_id": key_id, "status": "revoked"}
            db.execute("UPDATE keys SET status='revoked' WHERE key_id=?", (key_id,))
            tenant = old["tenant_id"]
            if rotate:
                new = self.insert_key(db, tenant, old["name"], expires, "llm_" + secrets.token_urlsafe(32))
                self.audit(db, "key_rotate", tenant, key_id, new["key_id"])
                return {**new, "replaced_key_id": key_id, "old_status": "revoked",
                        "replaced_key_status": "revoked", "replaced_status": "revoked"}
            self.audit(db, "key_revoke", tenant, key_id)
            return {"key_id": key_id, "status": "revoked"}

    def credit(self, tenant, token, delta, reason):
        with self.write() as db:
            account = self.tenant(db, tenant)
            previous = db.execute("SELECT * FROM adjustments WHERE tenant_id=? AND idempotency_key=?",
                                  (tenant, token)).fetchone()
            if previous:
                if (previous["delta_micro_usd"], previous["reason"]) != (delta, reason):
                    raise ServiceError(409, "idempotency_conflict", "Credit operation differs")
                return {key: previous[key] for key in ("adjustment_id", "balance_micro_usd")}
            balance = account["balance_micro_usd"] + delta
            if balance < account["reserved_micro_usd"] or balance >= 10**17:
                raise ServiceError(402, "insufficient_quota", "Credit would exceed balance bounds")
            adjustment = ident()
            db.execute("UPDATE tenants SET balance_micro_usd=? WHERE tenant_id=?", (balance, tenant))
            db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?,?,?)",
                       (adjustment, tenant, token, delta, reason, balance, now()))
            self.audit(db, "credit_adjustment", tenant, adjustment, json.dumps({"delta_micro_usd": delta}))
            return {"adjustment_id": adjustment, "balance_micro_usd": balance}

    def insert_price(self, db, rates, version):
        db.execute(
            """INSERT INTO prices(pricing_version,model,input_micro_usd_per_token,output_micro_usd_per_token,created_at)
               VALUES (?,?,?,?,?)""",
            (version, self.model, rates["input_micro_usd_per_token"], rates["output_micro_usd_per_token"], now()),
        )
        self.audit(db, "pricing_update", None, version)
        return self.price(db)

    PRICE_SQL = """SELECT pricing_version,model,input_micro_usd_per_token,output_micro_usd_per_token,created_at
                   FROM prices WHERE model=? ORDER BY seq DESC"""

    def price(self, db):
        return dict(db.execute(self.PRICE_SQL + " LIMIT 1", (self.model,)).fetchone())

    def price_history(self):
        items = self.rows(self.PRICE_SQL, (self.model,))
        # Keep the existing console fields and history in a single read snapshot.
        return {**items[0], "items": items}

    def check_idempotency(self, db, tenant, route, key, digest):
        if not key:
            return
        row = db.execute(
            "SELECT request_id,payload_hash,status,started FROM requests WHERE tenant_id=? AND route=? AND idempotency_key=?",
            (tenant, route, key),
        ).fetchone()
        if row:
            code = "idempotency_conflict"
            if hmac.compare_digest(row["payload_hash"], digest):
                code = "request_in_progress" if row["status"] == "in_progress" else "request_already_completed"
            raise ServiceError(409, code, "Idempotency-Key has already been used", request_id=row["request_id"])

    def reserve(self, user, route, n_input, n_output, key=None, digest=None, parent=None):
        request_id = ident()
        with self.write() as db:
            tenant = user["tenant_id"]
            self.check_idempotency(db, tenant, route, key, digest)
            account = self.tenant(db, tenant)
            if parent is None:
                # Rotation or expiry may occur while waiting for the engine slot.
                self.require_active_key(db.execute(
                    "SELECT status,expires_at FROM keys WHERE tenant_id=? AND key_id=?",
                    (tenant, user["key_id"]),
                ).fetchone())
                if account["status"] != "active":
                    raise ServiceError(403, "tenant_disabled", "Tenant disabled")
            elif not db.execute(
                """SELECT 1 FROM requests WHERE request_id=? AND tenant_id=? AND key_id=?
                   AND route='/agent/run' AND status='in_progress'""", (parent, tenant, user["key_id"])
            ).fetchone():
                raise ServiceError(409, "invalid_parent", "Agent request is not active for this key")
            price = self.price(db)
            cost = n_input * price["input_micro_usd_per_token"] + n_output * price["output_micro_usd_per_token"]
            tokens = n_input + n_output
            if (account["balance_micro_usd"] - account["reserved_micro_usd"] < cost or
                    account["token_limit"] - account["used_tokens"] - account["reserved_tokens"] < tokens):
                raise ServiceError(402, "insufficient_quota", "Insufficient balance or token allowance")
            active = db.execute("""SELECT count(*) FROM requests WHERE tenant_id=? AND status='in_progress'
                                     AND route!='/agent/run'""", (tenant,)).fetchone()[0]
            recent = db.execute("""SELECT count(*) FROM requests WHERE tenant_id=? AND created_at>?
                                     AND parent_request_id IS NULL""",
                                (tenant, (datetime.now(UTC)-timedelta(minutes=1)).isoformat())).fetchone()[0]
            if active >= account["concurrency_limit"] or (parent is None and recent >= account["rpm_limit"]):
                raise ServiceError(429, "rate_limit", "Tenant request limit reached", headers={"Retry-After": "1"})
            db.execute(
                """INSERT INTO requests(request_id,tenant_id,key_id,model,route,parent_request_id,idempotency_key,
                   payload_hash,pricing_version,reserved_input,reserved_output,reserved_micro_usd,status,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'in_progress',?)""",
                (request_id, tenant, user["key_id"], self.model, route, parent, key,
                 digest, price["pricing_version"], n_input, n_output, cost, now()),
            )
            db.execute("""UPDATE tenants SET reserved_tokens=reserved_tokens+?, reserved_micro_usd=reserved_micro_usd+?
                           WHERE tenant_id=?""", (tokens, cost, tenant))
        return request_id

    def started(self, request):
        with self.write() as db:
            db.execute("UPDATE requests SET started=1 WHERE request_id=?", (request,))

    def journal(self, request, usage):
        n_input, n_output, cached = usage
        with self.write() as db:
            row = db.execute("SELECT * FROM requests WHERE request_id=?", (request,)).fetchone()
            if row["input_tokens"] is not None:
                if (row["input_tokens"], row["output_tokens"], row["cached_tokens"]) != usage:
                    raise ServiceError(502, "upstream_protocol", "Inconsistent engine usage events")
                return
            if n_input != row["reserved_input"] or n_output > row["reserved_output"] or cached > n_input:
                raise ServiceError(502, "upstream_usage_mismatch", "Engine usage differs from reserved token limits")
            db.execute("UPDATE requests SET input_tokens=?,output_tokens=?,cached_tokens=? WHERE request_id=?",
                       (n_input, n_output, cached, request))

    def finish(self, request, outcome):
        with self.write() as db:
            row = db.execute("SELECT * FROM requests WHERE request_id=?", (request,)).fetchone()
            if row and row["status"] == "in_progress":
                self.finalize(db, row, outcome)

    def finalize(self, db, row, outcome, *, recovering=False):
        request = row["request_id"]
        tenant = row["tenant_id"]
        in_tokens, out_tokens = row["input_tokens"], row["output_tokens"]
        unknown = row["started"] and in_tokens is None
        if unknown and not recovering:
            db.execute("UPDATE requests SET status='pending_reconciliation',outcome=? WHERE request_id=?",
                       (outcome, request))
            return
        cost = None if unknown else 0
        if unknown:
            self.audit(db, "credit_adjustment", tenant, request,
                       json.dumps({"reserved_released_micro_usd": row["reserved_micro_usd"],
                                   "usage": "unknown", "reason": "no durable engine usage"}))
        elif in_tokens is not None:
            price = db.execute("SELECT * FROM prices WHERE pricing_version=?", (row["pricing_version"],)).fetchone()
            cost = in_tokens * price["input_micro_usd_per_token"] + out_tokens * price["output_micro_usd_per_token"]
        else:
            in_tokens = out_tokens = 0
        charged_tokens = (in_tokens or 0) + (out_tokens or 0)
        db.execute(
            """UPDATE tenants SET balance_micro_usd=balance_micro_usd-?,used_tokens=used_tokens+?,
               reserved_micro_usd=reserved_micro_usd-?,reserved_tokens=reserved_tokens-? WHERE tenant_id=?""",
            (cost or 0, charged_tokens, row["reserved_micro_usd"], row["reserved_input"]+row["reserved_output"], tenant),
        )
        end = now()
        db.execute(
            """UPDATE requests SET status=?,outcome=?,input_tokens=?,output_tokens=?,cost_micro_usd=?,finished_at=?
               WHERE request_id=?""",
            ("reconciled_unknown" if unknown else outcome, outcome, in_tokens, out_tokens, cost, end, request),
        )
        db.execute(
            """INSERT INTO daily_usage VALUES (?,?,?,?,1,?,?,?,?,?,?)
               ON CONFLICT(tenant_id,key_id,model,day) DO UPDATE SET
               requests=requests+1,input_tokens=input_tokens+excluded.input_tokens,output_tokens=output_tokens+excluded.output_tokens,
               cost_micro_usd=cost_micro_usd+excluded.cost_micro_usd,failures=failures+excluded.failures,
               cancellations=cancellations+excluded.cancellations,unknown_requests=unknown_requests+excluded.unknown_requests""",
            (tenant,row["key_id"],row["model"],row["created_at"][:10],in_tokens or 0,out_tokens or 0,cost or 0,
             int(outcome not in {"completed", "cancelled"}),int(outcome=="cancelled"),int(unknown)),
        )

    def recover(self):
        with self.write() as db:
            rows = db.execute("SELECT * FROM requests WHERE status IN ('in_progress','pending_reconciliation')").fetchall()
            for row in rows:
                outcome = row["outcome"] or "interrupted"
                self.finalize(db, row, outcome, recovering=True)

    def usage(self, tenant=None, start=None, end=None, cursor=None, limit=100):
        # Keep original reservation amounts for recovery, expose only outstanding holds.
        columns = """request_id,route,parent_request_id,tenant_id,key_id,model,status,outcome,
                     input_tokens,output_tokens,cached_tokens,cost_micro_usd,pricing_version,created_at,finished_at,
                     CASE WHEN status IN ('in_progress','pending_reconciliation')
                          THEN reserved_micro_usd ELSE 0 END AS reserved_micro_usd"""
        predicates = ["1=1"]
        args = []
        for column, sign, value in (("tenant_id", "=", tenant), ("created_at", ">=", start), ("created_at", "<", end)):
            if value is not None:
                predicates.append(f"{column}{sign}?")
                args.append(value)
        where = " AND ".join(predicates)
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            summary = dict(db.execute(
                f"""SELECT count(*) AS requests,coalesce(sum(input_tokens),0) AS input_tokens,
                    coalesce(sum(output_tokens),0) AS output_tokens, coalesce(sum(cost_micro_usd),0) AS cost_micro_usd,
                    coalesce(sum(status NOT IN ('in_progress','completed','cancelled') AND coalesce(outcome,'')!='cancelled'),0) AS failures,
                    coalesce(sum(outcome='cancelled'),0) AS cancellations,
                    coalesce(sum(status IN ('pending_reconciliation','reconciled_unknown')),0) AS unknown_requests
                    FROM requests WHERE {where}""", args
            ).fetchone())
            if tenant is not None:
                account = self.tenant(db, tenant)
                summary.update({k: account[k] for k in
                                ("balance_micro_usd", "reserved_micro_usd", "reserved_tokens", "used_tokens")})
                summary["available_micro_usd"] = account["balance_micro_usd"] - account["reserved_micro_usd"]
            if cursor:
                old = db.execute(f"SELECT created_at FROM requests WHERE {where} AND request_id=?", (*args, cursor)).fetchone()
                if not old:
                    raise ServiceError(400, "invalid_cursor", "Cursor is out of range")
                where += " AND (created_at,request_id)<(?,?)"
                args.extend((old["created_at"], cursor))
            rows = [dict(row) for row in db.execute(
                f"SELECT {columns} FROM requests WHERE {where} ORDER BY created_at DESC,request_id DESC LIMIT ?",
                (*args, limit+1),
            )]
        return {"summary": summary, "items": rows[:limit],
                "next_cursor": rows[limit-1]["request_id"] if len(rows) > limit else None}
