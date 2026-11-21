import asyncio
import logging
import json
import os
import socket
import time
import ipaddress
from urllib.parse import urlparse, urlunparse, parse_qs, quote
from aiohttp import web, ClientSession, WSMsgType

# 設定 (settings)
# ANTech: bind on '::' (dual-stack) so Railway IPv6 private networking works and
# IPv4 siblings (a plain Docker network) work too. asyncio's create_server, which
# web.TCPSite uses, forces IPV6_V6ONLY=1 on every AF_INET6 socket, so main() opens
# the socket itself with V6ONLY=0 (same fix as browser-use/run.py).
LISTEN_HOST = '::'
LISTEN_PORT = 9222
TARGET_HOST = 'localhost'
TARGET_PORT = 9223

TARGET_BASE_URL = f'http://{TARGET_HOST}:{TARGET_PORT}'

# ANTech: optional bearer auth. If CDP_AUTH_TOKEN is set, a request to :9222 is
# authorized when it presents the token (Authorization: Bearer <t> header or
# ?token=<t> query param).
CDP_AUTH_TOKEN = os.environ.get('CDP_AUTH_TOKEN', '').strip()

# ANTech: source-IP allowlist. CDP_ALLOWED_CLIENTS is a comma-separated list of
# hostnames (e.g. "spr-clawbot.railway.internal"). A request whose peer IP
# resolves to one of these hosts is authorized WITHOUT a token. This is required
# because OpenClaw's browser tool cannot send the token: it drops the query
# string when building the /json/version discovery URL (new URL()) and its CDP
# profile schema rejects custom headers. Railway's private network is per-project
# isolated, IPv6 ULA, and preserves source IPs with no NAT, so the peer IP is the
# sibling's real *.railway.internal address — a reliable identity here.
CDP_ALLOWED_CLIENTS = [
    h.strip() for h in os.environ.get('CDP_ALLOWED_CLIENTS', '').split(',') if h.strip()
]

# ANTech: host:port to advertise in rewritten webSocketDebuggerUrl. Chromium
# reports ws://localhost:9223/... which a sibling container cannot reach. We
# normally rewrite the netloc to the request's Host header, but some CDP clients
# (Playwright's connectOverCDP, used by OpenClaw) issue the /json/version probe
# without a usable Host header, so the rewrite would fall back to the raw
# localhost:9223 and the client then connects to its OWN localhost (ECONNREFUSED).
# CDP_ADVERTISE_HOST makes the rewrite deterministic regardless of the client.
# e.g. "chrome-openclaw.railway.internal:9222".
CDP_ADVERTISE_HOST = os.environ.get('CDP_ADVERTISE_HOST', '').strip()
# Fail CLOSED when no auth is configured. Only allow an unauthenticated proxy if
# this is set true explicitly — prevents an env mistake from silently opening the
# CDP plane on a locked-down image.
ALLOW_UNAUTHENTICATED_CDP = os.environ.get('ALLOW_UNAUTHENTICATED_CDP', '').strip().lower() in ('1', 'true', 'yes')
_ALLOWED_TTL_SEC = 30.0
# ts = last SUCCESSFUL resolve; last_attempt = last resolve try (rate-limits forced refresh).
_allowed_cache = {'ts': -1e9, 'last_attempt': -1e9, 'ips': frozenset()}

# Loopback addresses are exempt from auth so local healthchecks / supervisor work.
LOOPBACK_ADDRS = ('127.0.0.1', '::1', '::ffff:127.0.0.1')

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

if not CDP_AUTH_TOKEN and not CDP_ALLOWED_CLIENTS:
    logging.warning(
        "Neither CDP_AUTH_TOKEN nor CDP_ALLOWED_CLIENTS is set: CDP proxy on :%d "
        "will %s. Set CDP_ALLOWED_CLIENTS to restrict access.",
        LISTEN_PORT,
        "allow all (ALLOW_UNAUTHENTICATED_CDP=true)" if ALLOW_UNAUTHENTICATED_CDP
        else "REJECT all non-loopback requests (fail closed)",
    )
else:
    logging.info(
        "CDP auth: allowed-clients=%s (required when set), token=%s",
        CDP_ALLOWED_CLIENTS or 'none',
        'accepted' if CDP_AUTH_TOKEN else 'off',
    )


def _norm_ip(addr):
    """Normalize an IP string (strip zone id; canonicalize) for comparison."""
    if not addr:
        return addr
    try:
        ip = ipaddress.ip_address(addr.split('%', 1)[0])
    except ValueError:
        return addr
    # A dual-stack '::' listener reports an IPv4 peer as ::ffff:a.b.c.d, while DNS
    # returns a.b.c.d: compare the plain IPv4 form. Railway's private network is
    # IPv6-only, so this first showed on a Docker IPv4 network (ant-srv-001).
    mapped = getattr(ip, 'ipv4_mapped', None)
    return str(mapped if mapped is not None else ip)


def _resolve_allowed_ips(force=False):
    """Resolve CDP_ALLOWED_CLIENTS hostnames to a set of normalized IPs.

    Cached for _ALLOWED_TTL_SEC. `force=True` re-resolves immediately (rate-limited
    to once per 3s) — used on a peer-IP miss so a sibling that just redeployed to a
    new private IP isn't locked out for the full TTL. `ts` (freshness) is bumped
    ONLY on a successful resolve, so a run of DNS failures keeps retrying rather
    than freezing a stale set as "fresh".
    """
    if not CDP_ALLOWED_CLIENTS:
        return frozenset()
    now = time.monotonic()
    if not force and (now - _allowed_cache['ts'] < _ALLOWED_TTL_SEC):
        return _allowed_cache['ips']
    if force and (now - _allowed_cache['last_attempt'] < 3.0):
        return _allowed_cache['ips']
    _allowed_cache['last_attempt'] = now
    ips = set()
    for host in CDP_ALLOWED_CLIENTS:
        try:
            for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP):
                ips.add(_norm_ip(info[4][0]))
        except socket.gaierror as e:
            logging.warning("CDP_ALLOWED_CLIENTS: could not resolve %s: %s", host, e)
    if ips:
        _allowed_cache['ips'] = frozenset(ips)
        _allowed_cache['ts'] = now  # bump freshness only on success
    return _allowed_cache['ips']


def _peer_ip(request):
    peer = request.transport.get_extra_info('peername') if request.transport else None
    return _norm_ip(peer[0]) if peer else None


def _is_loopback_ip(ip):
    """True for IPv4/IPv6 loopback, including IPv4-mapped (::ffff:127.0.0.1)."""
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip in LOOPBACK_ADDRS
    mapped = getattr(addr, 'ipv4_mapped', None)
    if mapped is not None:
        addr = mapped
    return addr.is_loopback


def _is_loopback(request):
    """Return True if the request originates from a loopback peer."""
    return _is_loopback_ip(_peer_ip(request))


def _peer_allowlisted(request):
    """True if the peer IP is in the allowlist; re-resolves once on a miss."""
    ip = _peer_ip(request)
    if not ip:
        return False
    if ip in _resolve_allowed_ips():
        return True
    # Miss: the sibling may have just redeployed to a new IP — force one
    # rate-limited refresh before denying.
    return ip in _resolve_allowed_ips(force=True)


def _extract_token(request):
    """Pull a token from the Authorization header or the ?token= query param."""
    auth = request.headers.get('Authorization', '')
    if auth.lower().startswith('bearer '):
        return auth[7:].strip()
    # Fall back to query param: CDP discovery + the ws upgrade can't always set
    # custom headers, so ?token= is the reliable path for OpenClaw / browser-use.
    qs = parse_qs(urlparse(request.path_qs).query)
    if 'token' in qs and qs['token']:
        return qs['token'][0]
    return None


def _is_authorized(request):
    """Auth gate (loopback always allowed for local healthchecks/supervisor).

    LOCKDOWN: when CDP_ALLOWED_CLIENTS is set, a non-loopback request MUST come
    from an allowlisted peer IP — a bearer token alone is NOT sufficient (the
    token is shared across sibling services, so token-only would let any sibling
    in and weaken "only spr-clawbot"). When no allowlist is configured, fall back
    to token-only (legacy), and if nothing is configured, fail closed unless
    ALLOW_UNAUTHENTICATED_CDP=true.
    """
    if _is_loopback(request):
        return True
    if CDP_ALLOWED_CLIENTS:
        return _peer_allowlisted(request)
    if CDP_AUTH_TOKEN:
        return _extract_token(request) == CDP_AUTH_TOKEN
    return ALLOW_UNAUTHENTICATED_CDP


def _strip_token_from_raw_query(query):
    """Remove only our own `token=` param from a raw query string, preserving
    everything else verbatim.

    NOTE: some CDP endpoints carry non key/value queries (e.g.
    /json/new?<url-encoded-target-url>), so we MUST NOT round-trip through
    parse_qs/urlencode — that would corrupt the target URL. We operate on the
    raw `&`-separated segments instead and only drop the exact `token` segment.
    """
    if not query:
        return query
    kept = [
        seg for seg in query.split('&')
        if seg and seg.split('=', 1)[0] != 'token'
    ]
    return '&'.join(kept)


def _forward_path_qs(request):
    """Path+query forwarded to the target, with our ?token= param removed.

    Chromium's CDP endpoints are path-routed and the token is only meaningful to
    this proxy, so we strip it before forwarding to keep the upstream URL clean.
    """
    parsed = urlparse(request.path_qs)
    if not parsed.query:
        return request.path_qs
    new_query = _strip_token_from_raw_query(parsed.query)
    return urlunparse(parsed._replace(query=new_query))


def _with_token_query(url_parts, token):
    """Append `token=<token>` to a parsed URL's raw query (preserving the rest).

    Used to carry the headerless discovery token onto a rewritten
    webSocketDebuggerUrl so the follow-up WS connect re-presents the same token.

    The token is percent-encoded so a value with reserved chars (+, &, %, # ...)
    round-trips losslessly: parse_qs on the WS reconnect decodes it back to the
    original before comparison against CDP_AUTH_TOKEN.
    """
    encoded = quote(token, safe='')
    existing = _strip_token_from_raw_query(url_parts.query)
    new_query = f"{existing}&token={encoded}" if existing else f"token={encoded}"
    return url_parts._replace(query=new_query)

async def proxy_http(request):
    """通常のHTTPリクエストをプロキシする"""
    # ANTech: bearer auth gate (loopback-exempt; no-op when token unset).
    if not _is_authorized(request):
        logging.warning("Rejected unauthenticated CDP HTTP request: %s", request.path)
        return web.json_response({"error": "unauthorized"}, status=401)

    original_host = request.headers.get('Host')
    # ANTech: strip our ?token= param before forwarding upstream.
    target_url = f"{TARGET_BASE_URL}{_forward_path_qs(request)}"

    # ターゲットへのリクエストヘッダーを準備
    forward_headers = dict(request.headers)
    forward_headers['Host'] = f'{TARGET_HOST}:{TARGET_PORT}'

    async with ClientSession() as session:
        try:
            async with session.request(
                request.method,
                target_url,
                headers=forward_headers,
                data=await request.read()
            ) as resp:
                content = await resp.read()
                # ヘッダーはミュータブルなdictにコピーする
                response_headers = dict(resp.headers)

                # /json/version, /json, /json/list の場合、レスポンスを書き換える
                # ANTech: advertise a deterministic host (CDP_ADVERTISE_HOST) so the
                # rewrite works even for clients whose probe lacks a Host header;
                # fall back to the request Host header.
                advertise_host = CDP_ADVERTISE_HOST or original_host
                # Normalize a trailing slash: Playwright's connectOverCDP probes
                # "/json/version/" (with slash), which must be rewritten too — else
                # the client receives the raw ws://localhost:9223 and connect fails.
                norm_path = request.path.split('?', 1)[0].rstrip('/') or '/'
                if norm_path in ('/json/version', '/json', '/json/list') and resp.status == 200 and advertise_host:
                    try:
                        data = json.loads(content)

                        # /json の場合はリスト内の各要素を処理
                        items = data if isinstance(data, list) else [data]

                        # ANTech: if the client used the headerless ?token= auth flow on
                        # discovery, carry that token onto the rewritten WS URL so the
                        # subsequent WebSocket connect passes the same auth gate.
                        client_token = _extract_token(request) if CDP_AUTH_TOKEN else None

                        for item in items:
                            if 'webSocketDebuggerUrl' in item:
                                ws_url_parts = urlparse(item['webSocketDebuggerUrl'])
                                new_ws_url_parts = ws_url_parts._replace(netloc=advertise_host)
                                if client_token:
                                    new_ws_url_parts = _with_token_query(new_ws_url_parts, client_token)
                                item['webSocketDebuggerUrl'] = urlunparse(new_ws_url_parts)
                                logging.info(f"Rewrote webSocketDebuggerUrl for host: {advertise_host}")

                        content = json.dumps(data).encode('utf-8')
                        response_headers['Content-Length'] = str(len(content))

                    except (json.JSONDecodeError, KeyError) as e:
                        logging.warning(f"Failed to modify {request.path} response: {e}")

                # aiohttpに再圧縮させないようにContent-Encodingを削除
                if 'Content-Encoding' in response_headers:
                    del response_headers['Content-Encoding']

                # Transfer-Encodingヘッダも削除
                if 'Transfer-Encoding' in response_headers:
                    del response_headers['Transfer-Encoding']

                response = web.Response(
                    body=content,
                    status=resp.status,
                    headers=response_headers
                )
                return response
        except Exception as e:
            logging.error(f"Error proxying HTTP request: {e}")
            return web.Response(status=502, text="Bad Gateway")


async def proxy_websocket(request):
    """WebSocket接続をプロキシする"""
    # ANTech: bearer auth gate for the WS upgrade. Reject before the handshake
    # so unauthenticated clients never get an open socket. close code 4401.
    if not _is_authorized(request):
        logging.warning("Rejected unauthenticated CDP WebSocket upgrade: %s", request.path)
        ws_reject = web.WebSocketResponse()
        await ws_reject.prepare(request)
        await ws_reject.close(code=4401, message=b'unauthorized')
        return ws_reject

    # クライアントからのWebSocket接続を準備
    # heartbeat=30でkeep-aliveを設定
    # max_msg_size=200MBでbrowser-useの大きなDOMスナップショットに対応
    ws_server = web.WebSocketResponse(heartbeat=30, max_msg_size=200*1024*1024)
    await ws_server.prepare(request)

    # ターゲットへのWebSocket接続を準備
    # ANTech: strip our ?token= param before forwarding upstream.
    target_url = f"ws://{TARGET_HOST}:{TARGET_PORT}{_forward_path_qs(request)}"
    # ANTech: forward NO client handshake headers, only the Host. Copying them all
    # passed the client's Sec-WebSocket-Extensions (permessage-deflate) to Chrome,
    # which then compressed its frames although aiohttp (compress=0) had not
    # negotiated it: every first reply failed with "Received frame with non-zero
    # reserved bits" (Chrome 159, ant-srv-001, 2026-11-21).
    headers = {'Host': f'{TARGET_HOST}:{TARGET_PORT}'}

    async with ClientSession() as session:
        try:
            # heartbeat=30でkeep-aliveを設定
            # max_msg_size=200MBでbrowser-useの大きなDOMスナップショットに対応
            async with session.ws_connect(target_url, headers=headers, heartbeat=30, max_msg_size=200*1024*1024) as ws_client:
                logging.info("WebSocket connection established.")

                # 接続状態を追跡するためのイベント
                shutdown_event = asyncio.Event()

                async def forward_to_client():
                    """ターゲット -> プロキシ -> クライアント"""
                    msg_from_target = 0
                    try:
                        async for msg in ws_client:
                            if shutdown_event.is_set():
                                logging.debug("Forward to client: shutdown_event is set, breaking")
                                break
                            if msg.type == WSMsgType.TEXT:
                                msg_from_target += 1
                                # Log errors from Chrome
                                if '"error"' in msg.data:
                                    logging.warning(f"Forward to client [{msg_from_target}] ERROR: {msg.data[:500]}")
                                if not ws_server.closed:
                                    await ws_server.send_str(msg.data)
                            elif msg.type == WSMsgType.BINARY:
                                if not ws_server.closed:
                                    await ws_server.send_bytes(msg.data)
                            elif msg.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                                logging.info(f"Forward to client: received CLOSED/ERROR message type={msg.type}")
                                break
                            elif msg.type == WSMsgType.PING:
                                logging.debug("Forward to client: received PING")
                            elif msg.type == WSMsgType.PONG:
                                logging.debug("Forward to client: received PONG")
                    except Exception as e:
                        logging.warning(f"Forward to client exception: {type(e).__name__}: {e}")
                    finally:
                        shutdown_event.set()
                        logging.info(f"Forward to client finished. ws_client.closed={ws_client.closed}, ws_server.closed={ws_server.closed}")


                msg_count = [0, 0]  # [to_target, from_target]

                async def forward_to_target():
                    """クライアント -> プロキシ -> ターゲット"""
                    try:
                        async for msg in ws_server:
                            if shutdown_event.is_set():
                                logging.debug("Forward to target: shutdown_event is set, breaking")
                                break
                            if msg.type == WSMsgType.TEXT:
                                msg_count[0] += 1
                                if msg_count[0] <= 10:  # First 10 messages
                                    logging.debug(f"Forward to target [{msg_count[0]}]: {msg.data[:200]}...")
                                if not ws_client.closed:
                                    await ws_client.send_str(msg.data)
                            elif msg.type == WSMsgType.BINARY:
                                if not ws_client.closed:
                                    await ws_client.send_bytes(msg.data)
                            elif msg.type in (WSMsgType.CLOSED, WSMsgType.ERROR):
                                logging.info(f"Forward to target: received CLOSED/ERROR message type={msg.type}")
                                break
                            elif msg.type == WSMsgType.CLOSE:
                                logging.info(f"Forward to target: received CLOSE message, close_code={getattr(msg, 'extra', None)}")
                                break
                    except Exception as e:
                        logging.warning(f"Forward to target exception: {type(e).__name__}: {e}")
                    finally:
                        shutdown_event.set()
                        logging.info(f"Forward to target finished. ws_client.closed={ws_client.closed}, ws_server.closed={ws_server.closed}")

                # 双方向のメッセージ転送を並行して実行
                # どちらかが終了したら両方を終了させる
                tasks = [
                    asyncio.create_task(forward_to_client()),
                    asyncio.create_task(forward_to_target())
                ]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

                # 残りのタスクをキャンセル
                for task in pending:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

        except Exception as e:
            logging.error(f"Error proxying WebSocket: {e}")
        finally:
            if not ws_server.closed:
                await ws_server.close()
            logging.info("WebSocket connection closed.")

    return ws_server


async def handle_request(request):
    """HTTPとWebSocketのリクエストを振り分ける"""
    # WebSocketへのアップグレードリクエストか判定
    if 'Upgrade' in request.headers and request.headers.get('Upgrade', '').lower() == 'websocket':
        return await proxy_websocket(request)
    else:
        return await proxy_http(request)

async def main():
    app = web.Application()
    app.router.add_route('*', '/{path:.*}', handle_request)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind((LISTEN_HOST, LISTEN_PORT))
    site = web.SockSite(runner, sock)
    await site.start()
    logging.info(f"CDP reverse proxy started on http://{LISTEN_HOST}:{LISTEN_PORT}")
    # サーバーを永続的に実行
    await asyncio.Event().wait()

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Proxy server shutting down.")
