"""Files, websites and written answers become knowledge, and answers point back to them."""

import httpx
from conftest import Browser, add_text, ask

from sanad.services import Services

PRICES = """# Lamps

The red lamp costs 45 euros. The blue lamp costs 60 euros.

# Returns

You can return a lamp within 30 days. The money arrives after 5 working days.
"""


async def test_from_a_file_to_the_marked_sentence(client: Browser, services: Services) -> None:
    no = await add_text(client, services, "price-list.md", PRICES)
    source = await client.ok("GET", f"{client.desk}/sources/{no}")
    assert (source["status"], source["kind"], source["pages"]) == ("ready", "md", 1)

    answer = await ask(client, "What does the red lamp cost?")
    assert answer["outcome"] == "answered"
    assert "The red lamp costs 45 euros." in answer["text"]
    citation = answer["citations"][0]
    assert citation["src"] == no
    page = await client.ok("GET", f"{client.desk}/sources/{no}/pages/{citation['page']}?s={citation['s'][0]}")
    shown = {number: text for block in page["blocks"] for number, text in block["s"]}
    assert shown[citation["s"][0]] == "The red lamp costs 45 euros."


async def test_it_says_that_it_does_not_know(client: Browser, services: Services) -> None:
    empty = await ask(client, "What does the red lamp cost?")
    assert empty["outcome"] == "unknown"
    assert "nobody has given me a source" in empty["text"]
    await add_text(client, services, "price-list.md", PRICES)
    answer = await ask(client, "Do you repair bicycles in winter?")
    assert answer["outcome"] == "unknown"
    assert answer["text"].startswith("I don't know.")
    assert (await ask(client, "Hello"))["outcome"] == "chat"


async def test_the_same_file_twice(client: Browser, services: Services) -> None:
    await add_text(client, services, "a.txt", "We open at 9.")
    response = await client.post(f"{client.desk}/sources", files={"file": ("b.txt", b"We open at 9.")})
    assert response.json()["error"]["code"] == "ALREADY_THERE"


async def test_files_that_are_not_what_they_say(client: Browser) -> None:
    for name, data in (("a.pdf", b"hello"), ("a.docx", b"hello"), ("a.exe", b"MZ"), ("empty.txt", b"")):
        response = await client.post(f"{client.desk}/sources", files={"file": (name, data)})
        assert response.status_code == 422, name


async def test_a_broken_file_says_so_and_the_rest_goes_on(client: Browser, services: Services) -> None:
    await add_text(client, services, "price-list.md", PRICES)
    made = await client.ok("POST", f"{client.desk}/sources", files={"file": ("x.pdf", b"%PDF-1.4 and then nothing")})
    await services.jobs.drain()
    source = await client.ok("GET", f"{client.desk}/sources/{made['no']}")
    assert source["status"] == "failed"
    assert source["note"]
    assert (await ask(client, "What does the red lamp cost?"))["outcome"] == "answered"


async def test_a_deleted_source_is_forgotten(client: Browser, services: Services) -> None:
    no = await add_text(client, services, "price-list.md", PRICES)
    await client.ok("DELETE", f"{client.desk}/sources/{no}")
    assert (await ask(client, "What does the red lamp cost?"))["outcome"] == "unknown"
    assert await services.db.fetchval("SELECT count(*) FROM passage") == 0


async def test_an_uploaded_page_never_runs_here(client: Browser, services: Services) -> None:
    no = await add_text(client, services, "page.html", "<h1>Shop</h1><p>We open at 9.</p><script>alert(1)</script>")
    response = await client.get(f"{client.desk}/sources/{no}/file")
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["content-type"] == "application/octet-stream"
    page = await client.ok("GET", f"{client.desk}/sources/{no}/pages/1")
    assert "alert" not in str(page["blocks"])


async def test_an_outdated_sentence_is_not_used(client: Browser, services: Services) -> None:
    no = await add_text(client, services, "price-list.md", PRICES)
    number = (await ask(client, "What does the red lamp cost?"))["citations"][0]["s"][0]
    await client.ok("POST", f"{client.desk}/sources/{no}/outdated", json={"sentence": number, "outdated": True})
    after = await ask(client, "What does the red lamp cost?")
    assert "45 euros" not in after["text"]
    # The mark survives when the file is read again.
    await client.ok("POST", f"{client.desk}/sources/{no}/again")
    await services.jobs.drain()
    assert (await client.ok("GET", f"{client.desk}/sources/{no}"))["muted"] == [number]


async def test_a_website_is_read_page_by_page(
    client: Browser, services: Services, pages: dict[str, tuple[int, str, str]], requests: list[httpx.Request]
) -> None:
    html = "<html><head><title>{0} - Lamp Shop</title></head><body><nav><a href='/'>Home</a><a href='/help'>Help</a><a href='/secret'>x</a></nav><main><h1>{0}</h1><p>{1}</p></main></body></html>"
    pages["lamps.example/"] = (200, "text/html", html.format("Welcome", "We sell lamps from Portugal since 1998."))
    pages["lamps.example/help"] = (200, "text/html", html.format("Help", "Call us on weekdays between 9 and 17."))
    pages["lamps.example/secret"] = (200, "text/html", html.format("Secret", "Nobody should read this."))
    pages["lamps.example/robots.txt"] = (200, "text/plain", "User-agent: *\nDisallow: /secret")
    made = await client.ok("POST", f"{client.desk}/sources/site", json={"url": "http://lamps.example/"})
    await services.jobs.drain()
    source = await client.ok("GET", f"{client.desk}/sources/{made['no']}")
    assert (source["status"], source["title"], source["pages"]) == ("ready", "Lamp Shop", 2)
    assert "/secret" not in {r.url.path for r in requests}
    answer = await ask(client, "Since when do you sell lamps from Portugal?")
    assert answer["citations"][0]["url"] == "http://lamps.example/"


async def test_written_answers(client: Browser, services: Services) -> None:
    body = {"question": "Do you ship to Iceland?", "answer": "Yes, parcels to Iceland take 9 days."}
    made = await client.ok("POST", f"{client.desk}/answers", json=body)
    await services.jobs.drain()
    answer = await ask(client, "Do you ship to Iceland?")
    assert "9 days" in answer["text"]
    assert "Do you ship to Iceland?" in answer["text"]  # it shows which question was answered
    await client.ok("PATCH", f"{client.desk}/answers/{made['id']}", json=body | {"answer": "Yes, in 12 days."})
    await services.jobs.drain()
    assert "12 days" in (await ask(client, "Do you ship to Iceland?"))["text"]
    await client.ok("DELETE", f"{client.desk}/answers/{made['id']}")
    await services.jobs.drain()
    assert (await ask(client, "Do you ship to Iceland?"))["outcome"] == "unknown"
    assert await client.ok("GET", f"{client.desk}/sources") == []


async def test_a_new_version_replaces_the_old_one_at_once(client: Browser, services: Services) -> None:
    body = {"question": "When do you open?", "answer": "We open at 9."}
    made = await client.ok("POST", f"{client.desk}/answers", json=body)
    await client.ok("PATCH", f"{client.desk}/answers/{made['id']}", json=body | {"answer": "We open at 10."})
    # Two changes before anything was read are one piece of work.
    assert await services.db.fetchval("SELECT count(*) FROM job WHERE kind = 'read_source'") == 1
    await services.jobs.drain()
    assert await services.db.fetchval("SELECT count(*) FROM passage") == 1


async def test_two_sources_that_disagree(client: Browser, services: Services) -> None:
    await add_text(client, services, "website.txt", "A late fee of 50 euros is added to the next bill.")
    await add_text(client, services, "terms.txt", "A late fee of 100 euros is added to the next bill.")
    found = await client.ok("GET", f"{client.desk}/conflicts")
    assert found["counts"]["open"] == 1
    pair = found["items"][0]
    assert {pair["a"]["value"], pair["b"]["value"]} == {"50 euros", "100 euros"}

    answer = await ask(client, "How high is the late fee added to the next bill?")
    assert answer["outcome"] == "disagree"
    assert "50 euros" in answer["text"]
    assert "100 euros" in answer["text"]

    old = "a" if pair["a"]["value"] == "50 euros" else "b"
    await client.ok("POST", f"{client.desk}/conflicts/{pair['id']}", json={"status": "settled", "outdated": old})
    answer = await ask(client, "How high is the late fee added to the next bill?")
    assert answer["outcome"] == "answered"
    assert "50 euros" not in answer["text"]

    await client.ok("POST", f"{client.desk}/conflicts/{pair['id']}", json={"status": "open"})
    assert (await ask(client, "How high is the late fee added to the next bill?"))["outcome"] == "disagree"
