"""An address that a customer types in must not lead into our own network."""

import httpx
import pytest

from sanad.core.fetch import Fetcher, FetchError, is_public_ip


def fetcher(addresses: dict[str, list[str]], answers: dict[str, httpx.Response], seen: list[httpx.Request]) -> Fetcher:
    async def resolve(host: str, port: int) -> list[str]:
        if host not in addresses:
            raise OSError
        return addresses[host]

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answers.get(request.headers["host"] + request.url.path, httpx.Response(200, text="page"))

    return Fetcher(resolver=resolve, transport=httpx.MockTransport(reply))


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1", "fd00::1",
     "fe80::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::", "224.0.0.1", "not an address"],
)  # fmt: skip
def test_addresses_that_are_not_public(ip: str) -> None:
    assert not is_public_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "2606:4700::1111"])
def test_public_addresses(ip: str) -> None:
    assert is_public_ip(ip)


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "ftp://shop.example/", "http://user:pw@shop.example/", "http://localhost/", "http://db.internal/",
     "http://169.254.169.254/latest/", "http://[::1]/", "http://shop.example:5432/", "http://"],
)  # fmt: skip
async def test_refused_before_anything_is_sent(url: str) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(FetchError):
        await fetcher({"shop.example": ["8.8.8.8"]}, {}, seen).fetch(url)
    assert seen == []


async def test_one_private_address_among_public_ones_is_enough() -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(FetchError, match="private"):
        await fetcher({"shop.example": ["8.8.8.8", "10.0.0.5"]}, {}, seen).fetch("http://shop.example/")
    assert seen == []


async def test_the_connection_goes_to_the_checked_address() -> None:
    seen: list[httpx.Request] = []
    await fetcher({"shop.example": ["8.8.8.8"]}, {}, seen).fetch("https://shop.example/a?b=1")
    assert str(seen[0].url) == "https://8.8.8.8/a?b=1"
    assert seen[0].headers["host"] == "shop.example"
    assert seen[0].extensions["sni_hostname"] == "shop.example"


async def test_a_redirect_is_checked_again() -> None:
    seen: list[httpx.Request] = []
    answers = {"shop.example/": httpx.Response(302, headers={"location": "http://169.254.169.254/latest/"})}
    with pytest.raises(FetchError, match="private"):
        await fetcher({"shop.example": ["8.8.8.8"]}, answers, seen).fetch("http://shop.example/")
    assert len(seen) == 1


async def test_a_circle_ends() -> None:
    answers = {"shop.example/": httpx.Response(302, headers={"location": "/"})}
    with pytest.raises(FetchError, match="too often"):
        await fetcher({"shop.example": ["8.8.8.8"]}, answers, []).fetch("http://shop.example/")


async def test_a_page_without_end() -> None:
    answers = {"shop.example/": httpx.Response(200, content=b"x" * 5000)}
    with pytest.raises(FetchError, match="too large"):
        await fetcher({"shop.example": ["8.8.8.8"]}, answers, []).fetch("http://shop.example/", max_bytes=1000)
