"""Fetch an address that a customer typed in, without becoming a door into our own network.

* Only http and https, no user names in the address, ports 80, 443, 8080 and 8443.
* The name is resolved first, and *every* address behind it must be public. Private, loopback,
  link-local (cloud metadata at 169.254.169.254), carrier and reserved ranges are refused, also when
  they hide inside an IPv6 address.
* The connection goes to the address that was checked. A second DNS answer cannot swap it.
* Redirects are followed by hand and checked again, at most three.
* The answer is read as a stream with a size limit and one time limit for everything.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from sanad.core.errors import AppError

Resolver = Callable[[str, int], Awaitable[list[str]]]
PORTS = frozenset({80, 443, 8080, 8443})
_REFUSED = tuple(ipaddress.ip_network(n) for n in ("100.64.0.0/10", "198.18.0.0/15", "64:ff9b::/96", "2002::/16"))
USER_AGENT = "SanadBot/1.0 (reads websites that their owners add)"


class FetchError(AppError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, 422)


def is_public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return False
    return not any(ip.version == net.version and ip in net for net in _REFUSED)


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


@dataclass(frozen=True)
class Target:
    url: str
    host: str
    port: int
    scheme: str


def parse_target(url: str, *, private: bool = False) -> Target:
    if len(url) > 2048:
        raise FetchError("BAD_URL", "This address is too long.")
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        scheme = parts.scheme.lower()
        port = parts.port or (443 if scheme == "https" else 80)
    except (ValueError, UnicodeError) as exc:
        raise FetchError("BAD_URL", "This is not a valid address.") from exc
    if scheme not in ("http", "https"):
        raise FetchError("BAD_URL", "The address has to start with http:// or https://.")
    if parts.username or parts.password:
        raise FetchError("BAD_URL", "Addresses with a user name or password are not allowed.")
    if not host:
        raise FetchError("BAD_URL", "The address has no host name.")
    if not private:
        if port not in PORTS:
            raise FetchError("URL_NOT_ALLOWED", "This port is not allowed.")
        if host == "localhost" or host.endswith((".localhost", ".internal", ".local")):
            raise FetchError("URL_NOT_ALLOWED", "Addresses inside a private network are not allowed.")
    return Target(url=urlunsplit(parts), host=host, port=port, scheme=scheme)


async def _resolve(target: Target, resolver: Resolver, *, private: bool) -> str:
    try:
        ipaddress.ip_address(target.host)
        addresses = [target.host]
    except ValueError:
        try:
            addresses = await resolver(target.host, target.port)
        except OSError as exc:
            raise FetchError("URL_UNKNOWN_HOST", f"There is no website at {target.host}.") from exc
    if not addresses:
        raise FetchError("URL_UNKNOWN_HOST", f"There is no website at {target.host}.")
    if not private and not all(is_public_ip(a) for a in addresses):
        raise FetchError("URL_NOT_ALLOWED", "Addresses inside a private network are not allowed.")
    # Node's development server listens on 127.0.0.1 only, while "localhost" lists ::1 first.
    return next((a for a in addresses if ":" not in a), addresses[0])


def _pinned(target: Target, ip: str) -> str:
    parts = urlsplit(target.url)
    literal = f"[{ip}]" if ":" in ip else ip
    default = 443 if target.scheme == "https" else 80
    netloc = literal if target.port == default else f"{literal}:{target.port}"
    return urlunsplit((target.scheme, netloc, parts.path or "/", parts.query, ""))


@dataclass(frozen=True)
class Fetched:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()


class Fetcher:
    def __init__(
        self,
        *,
        private: bool = False,
        resolver: Resolver = system_resolver,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.private = private
        self._resolver = resolver
        self._transport = transport

    async def fetch(
        self,
        url: str,
        *,
        max_bytes: int = 5_000_000,
        timeout: float = 20.0,  # noqa: ASYNC109 - covers all redirects together
        method: str = "GET",
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Fetched:
        current = url
        try:
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(
                    transport=self._transport, follow_redirects=False, trust_env=False, timeout=timeout
                ) as client,
            ):
                for _ in range(4):
                    target = parse_target(current, private=self.private)
                    ip = await _resolve(target, self._resolver, private=self.private)
                    host = target.host if target.port in (80, 443) else f"{target.host}:{target.port}"
                    request = client.build_request(
                        method,
                        _pinned(target, ip),
                        headers={"Host": host, "User-Agent": USER_AGENT, **(headers or {})},
                        content=content,
                        extensions={"sni_hostname": target.host} if target.scheme == "https" else {},
                    )
                    response = await client.send(request, stream=True)
                    try:
                        location = response.headers.get("location")
                        if response.status_code in (301, 302, 303, 307, 308) and location:
                            current = urljoin(target.url, location)
                            if response.status_code == 303:
                                method, content = "GET", None
                            continue
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > max_bytes:
                                raise FetchError("URL_TOO_LARGE", "The page is too large.")
                        lower = {k.lower(): v for k, v in response.headers.items()}
                        return Fetched(target.url, response.status_code, lower, bytes(body))
                    finally:
                        await response.aclose()
                raise FetchError("URL_REDIRECTS", "The address redirects too often.")
        except TimeoutError as exc:
            raise FetchError("URL_TIMEOUT", "The website took too long to answer.") from exc
        except httpx.InvalidURL as exc:
            raise FetchError("BAD_URL", "This is not a valid address.") from exc
        except httpx.HTTPError as exc:
            raise FetchError("URL_FAILED", f"The website could not be reached ({type(exc).__name__}).") from exc
