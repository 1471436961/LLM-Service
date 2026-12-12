"""Create two synthetic tenants without printing issued credentials."""
import os
import httpx

if __name__ == "__main__":
    with httpx.Client(base_url="http://127.0.0.1:" + os.getenv("PORT", "8000"),
                      headers={"Authorization": "Bearer " + os.environ["ADMIN_API_KEY"]},
                      trust_env=False) as client:
        existing = client.get("/admin/tenants").raise_for_status().json()["items"]
        for name in ("Alice", "Bob"):
            if not any(t["name"] == name for t in existing):
                tenant = client.post("/admin/tenants", json={
                    "name": name, "balance_micro_usd": 100000, "token_limit": 100000,
                    "rpm_limit": 60, "concurrency_limit": 4,
                }).raise_for_status().json()
                print(name, tenant["tenant_id"])
