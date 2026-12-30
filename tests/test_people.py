"""Who may do what: approval, users with their own phones, and admins."""

import asyncio
import contextlib
import sqlite3

import pytest

from device_tools.config import TOOLS
from device_tools.fake_phone import FakePhone
from device_tools.store import Store

pytestmark = pytest.mark.anyio

ADMINS, USERS = "phone-admins", "phone-users"


class People:
    """Signs people in through the stand-in provider, each in their own browser."""

    def __init__(self, r, provider, visitor):
        self.r, self.store, self.provider, self.visitor = r, r.hub.store, provider, visitor

    async def sign_in(self, name, *groups, expect=None):
        self.provider.person = {"sub": name, "name": name, "email": f"{name.lower()}@example.com", "groups": list(groups)}
        v = self.visitor()
        assert await v.sign_in() == expect
        return v

    def id(self, name):
        return next(a.id for a in self.store.accounts() if a.name == name)

    async def approved(self, name, role="user"):
        v = await self.sign_in(name, USERS)
        self.store.set_role(self.id(name), role)
        return v

    def phone(self, name, owner=None):
        """Pair a phone; returns its ID."""
        code = self.store.create_pairing(name, TOOLS, 60, owner and self.id(owner))
        return self.store.redeem_pairing(code)[0].id


@pytest.fixture
def people(site):
    @contextlib.asynccontextmanager
    async def start(**settings):
        async with site(**{"oidc_user_group": USERS, **settings}) as (r, provider, visitor):
            yield People(r, provider, visitor)
    return start


async def call(v, method, path, **body):
    r = await v.get("/admin/api/" + path, method, **({"json": body} if body else {}))
    return r.status_code


async def state(v):
    return (await v.get("/admin/api/state")).json()


async def role(v):
    return (await v.get("/admin/api/session")).json()["role"]


async def test_newcomers_wait_until_an_admin_approves_them(people):
    async with people() as p:
        admin, kim = await p.sign_in("Eric", ADMINS), await p.sign_in("Kim", USERS)
        assert await role(admin) == "admin" and await role(kim) == "pending"
        for method, path in [("GET", "state"), ("GET", "activity"), ("POST", "pairings"), ("PUT", "people/" + p.id("Kim"))]:
            assert await call(kim, method, path, role="admin") == 401
        assert [(x["name"], x["email"], x["role"]) for x in (await state(admin))["people"]] == [
            ("Eric", "eric@example.com", "admin"), ("Kim", "kim@example.com", "pending")]
        assert await call(admin, "PUT", "people/" + p.id("Kim"), role="user") == 200
        assert await role(kim) == "user" and await kim.inside()  # without signing in again
        assert await role(await p.sign_in("Kim", USERS)) == "user"  # and it lasts


async def test_declined_people_stay_out(people):
    async with people() as p:
        admin, kim = await p.sign_in("Eric", ADMINS), await p.sign_in("Kim", USERS)
        await call(admin, "PUT", "people/" + p.id("Kim"), role="blocked")
        again = await p.sign_in("Kim", USERS)
        for v in (kim, again):
            assert await role(v) == "blocked" and not await v.inside()


async def test_without_a_user_group_only_admins_get_in(people):
    async with people(oidc_user_group="") as p:
        await p.sign_in("Kim", USERS, "", expect="not_member")
        assert p.store.accounts() == []


async def test_users_see_and_change_only_their_own_phones(people):
    async with people() as p:
        kim, _ = await p.approved("Kim"), await p.approved("Sam")
        hers, his, nobodys = p.phone("Kim's", "Kim"), p.phone("Sam's", "Sam"), p.phone("Spare")
        for phone in (hers, his, nobodys):
            p.store.audit("c", phone, "show_map", "ok", 1)
        p.store.audit("c", None, "show_map", "no_code", 1)
        waiting = p.store.pairing_id(p.store.create_pairing("Sam's new", TOOLS, 60, p.id("Sam")))

        seen = await state(kim)
        assert [x["id"] for x in seen["phones"]] == [hers]
        assert seen["pairings"] == [] and seen["people"] is None and seen["role"] == "user"
        for query in ("", f"?phone={hers}", f"?phone={his}", f"?phone={nobodys}"):
            calls = (await kim.get("/admin/api/activity" + query)).json()["calls"]
            assert [c["phone"] for c in calls] == (["Kim's"] if query in ("", f"?phone={hers}") else [])

        for other in (his, nobodys):
            assert await call(kim, "PUT", "phones/" + other, name="Mine", tools=[]) == 404
            assert await call(kim, "DELETE", "phones/" + other) == 404
        assert await call(kim, "DELETE", "pairings/" + waiting) == 404
        assert len(p.store.devices()) == 3 and len(p.store.pairings()) == 1

        assert await call(kim, "PUT", "phones/" + hers, name="New name", tools=["show_map"]) == 200
        assert (p.store.device(hers).name, p.store.device(hers).owner) == ("New name", p.id("Kim"))
        assert await call(kim, "DELETE", "phones/" + hers) == 200
        assert p.store.device(hers) is None


async def test_users_cant_choose_owners_or_roles(people):
    async with people() as p:
        kim, _ = await p.approved("Kim"), await p.approved("Sam")
        phone = p.phone("Kim's", "Kim")
        for owner in (p.id("Sam"), None):
            assert await call(kim, "PUT", "phones/" + phone, name="x", tools=[], owner=owner) == 403
            assert await call(kim, "POST", "pairings", name="x", tools=[], owner=owner) == 403
        for who in ("Kim", "Sam"):
            assert await call(kim, "PUT", "people/" + p.id(who), role="admin") == 403
        assert (p.store.device(phone).name, p.store.device(phone).owner) == ("Kim's", p.id("Kim"))


async def test_a_phone_belongs_to_whoever_it_was_added_for(people):
    async with people() as p:
        admin, kim = await p.sign_in("Eric", ADMINS), await p.approved("Kim")

        async def add(v, **body):
            made = (await v.get("/admin/api/pairings", "POST", json={"name": "Phone", "tools": [], **body})).json()
            return (await asyncio.to_thread(FakePhone.pair, p.r.phone_url, made["code"]))["device_id"]

        assert p.store.device(await add(kim)).owner == p.id("Kim")
        assert p.store.device(await add(admin)).owner == p.id("Eric")
        assert p.store.device(await add(admin, owner=None)).owner is None
        assert p.store.device(await add(admin, owner=p.id("Kim"))).owner == p.id("Kim")
        assert len((await state(kim))["phones"]) == 2 and len((await state(admin))["phones"]) == 4


async def test_giving_a_phone_to_someone_else(people):
    async with people() as p:
        admin, kim, sam = await p.sign_in("Eric", ADMINS), await p.approved("Kim"), await p.approved("Sam")
        await p.sign_in("New", USERS)
        phone = p.phone("Tablet", "Kim")
        now, body = p.store.clock(), {"name": "Tablet", "tools": []}
        p.store.clock = lambda: now
        p.store.audit("before", phone, "show_map", "ok", 1)
        now += 10
        for bad in ("nobody", p.id("New"), 5, ["x"]):
            assert await call(admin, "PUT", "phones/" + phone, **body, owner=bad) == 400
        assert await call(admin, "PUT", "phones/" + phone, **body, owner=p.id("Sam")) == 200
        p.store.audit("after", phone, "navigate", "ok", 1)
        now += 10
        assert await call(admin, "PUT", "phones/" + phone, **body, owner=p.id("Sam")) == 200  # no change

        async def activity(v):
            return [c["tool"] for c in (await v.get("/admin/api/activity")).json()["calls"]]
        assert await activity(sam) == ["navigate"] and await activity(kim) == []
        assert await activity(admin) == ["navigate", "show_map"]
        assert (await state(kim))["phones"] == []


async def test_admins_make_and_unmake_admins(people):
    async with people() as p:
        eric, kim, sam = await p.sign_in("Eric", ADMINS), await p.approved("Kim"), await p.approved("Sam")
        p.phone("Sam's", "Sam")
        assert await call(eric, "PUT", "people/" + p.id("Kim"), role="admin") == 200
        assert len((await state(kim))["phones"]) == 1
        assert await call(kim, "PUT", "people/" + p.id("Sam"), role="admin") == 200  # may delegate further
        assert await call(kim, "PUT", "people/" + p.id("Kim"), role="user") == 409   # not themselves
        assert await call(kim, "PUT", "people/" + p.id("Eric"), role="blocked") == 409  # nor the provider's admins
        assert await call(sam, "PUT", "people/" + p.id("Kim"), role="user") == 200
        assert (await state(kim))["phones"] == [] and await call(kim, "PUT", "people/" + p.id("Sam"), role="user") == 403
        for bad in ("pending", "owner", None, ["admin"]):
            assert await call(eric, "PUT", "people/" + p.id("Kim"), role=bad) == 400
        assert await call(eric, "PUT", "people/nobody", role="user") == 404


async def test_the_password_admin_can_approve_and_delegate(people):
    async with people(local_admin=True) as p:
        await p.sign_in("Kim", USERS)
        p.store.set_admin_password("correct horse battery")
        import httpx
        async with httpx.AsyncClient(base_url=p.r.admin_url + "/admin/api", headers={"X-Device-Tools": "admin"}) as http:
            await http.post("/session", json={"password": "correct horse battery"})
            now = (await http.get("/state")).json()
            assert (now["me"], now["role"], len(now["people"])) == (None, "admin", 1)
            assert (await http.put("/people/" + p.id("Kim"), json={"role": "admin"})).status_code == 200
            made = (await http.post("/pairings", json={"name": "Phone", "tools": []})).json()
        assert p.store.redeem_pairing(made["code"])[0].owner is None
        assert p.store.account(p.id("Kim")).role == "admin"


async def test_losing_access_takes_effect_at_once(people):
    async with people() as p:
        eric, kim = await p.sign_in("Eric", ADMINS), await p.approved("Kim")
        phone, code = p.phone("Kim's", "Kim"), p.store.create_pairing("Another", TOOLS, 60, p.id("Kim"))
        await call(eric, "PUT", "people/" + p.id("Kim"), role="blocked")
        assert not await kim.inside() and p.store.redeem_pairing(code) is None
        assert p.store.device(phone).blocked and (await state(eric))["phones"][0]["blocked"]
        await call(eric, "PUT", "people/" + p.id("Kim"), role="user")
        assert await kim.inside() and not p.store.device(phone).blocked


async def test_leaving_the_groups_at_the_provider(people):
    async with people() as p:
        old = await p.sign_in("Eric", ADMINS)
        await p.sign_in("Eric", expect="not_member")
        assert not await old.inside()  # their other sessions end too
        # Out of the admin group but still a user: an admin has to approve them.
        assert await role(await p.sign_in("Eric", USERS)) == "pending"
        assert await role(await p.sign_in("Eric", ADMINS, USERS)) == "admin"


async def test_names_cant_hide_characters(people):
    async with people() as p:
        await p.sign_in("Kim\u202e\n\u0000", USERS)
        assert [a.name for a in p.store.accounts()] == ["Kim"]


async def test_databases_from_before_owners_and_roles(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, tools TEXT NOT NULL,
          created REAL NOT NULL, last_seen REAL, revoked REAL, cert_fingerprint TEXT, model TEXT, app_version TEXT);
        CREATE TABLE pairings (code_hash TEXT PRIMARY KEY, name TEXT NOT NULL, tools TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE people (issuer TEXT NOT NULL, subject TEXT NOT NULL, name TEXT NOT NULL, email TEXT,
          last_sign_in REAL NOT NULL, PRIMARY KEY (issuer, subject));
        INSERT INTO devices VALUES ('d1','Pixel','h','["show_map"]',1,2,NULL,NULL,'Google Pixel 8 Pro','0.10.0');
        INSERT INTO people VALUES ('i','s1','Eric',NULL,1), ('i','s2','Kim',NULL,1);
    """)
    db.close()
    seen = []
    for _ in range(2):  # opening it again changes nothing
        store = Store(path)
        assert [a.role for a in store.accounts()] == ["admin", "admin"]
        assert store.device("d1").owner is None
        seen.append([a.id for a in store.accounts()])
        store.close()
    assert seen[0] == seen[1] and len(set(seen[0])) == 2
