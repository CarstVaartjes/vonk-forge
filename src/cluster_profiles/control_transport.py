"""Synchronous streaming facade over cancellable HTTPS I/O.

One deadline covers connection, request delivery, headers, and every body read.
The caller still owns response size, media, and canonical contract validation.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import signal
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Callable, Coroutine
from concurrent.futures import Future
from email.message import Message
from typing import IO, Any, Self, cast

import httpx2

from cluster_profiles.control_client.errors import ControlTransportUnsupported

_DNS_LOCK = threading.Lock()
_DNS_PENDING: dict[tuple[object, ...], Future[Any]] = {}


def _resolve_address(arguments: tuple[Any, ...]) -> Future[Any]:
    """Share only in-flight system lookups; completed answers are not cached."""

    with _DNS_LOCK:
        if existing := _DNS_PENDING.get(arguments):
            return existing
        result: Future[Any] = Future()
        _DNS_PENDING[arguments] = result

    def resolve() -> None:
        try:
            result.set_result(socket.getaddrinfo(*arguments))
        except BaseException as error:  # noqa: BLE001 - the waiter must always complete
            result.set_exception(error)
        finally:
            with _DNS_LOCK:
                _DNS_PENDING.pop(arguments)

    try:
        threading.Thread(target=resolve, name="vonk-dns", daemon=True).start()
    except (RuntimeError, OSError) as error:
        with _DNS_LOCK:
            _DNS_PENDING.pop(arguments)
        result.set_exception(error)
    return result


class _HTTPSLoop(asyncio.SelectorEventLoop):
    async def getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        # The system resolver cannot be interrupted. Its worker may finish
        # later, but only returns addresses: it never opens a connection or
        # receives credentials. Cancelling the task discards that late answer.
        # Unlike asyncio's default executor, this worker does not hold process
        # shutdown open while an expired request waits for system DNS.
        result = _resolve_address((host, port, family, type, proto, flags))
        return await asyncio.shield(asyncio.wrap_future(result))


def _defer_sigint(action: Callable[[], None]) -> None:
    """Defer default SIGINT on the main thread while ``action`` releases resources."""

    # Runner.close drives shutdown coroutines without Runner.run's SIGINT
    # handling. Defer Ctrl-C across that boundary so it cannot abandon an
    # unawaited coroutine; deliver it after resources have been released.
    if threading.current_thread() is not threading.main_thread():
        action()
        return
    handler = signal.getsignal(signal.SIGINT)
    if handler != signal.default_int_handler:
        action()
        return
    interrupted = False

    def defer(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True

    signal.signal(signal.SIGINT, defer)
    try:
        action()
    finally:
        signal.signal(signal.SIGINT, handler)
        if interrupted:
            raise KeyboardInterrupt


def _finalize_response(
    request: urllib.request.Request, response: HTTPSResponse
) -> HTTPSResponse:
    if response.status >= 300:
        # Preserve the existing injected opener boundary for all consumers,
        # including streaming artifact transfers, without following redirects.
        raise urllib.error.HTTPError(
            request.full_url,
            response.status,
            "control HTTP response",
            response.headers,
            # urllib consumes only read/close/closed, provided by this stream.
            cast(IO[bytes], response),
        )
    return response


_TRUST_ENV_KEYS = (
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def _transport_env_key() -> tuple[str | None, ...]:
    return tuple(os.environ.get(name) for name in _TRUST_ENV_KEYS)


class HTTPSSession:
    """One reusable asyncio runner and httpx2 client for sequential HTTPS calls.

    Concurrent opens while the pooled runner is in use fall back to isolated
    per-request runners so threaded readers share one session safely.
    """

    def __init__(self, *, trust_env: bool = True) -> None:
        self._trust_env = trust_env
        self._lock = threading.Lock()
        self._runner: asyncio.Runner | None = None
        self._client: httpx2.AsyncClient | None = None
        self._env_key: tuple[str | None, ...] | None = None
        self._in_use = False
        self._closed = False
        self._interrupted = False

    @property
    def closed(self) -> bool:
        return self._closed

    def _checkout(self) -> Self | None:
        """Reserve the pooled runner for one response, or return None if busy."""
        with self._lock:
            if self._closed:
                raise ValueError("HTTPS session is closed")
            if self._in_use:
                return None
            self._in_use = True
            return self

    def _acquire_runner(self) -> asyncio.Runner:
        if self._interrupted and self._runner is not None:
            self._reset_interrupted()
        if self._runner is None:
            self._runner = asyncio.Runner(loop_factory=_HTTPSLoop)
        return self._runner

    async def _acquire_client(self) -> httpx2.AsyncClient:
        env_key = _transport_env_key() if self._trust_env else None
        if self._client is not None and env_key != self._env_key:
            previous = self._client
            self._client = None
            await previous.aclose()
        if self._client is None:
            try:
                self._client = httpx2.AsyncClient(
                    timeout=None,
                    follow_redirects=False,
                    verify=True,
                    trust_env=self._trust_env,
                    limits=httpx2.Limits(keepalive_expiry=30.0),
                )
            except ImportError:
                # A proxy scheme whose package is missing: a typed error, not a
                # traceback.
                raise ControlTransportUnsupported from None
            self._env_key = env_key
        return self._client

    def _mark_interrupted(self) -> None:
        with self._lock:
            self._interrupted = True

    def open(self, request: urllib.request.Request, *, timeout: float) -> HTTPSResponse:
        response = HTTPSResponse(
            request,
            timeout,
            trust_env=self._trust_env,
            _session=self,
        )
        return _finalize_response(request, response)

    def _take_runner_locked(
        self,
    ) -> tuple[asyncio.Runner | None, httpx2.AsyncClient | None, bool]:
        runner, client, interrupted = self._runner, self._client, self._interrupted
        self._runner = None
        self._client = None
        self._env_key = None
        self._interrupted = False
        return runner, client, interrupted

    @staticmethod
    def _teardown_runner(
        runner: asyncio.Runner | None,
        client: httpx2.AsyncClient | None,
        *,
        interrupted: bool,
    ) -> None:
        if runner is None:
            return
        try:
            if client is not None:
                runner.run(client.aclose())
        except Exception:
            # An interrupted loop may refuse to run its own cleanup. The
            # interrupt is the real outcome; the sockets die with the process.
            if not interrupted:
                raise
        finally:
            runner.close()

    def _release(self) -> None:
        """Release the pooled runner; tear it down if close() ran while busy."""
        with self._lock:
            self._in_use = False
            if not self._closed:
                return
            runner, client, interrupted = self._take_runner_locked()
        self._teardown_runner(runner, client, interrupted=interrupted)

    def _reset_interrupted(self) -> None:
        with self._lock:
            runner, client, _ = self._take_runner_locked()
        if runner is None:
            return

        def teardown() -> None:
            if client is not None:
                with contextlib.suppress(Exception):
                    runner.run(client.aclose())
            with contextlib.suppress(Exception):
                runner.close()

        _defer_sigint(teardown)

    def _close_runner(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._in_use:
                # A response is actively driving the runner; its _release()
                # will tear it down once the loop is no longer running.
                return
            runner, client, interrupted = self._take_runner_locked()
        self._teardown_runner(runner, client, interrupted=interrupted)

    def close(self) -> None:
        _defer_sigint(self._close_runner)

    def _close_after_failure(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, *_args: object) -> None:
        if exc_type is None:
            self.close()
        else:
            self._close_after_failure()


class HTTPSResponse(io.BufferedIOBase):
    _session: HTTPSSession | None = None

    def __init__(
        self,
        request: urllib.request.Request,
        timeout: float,
        *,
        trust_env: bool = True,
        _session: HTTPSSession | None = None,
    ) -> None:
        self._session = _session._checkout() if _session is not None else None
        try:
            self._runner = (
                self._session._acquire_runner()
                if self._session is not None
                else asyncio.Runner(loop_factory=_HTTPSLoop)
            )
        except BaseException:
            if self._session is not None:
                self._session._release()
            raise
        self._deadline = self._runner.get_loop().time() + timeout
        self._client: httpx2.AsyncClient | None = None
        self._response: httpx2.Response | None = None
        self._body: AsyncIterator[bytes] | None = None
        self._pending = b""
        self._ended = False
        self._closed = False
        self._interrupted = False
        try:
            self._response = self._run(
                self._open(request, timeout, trust_env=trust_env)
            )
        except BaseException:
            # Cleanup never replaces the cause: a Ctrl-C must stay a Ctrl-C.
            self._close_after_failure()
            raise
        assert self._response is not None
        self.status = self._response.status_code
        self.headers = Message()
        for name, value in self._response.headers.multi_items():
            self.headers[name] = value

    def _run[T](self, work: Coroutine[Any, Any, T]) -> T:
        async def bounded() -> T:
            async with asyncio.timeout_at(self._deadline):
                return await work

        attempt = bounded()
        # Runner.run arms its SIGINT handler only here, so only here can its
        # Ctrl-C bookkeeping be missed.
        armed = (
            threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGINT) is signal.default_int_handler
        )
        try:
            return self._runner.run(attempt)
        except KeyboardInterrupt:
            # The runner's SIGINT handler can raise inside the loop's own
            # bookkeeping, leaving the loop unfit to drive more work.
            self._interrupted = True
            if self._session is not None:
                self._session._mark_interrupted()
            raise
        except asyncio.CancelledError:
            # Only the runner's SIGINT handler cancels this task (the deadline
            # becomes TimeoutError). Runner.run reports that cancel as Ctrl-C
            # only when its own interrupt counter saw it, and a signal landing
            # between handler install and counter reset is missed. When this
            # run armed that handler, a cancelled task is the operator's
            # interrupt, whichever await it landed in. Elsewhere (worker
            # threads) it stays a cancel.
            if not armed:
                raise
            self._interrupted = True
            if self._session is not None:
                self._session._mark_interrupted()
            raise KeyboardInterrupt from None
        except (httpx2.HTTPError, OSError) as error:
            # Keep the typed cause for safe classification, never its raw text.
            raise urllib.error.URLError(error) from None
        finally:
            # SIGINT can arrive before Runner adopts either coroutine. Close
            # both even when no task was created, then allow a fresh attempt.
            attempt.close()
            work.close()

    async def _open(
        self,
        request: urllib.request.Request,
        timeout: float,  # noqa: ASYNC109 -- the timeout configures the HTTP client, not this coroutine's wait
        *,
        trust_env: bool,
    ) -> httpx2.Response:
        if self._session is not None:
            client = await self._session._acquire_client()
        else:
            try:
                self._client = httpx2.AsyncClient(
                    timeout=timeout,
                    follow_redirects=False,
                    verify=True,
                    trust_env=trust_env,
                )
            except ImportError:
                # A proxy scheme whose package is missing: a typed error, not a
                # traceback.

                raise ControlTransportUnsupported from None
            client = self._client
        data = request.data
        content: bytes | AsyncIterator[bytes] | None
        if data is None or isinstance(data, bytes):
            content = data
        elif isinstance(data, io.BufferedIOBase):
            # Artifact inputs are already opened and verified by their owner.
            # Read bounded chunks; never materialize the entire file in memory.
            async def chunks() -> AsyncIterator[bytes]:
                while chunk := data.read(64 * 1024):
                    yield chunk
                    await asyncio.sleep(0)

            content = chunks()
        else:
            raise TypeError("HTTPS request body must be bytes or an open binary file")
        outgoing = client.build_request(
            request.get_method(),
            request.full_url,
            headers={"Accept-Encoding": "identity", **dict(request.header_items())},
            content=content,
            timeout=timeout,
        )
        self._response = await client.send(outgoing, stream=True)
        self._body = self._response.aiter_raw()
        return self._response

    async def _read(self, amount: int) -> bytes:
        assert self._body is not None
        result = bytearray()
        while len(result) < amount:
            if self._pending:
                length = min(amount - len(result), len(self._pending))
                result.extend(self._pending[:length])
                self._pending = self._pending[length:]
            elif self._ended:
                break
            else:
                try:
                    self._pending = await anext(self._body)
                except StopAsyncIteration:
                    self._ended = True
        return bytes(result)

    def read(self, amount: int = -1, /) -> bytes:  # pyright: ignore[reportIncompatibleMethodOverride]  # an HTTPS read needs a byte bound; read(None) is refused
        if amount < 0:
            raise ValueError("HTTPS reads must have a byte bound")
        if self._closed:
            raise ValueError("HTTPS response is closed")
        return self._run(self._read(amount))

    @property
    def closed(self) -> bool:
        return self._closed

    async def _close(self) -> None:
        if self._response is not None:
            await self._response.aclose()
        if self._client is not None:
            await self._client.aclose()

    def close(self) -> None:
        _defer_sigint(self._close_runner)

    def _close_runner(self) -> None:
        if self._closed:
            return
        self._closed = True
        owns_runner = self._session is None
        try:
            if owns_runner or self._response is not None:
                self._runner.run(self._close())
        except Exception:
            # An interrupted loop may refuse to run its own cleanup. The
            # interrupt is the real outcome; the sockets die with the process.
            if not self._interrupted:
                raise
        finally:
            # Drop every object that references the loop, so the loop is freed
            # here rather than by a later garbage collection, where a Ctrl-C
            # landing in its finalizer would be swallowed.
            self._body = None
            self._response = None
            self._client = None
            if owns_runner:
                self._runner.close()
            elif self._session is not None:
                self._session._release()

    def _close_after_failure(self) -> None:
        """Close while an exception is in flight, without replacing it."""

        with contextlib.suppress(Exception):
            self.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, *_args: object) -> None:
        if exc_type is None:
            self.close()
        else:
            self._close_after_failure()


def open_https(
    request: urllib.request.Request, *, timeout: float, trust_env: bool = True
) -> HTTPSResponse:
    response = HTTPSResponse(request, timeout, trust_env=trust_env)
    return _finalize_response(request, response)
