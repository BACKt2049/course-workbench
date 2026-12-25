"""HTTP openers for local services. Use urllib's default verification for HTTPS."""

import errno
from http.client import HTTPException
import ipaddress
import json
import socket
from urllib import parse, request

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})
_DIRECT_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def is_direct_host(host):
    name = str(host or "").strip().lower().rstrip(".")
    if not name:
        return False
    if name in _LOCAL_HOSTS or name.endswith((".localhost", ".local")):
        return True
    try:
        addr = ipaddress.ip_address(name)
    except ValueError:
        return False
    return any(addr in net for net in _DIRECT_NETWORKS)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _LazyHTTPS(request.HTTPSHandler):
    # On Windows constructing HTTPSHandler loads the certificate store, even
    # when a local HTTP scan never makes an HTTPS request.
    def __init__(self):
        request.AbstractHTTPHandler.__init__(self)

    def https_open(self, req):
        return request.HTTPSHandler().https_open(req)


def local_opener(*handlers):
    return request.build_opener(request.ProxyHandler({}), _LazyHTTPS(), *handlers)


def opener_for_url(url, *handlers):
    try:
        host = (parse.urlparse(str(url or "")).hostname or "").strip().lower()
    except ValueError:
        host = ""
    return local_opener(*handlers) if is_direct_host(host) else request.build_opener(*handlers)


def port_in_use(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET6 if host == "::1" else socket.AF_INET) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((host, port)) == 0


def health_matches(port, service, path="/api/health", timeout=0.8):
    try:
        with local_opener(NoRedirect()).open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            data = json.loads(response.read(4096))
        return isinstance(data, dict) and data.get("ok") is True and data.get("service") == service
    except (OSError, ValueError, HTTPException):
        return False


def address_in_use(exc):
    return exc.errno in (errno.EADDRINUSE, 10048) or getattr(exc, "winerror", None) == 10048


def port_conflict(port, service, path="/api/health"):
    reason = "同源服务已运行" if health_matches(port, service, path, 0.35) else "已被其他程序占用"
    return OSError(errno.EADDRINUSE, f"端口 {port} {reason}，请检查已运行的服务或更换端口")
