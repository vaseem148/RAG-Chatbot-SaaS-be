"""Signing in, roles, and the walls between workspaces."""

from typing import Any

import pytest
from conftest import Browser, add_text, browser, join
from fastapi import FastAPI

from sanad.services import Services


async def test_sign_up_sign_out_sign_in(app: FastAPI, client: Browser) -> None:
    me = await client.ok("GET", "/api/me")
    assert me["account"]["email"] == "owner@shop.example"
    assert me["workspaces"][0]["role"] == "owner"
    await client.ok("POST", "/api/auth/sign-out")
    assert (await client.ok("GET", "/api/me"))["account"] is None
    wrong = await client.post("/api/auth/sign-in", json={"email": "owner@shop.example", "password": "wrong horse!"})
    assert wrong.status_code == 401
    nobody = await client.post("/api/auth/sign-in", json={"email": "x@shop.example", "password": "wrong horse!"})
    assert nobody.json() == wrong.json()  # nobody learns which addresses exist
    await client.ok("POST", "/api/auth/sign-in", json={"email": "OWNER@shop.example", "password": "correct horse"})
    assert (await client.ok("GET", f"/api/ws/{client.ws}"))["name"] == "Corner Shop"


async def test_an_address_belongs_to_one_account(app: FastAPI, client: Browser) -> None:
    async with browser(app) as other:
        body = {"name": "O", "email": "Owner@Shop.example", "password": "correct horse", "company": "X"}
        response = await other.post("/api/auth/sign-up", json=body)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "EMAIL_TAKEN"


async def test_another_website_cannot_use_the_cookie(client: Browser) -> None:
    headers = {"origin": "https://evil.example"}
    response = await client.patch(f"/api/ws/{client.ws}", json={"name": "Taken over"}, headers=headers)
    assert response.status_code == 403
    assert (await client.ok("GET", f"/api/ws/{client.ws}"))["name"] == "Corner Shop"


async def test_a_new_password_ends_the_other_sessions(app: FastAPI, client: Browser) -> None:
    async with browser(app) as second:
        sign_in = {"email": "owner@shop.example", "password": "correct horse"}
        await second.ok("POST", "/api/auth/sign-in", json=sign_in)
        await client.ok("POST", "/api/me/password", json={"now": "correct horse", "new": "a better password"})
        assert (await second.ok("GET", "/api/me"))["account"] is None
        assert (await client.ok("GET", "/api/me"))["account"] is not None


async def invite(owner: Browser, guest: Browser, email: str, role: str) -> str:
    link = (await owner.ok("POST", f"/api/ws/{owner.ws}/invites", json={"email": email, "role": role}))["link"]
    token: str = link.rsplit("/", 1)[1]
    body = {"name": email.split("@", maxsplit=1)[0].title(), "password": "correct horse"}
    guest.ws = (await guest.ok("POST", f"/api/invites/{token}/accept", json=body))["workspace"]
    guest.bot, guest.key = owner.bot, owner.key
    return token


async def test_an_invitation_works_once_and_for_one_address(app: FastAPI, client: Browser) -> None:
    await client.ok("PUT", f"/api/ws/{client.ws}/plan", json={"plan": "team"})
    async with browser(app) as guest, browser(app) as thief:
        token = await invite(client, guest, "agent@shop.example", "agent")
        assert guest.ws == client.ws
        assert (await thief.get(f"/api/invites/{token}")).status_code == 404

        link = (await client.ok("POST", f"/api/ws/{client.ws}/invites", json={"email": "a@b.example"}))["link"]
        await join(thief, "thief@evil.example")
        token = link.rsplit("/", 1)[1]
        # Signed in with another address: the invitation still makes an account for its own address.
        response = await thief.post(f"/api/invites/{token}/accept", json={})
        assert response.status_code == 422


@pytest.mark.parametrize(
    ("role", "allowed"),
    [("viewer", {"read"}), ("agent", {"read", "answer"}), ("admin", {"read", "answer", "change"})],
)
async def test_roles(app: FastAPI, client: Browser, role: str, allowed: set[str]) -> None:
    await client.ok("PUT", f"/api/ws/{client.ws}/plan", json={"plan": "team"})
    async with browser(app) as b:
        await invite(client, b, "new@shop.example", role)
        tries: dict[str, Any] = {
            "read": b.get(b.desk),
            "answer": b.post(f"{b.desk}/answers", json={"question": "Are you open?", "answer": "Yes."}),
            "change": b.patch(b.desk, json={"name": "New name"}),
            "own": b.put(f"/api/ws/{b.ws}/plan", json={"plan": "free"}),
        }
        for name, request in tries.items():
            status = (await request).status_code
            assert (status < 400) == (name in allowed), f"{role} {name}: {status}"
        assert (await b.post(f"/api/ws/{b.ws}/invites", json={"email": "x@y.example"})).status_code == (
            201 if role == "admin" else 403
        )


async def test_the_last_owner_stays(app: FastAPI, client: Browser) -> None:
    me = (await client.ok("GET", "/api/me"))["account"]["id"]
    response = await client.delete(f"/api/ws/{client.ws}/people/{me}")
    assert response.json()["error"]["code"] == "LAST_OWNER"
    response = await client.patch(f"/api/ws/{client.ws}/people/{me}", json={"role": "agent"})
    assert response.json()["error"]["code"] == "LAST_OWNER"


async def test_an_admin_cannot_become_owner(app: FastAPI, client: Browser) -> None:
    await client.ok("PUT", f"/api/ws/{client.ws}/plan", json={"plan": "team"})
    async with browser(app) as b:
        await invite(client, b, "admin@shop.example", "admin")
        me = (await b.ok("GET", "/api/me"))["account"]["id"]
        assert (await b.patch(f"/api/ws/{b.ws}/people/{me}", json={"role": "owner"})).status_code == 403
        owner = (await client.ok("GET", "/api/me"))["account"]["id"]
        assert (await b.delete(f"/api/ws/{b.ws}/people/{owner}")).status_code == 403


async def test_strangers_see_nothing(app: FastAPI, client: Browser, services: Services) -> None:
    """Every address with ids of somebody else answers 404, as if nothing was there."""
    no = await add_text(client, services, "prices.txt", "The red lamp costs 45 euros.")
    talk = await client.post(f"{client.desk}/ask", json={"question": "What does the red lamp cost?"})
    conversation = await services.db.fetchval("SELECT id FROM conversation")
    message = await services.db.fetchval("SELECT id FROM message WHERE role = 'bot'")
    assert talk.status_code == 200
    async with browser(app) as other:
        await join(other, "other@else.example", "Else")
        mixed = f"/api/ws/{other.ws}/bots/{client.bot}"  # own workspace, somebody else's bot
        for base in (client.desk, mixed):
            for path in (
                "", "/home", "/report", "/find?q=red", "/sources", f"/sources/{no}", f"/sources/{no}/pages/1", f"/sources/{no}/file",
                "/answers", "/conversations", f"/conversations/{conversation}", f"/messages/{message}/trace", "/gaps", "/conflicts", "/exam",
            ):  # fmt: skip
                assert (await other.get(base + path)).status_code == 404, base + path
        own = other.desk
        assert (await other.get(f"{own}/conversations/{conversation}")).status_code == 404
        assert (await other.get(f"{own}/messages/{message}/trace")).status_code == 404
        assert (await other.get(f"{own}/sources/{no}")).status_code == 404
        assert (
            await other.post(f"{own}/ask", json={"question": "hi", "conversation": str(conversation)})
        ).status_code == 404
        for path in ("", "/people", "/audit", "/keys", "/webhooks", "/live"):
            assert (await other.get(f"/api/ws/{client.ws}{path}")).status_code == 404, path


async def test_plan_limits_are_counted(client: Browser, services: Services) -> None:
    response = await client.post(f"/api/ws/{client.ws}/bots", json={"name": "Second"})
    assert response.status_code == 402
    assert response.json()["error"]["details"] == {"what": "bots", "limit": 1, "used": 1}
    await client.ok("PUT", f"/api/ws/{client.ws}/plan", json={"plan": "team"})
    await client.ok("POST", f"/api/ws/{client.ws}/bots", json={"name": "Second"})
    back = await client.put(f"/api/ws/{client.ws}/plan", json={"plan": "free"})
    assert back.json()["error"]["code"] == "TOO_MANY"


async def test_the_record_names_who_did_what(client: Browser) -> None:
    await client.ok("PATCH", client.desk, json={"strictness": "careful"})
    items = (await client.ok("GET", f"/api/ws/{client.ws}/audit"))["items"]
    assert items[0]["who"] == "Olivia Owner"
    assert items[0]["target"] == "how sure it has to be"
