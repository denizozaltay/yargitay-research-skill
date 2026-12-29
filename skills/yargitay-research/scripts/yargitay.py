#!/usr/bin/env python3
"""Retrieve Yargitay decisions from the Ministry of Justice Bedesten service.

The website endpoints used here are public but undocumented.  Keep HTTP and
response-shape concerns in this module; legal analysis belongs to the agent.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import html
import json
import os
import random
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

BASE_URL = "https://bedesten.adalet.gov.tr"
SEARCH_PATH = "/emsal-karar/searchDocuments"
DOCUMENT_PATH = "/emsal-karar/getDocumentContent"
SOURCE = "bedesten_yargitay"
DEFAULT_TIMEOUT = 30.0
DEFAULT_MIN_INTERVAL = 3.0
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
DEFAULT_MAX_RESULTS = 100
DEFAULT_MAX_PAGES = 50
CACHE_VERSION = 2
VERSION = "2.1.1"
MAX_VERIFY_DOCUMENTS = 5
RATE_LIMIT_STATE_FILENAME = ".request-rate-limit"
USER_AGENT = f"yargitay-research-skill/{VERSION} (+public legal research client)"


class YargitayError(Exception):
    """Expected client error that can be represented as stable JSON."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = dict(details or {})

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.details:
            result["details"] = self.details
        return result


class JsonArgumentParser(argparse.ArgumentParser):
    """Route invalid CLI input through the machine-readable error contract."""

    def error(self, message: str) -> None:
        raise YargitayError("invalid_arguments", message)


class Transport(Protocol):
    def request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class ClientConfig:
    base_url: str = BASE_URL
    timeout: float = DEFAULT_TIMEOUT
    min_interval: float = DEFAULT_MIN_INTERVAL
    max_retries: int = 2
    retry_base: float = 5.0
    rate_limit_path: Path | None = None


class SharedRateLimiter:
    """Best-effort cross-process spacing for requests to the official website."""

    def __init__(
        self,
        path: Path,
        min_interval: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = path
        self.lock_path = path.with_name(path.name + ".lock")
        self.min_interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._monotonic = monotonic

    def wait(self) -> bool:
        """Wait for a shared slot; return False when persistence is unavailable."""
        if self.min_interval <= 0:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False

        deadline = self._monotonic() + max(10.0, self.min_interval * 3 + 1)
        while True:
            acquired = self._acquire_lock()
            if acquired is True:
                break
            if acquired is None:
                return False
            if self._clear_stale_lock():
                continue
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return False
            self._sleep(min(0.05, remaining))

        try:
            now = self._clock()
            last_request = self._read_timestamp()
            if last_request is not None:
                elapsed = now - last_request
                wait_for = (
                    self.min_interval if elapsed < 0 else max(0.0, self.min_interval - elapsed)
                )
                if wait_for > 0:
                    self._sleep(wait_for)
                    now = self._clock()
            return self._write_timestamp(now)
        finally:
            try:
                self.lock_path.unlink()
            except OSError:
                pass

    def _acquire_lock(self) -> bool | None:
        try:
            descriptor = os.open(
                self.lock_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError:
            return False
        except OSError:
            return None
        os.close(descriptor)
        return True

    def _clear_stale_lock(self) -> bool:
        try:
            age = self._clock() - self.lock_path.stat().st_mtime
            if age <= max(30.0, self.min_interval * 10):
                return False
            self.lock_path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def _read_timestamp(self) -> float | None:
        try:
            value = float(self.path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None
        return value if value >= 0 else None

    def _write_timestamp(self, value: float) -> bool:
        temporary_name: str | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            with os.fdopen(descriptor, "w", encoding="ascii", newline="\n") as stream:
                stream.write(f"{value:.6f}\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, self.path)
            return True
        except OSError:
            if temporary_name is not None:
                try:
                    os.unlink(temporary_name)
                except OSError:
                    pass
            return False


class UrlLibTransport:
    """Small stateful HTTP transport with throttling, and bounded retry."""

    def __init__(
        self,
        config: ClientConfig,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        opener: Any | None = None,
    ) -> None:
        self.config = config
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request_at: float | None = None
        self._shared_limiter = (
            SharedRateLimiter(
                config.rate_limit_path,
                config.min_interval,
                sleep=sleep,
                clock=wall_clock,
                monotonic=monotonic,
            )
            if config.rate_limit_path is not None
            else None
        )
        self._opener = opener or urllib.request.build_opener()

    def request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]:
        url = self._build_url(path, params)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers=self._headers(has_body=body is not None),
        )

        for attempt in range(self.config.max_retries + 1):
            self._throttle()
            try:
                with self._opener.open(request, timeout=self.config.timeout) as response:
                    raw = response.read()
                    content_type = response.headers.get("Content-Type", "")
                    if self._looks_rate_limited(response.status, content_type, raw):
                        raise YargitayError(
                            "rate_limited",
                            "The official Ministry of Justice Bedesten service applied an access limit.",
                            retryable=True,
                            details={"status": response.status},
                        )
                    value = self._decode_json(raw, response.status, content_type)
                    official_error = _official_error_from_response(value)
                    if official_error is not None:
                        raise official_error
                    return value
            except urllib.error.HTTPError as exc:
                try:
                    raw = exc.read()
                finally:
                    exc.close()
                if exc.code == 429:
                    error = YargitayError(
                        "rate_limited",
                        "The official Ministry of Justice Bedesten service applied an access limit.",
                        retryable=True,
                        details={"status": exc.code},
                    )
                    retry_after = _parse_retry_after(exc.headers.get("Retry-After"))
                elif 500 <= exc.code < 600:
                    error = YargitayError(
                        "upstream_error",
                        "The official Ministry of Justice Bedesten service returned a server error.",
                        retryable=True,
                        details={"status": exc.code},
                    )
                    retry_after = None
                else:
                    raise YargitayError(
                        "http_error",
                        "The official Ministry of Justice Bedesten service rejected the request.",
                        details={"status": exc.code, "response": _safe_excerpt(raw)},
                    ) from exc
            except YargitayError as exc:
                error = exc
                retry_after = None
            except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
                reason = str(getattr(exc, "reason", exc))
                if re.search(r"tunnel connection failed:\s*403\b", reason, re.I):
                    raise YargitayError(
                        "proxy_access_denied",
                        "The network proxy denied access to bedesten.adalet.gov.tr.",
                        details={"domain": "bedesten.adalet.gov.tr", "status": 403},
                    ) from exc
                error = YargitayError(
                    "network_error",
                    "Could not reach the official Ministry of Justice Bedesten service.",
                    retryable=True,
                    details={"reason": reason},
                )
                retry_after = None

            if not error.retryable or attempt >= self.config.max_retries:
                raise error
            self._sleep(retry_after or self._backoff(attempt))

        raise AssertionError("unreachable")

    def _headers(self, *, has_body: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "User-Agent": USER_AGENT,
        }
        if has_body:
            headers["Content-Type"] = "application/json; charset=UTF-8"
        return headers

    def _build_url(self, path: str, params: Mapping[str, str] | None) -> str:
        url = self.config.base_url.rstrip("/") + "/" + path.lstrip("/")
        return url if not params else url + "?" + urllib.parse.urlencode(params)

    def _throttle(self) -> None:
        if self.config.min_interval <= 0:
            return
        if self._shared_limiter is not None and self._shared_limiter.wait():
            self._last_request_at = self._monotonic()
            return
        if self._last_request_at is not None:
            elapsed = self._monotonic() - self._last_request_at
            if elapsed < self.config.min_interval:
                self._sleep(self.config.min_interval - elapsed)
        self._last_request_at = self._monotonic()

    def _backoff(self, attempt: int) -> float:
        base = self.config.retry_base * (2**attempt)
        return base + random.uniform(0, min(1.0, base * 0.1))

    @staticmethod
    def _looks_rate_limited(status: int, content_type: str, raw: bytes) -> bool:
        if status == 429:
            return True
        if "html" not in content_type.lower():
            return False
        excerpt = raw[:4000].decode("utf-8", "replace").casefold()
        return "erişim sınırı" in excerpt or "erisim siniri" in excerpt

    @staticmethod
    def _decode_json(raw: bytes, status: int, content_type: str) -> Mapping[str, Any]:
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise YargitayError(
                "invalid_response",
                "The official endpoint returned a non-JSON response.",
                details={
                    "status": status,
                    "content_type": content_type,
                    "response": _safe_excerpt(raw),
                },
            ) from exc
        if not isinstance(value, dict):
            raise YargitayError(
                "schema_changed",
                "The official endpoint response root is not an object.",
            )
        return value


class DecisionHtmlParser(HTMLParser):
    """Convert decision HTML into readable text without third-party packages."""

    BLOCK_TAGS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "div",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._ignored_depth += 1
        elif not self._ignored_depth and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._ignored_depth:
            self._ignored_depth -= 1
        elif not self._ignored_depth and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data)

    def text(self) -> str:
        value = html.unescape("".join(self.parts)).replace("\xa0", " ")
        value = re.sub(r"[ \t\f\v]+", " ", value)
        value = re.sub(r" *\n *", "\n", value)
        value = re.sub(r"\n{3,}", "\n\n", value)
        return value.strip()


@dataclass
class DocumentCache:
    directory: Path | None

    def get(self, document_id: str) -> Mapping[str, Any] | None:
        if self.directory is None:
            return None
        path = self.directory / f"{document_id}.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict) or value.get("cache_version") != CACHE_VERSION:
            return None
        return value

    def put(self, document_id: str, value: Mapping[str, Any]) -> bool:
        if self.directory is None:
            return False
        temporary_name: str | None = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            destination = self.directory / f"{document_id}.json"
            fd, temporary_name = tempfile.mkstemp(
                prefix=f".{document_id}.", suffix=".tmp", dir=self.directory
            )
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, destination)
            return True
        except OSError:
            if temporary_name is not None:
                try:
                    os.unlink(temporary_name)
                except OSError:
                    pass
            return False


def _chamber_name(value: str) -> str:
    name = " ".join(value.split())
    key = name.replace("İ", "i").replace("ı", "i").lower().replace("i\u0307", "i")
    if key == "all":
        return ""
    match = re.fullmatch(r"(\d+)\.\s*(hukuk|ceza) dairesi", key)
    if match:
        return f"{match[1]}. {match[2].title()} Dairesi"
    if key in ("ceza genel kurulu", "hukuk genel kurulu"):
        return key.title()
    return name


@dataclass(frozen=True)
class SearchCriteria:
    query: str = ""
    chamber: str = ""
    case_year: str = ""
    case_first: str = ""
    case_last: str = ""
    decision_year: str = ""
    decision_first: str = ""
    decision_last: str = ""
    date_from: str = ""
    date_to: str = ""

    def validate(self) -> None:
        values = [
            self.query,
            _chamber_name(self.chamber),
            self.case_year,
            self.case_first,
            self.case_last,
            self.decision_year,
            self.decision_first,
            self.decision_last,
            self.date_from,
            self.date_to,
        ]
        if not any(value.strip() for value in values):
            raise YargitayError(
                "invalid_arguments", "Provide a query or at least one search filter."
            )
        for name, value in (("date_from", self.date_from), ("date_to", self.date_to)):
            if value:
                if not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value):
                    raise YargitayError("invalid_arguments", f"{name} must use DD.MM.YYYY.")
                try:
                    datetime.strptime(value, "%d.%m.%Y")
                except ValueError as exc:
                    raise YargitayError(
                        "invalid_arguments", f"{name} must use DD.MM.YYYY."
                    ) from exc
        if self.date_from and self.date_to:
            start = datetime.strptime(self.date_from, "%d.%m.%Y")
            end = datetime.strptime(self.date_to, "%d.%m.%Y")
            if start > end:
                raise YargitayError("invalid_arguments", "date_from cannot be later than date_to.")
        for name, value in (("case_year", self.case_year), ("decision_year", self.decision_year)):
            if value and not re.fullmatch(r"\d{4}", value):
                raise YargitayError("invalid_arguments", f"{name} must be a four-digit year.")
        sequence_fields = (
            ("case_first", self.case_first),
            ("case_last", self.case_last),
            ("decision_first", self.decision_first),
            ("decision_last", self.decision_last),
        )
        for name, value in sequence_fields:
            if value and not value.isdigit():
                raise YargitayError("invalid_arguments", f"{name} must contain digits only.")
        _validate_number_range("case", self.case_year, self.case_first, self.case_last)
        _validate_number_range(
            "decision", self.decision_year, self.decision_first, self.decision_last
        )

    def api_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"itemTypeList": ["YARGITAYKARARI"]}
        if self.query.strip():
            fields["phrase"] = self.query.strip()
        if chamber := _chamber_name(self.chamber):
            fields["birimAdi"] = chamber
        for prefix, year, first, last in (
            ("esasNo", self.case_year, self.case_first, self.case_last),
            ("kararNo", self.decision_year, self.decision_first, self.decision_last),
        ):
            if year:
                fields[prefix + "Yil"] = int(year)
                if int(first) == int(last):
                    fields[prefix + "Sira"] = int(first)
        if len(fields) == 1:
            raise YargitayError("invalid_arguments", "Add a search term, chamber or E/K filter.")
        return fields

    def matches(self, row: Mapping[str, Any]) -> bool:
        if chamber := _chamber_name(self.chamber):
            if _chamber_name(row["daire"] or "").casefold() != chamber.casefold():
                return False
        for key, year, first, last in (
            ("esas_no", self.case_year, self.case_first, self.case_last),
            ("karar_no", self.decision_year, self.decision_first, self.decision_last),
        ):
            if year:
                match = re.fullmatch(r"(\d{4})/(?:\d+-)?(\d+)", row[key] or "")
                if not match or match[1] != year or not int(first) <= int(match[2]) <= int(last):
                    return False
        for bound, lower in ((self.date_from, True), (self.date_to, False)):
            if bound:
                day = row["karar_tarihi_iso"]
                limit = _date_to_iso(bound)
                if not day or (day < limit if lower else day > limit):
                    return False
        return True

    def public_filters(self) -> dict[str, str]:
        chamber = _chamber_name(self.chamber)
        return {
            key: value
            for key, value in {
                "chamber": chamber,
                "case_year": self.case_year,
                "case_first": self.case_first,
                "case_last": self.case_last,
                "decision_year": self.decision_year,
                "decision_first": self.decision_first,
                "decision_last": self.decision_last,
                "date_from": self.date_from,
                "date_to": self.date_to,
            }.items()
            if value
        }


@dataclass
class YargitayClient:
    transport: Transport
    cache: DocumentCache = field(default_factory=lambda: DocumentCache(None))
    base_url: str = BASE_URL

    def health(self) -> dict[str, Any]:
        criteria = SearchCriteria(
            case_year="2009",
            case_first="575",
            case_last="575",
            decision_year="2009",
            decision_first="1652",
            decision_last="1652",
            chamber="18. Hukuk Dairesi",
        )
        result = self.search(criteria, page=1, page_size=1)
        if not result["results"]:
            raise YargitayError("probe_missing", "The reference decision was not found.")
        row = result["results"][0]
        doc = self.get_document(row["id"], refresh=True, persist=False)
        identity = _decision_identity(doc["text"])
        if any(identity.get(k) != row[k] for k in ("daire", "esas_no", "karar_no")):
            raise YargitayError("probe_mismatch", "Decision text does not match search metadata.")
        return {
            "ok": True,
            "source": SOURCE,
            "client_version": VERSION,
            "status": "compatible",
            "official_base_url": self.base_url,
            "checked_at": _utc_now(),
            "document_id": row["id"],
            "response_schema_valid": True,
            "full_text_checked": True,
        }

    def search(self, criteria: SearchCriteria, *, page: int, page_size: int) -> dict[str, Any]:
        criteria.validate()
        _validate_pagination(page, page_size)
        request_data = criteria.api_fields()
        request_data.update({"pageSize": page_size, "pageNumber": page})
        response = self.transport.request_json("POST", SEARCH_PATH, payload={"data": request_data})
        inner = _require_mapping(response.get("data"), "data")
        rows = inner.get("emsalKararList")
        total = inner.get("total")
        if not isinstance(rows, list) or type(total) is not int or total < len(rows):
            raise YargitayError(
                "schema_changed",
                "The official search response no longer has the expected schema.",
                details={"expected": "data.emsalKararList[] and data.total"},
            )
        normalized = [_normalize_result(row, self.base_url) for row in rows]
        results = [row for row in normalized if criteria.matches(row)]
        return {
            "ok": True,
            "source": SOURCE,
            "official_base_url": self.base_url,
            "query": criteria.query,
            "filters": criteria.public_filters(),
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_scope": "before_local_filters",
            "scanned": len(rows),
            "returned": len(results),
            "has_more": page * page_size < total,
            "results": results,
        }

    def search_all(
        self,
        criteria: SearchCriteria,
        *,
        page_size: int,
        max_results: int,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> dict[str, Any]:
        if max_results < 1:
            raise YargitayError("invalid_arguments", "max_results must be at least 1.")
        if max_pages < 1:
            raise YargitayError("invalid_arguments", "max_pages must be at least 1.")
        _validate_pagination(1, page_size)
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        page = 1
        pages_fetched = 0
        scanned = 0
        total = 0

        stop_reason = "result_limit"
        while len(results) < max_results and page <= max_pages:
            batch = self.search(criteria, page=page, page_size=page_size)
            pages_fetched += 1
            scanned += batch["scanned"]
            total = batch["total"]
            rows = batch["results"]
            for position, row in enumerate(rows, 1):
                document_id = row["id"]
                if document_id not in seen:
                    seen.add(document_id)
                    results.append(row)
                    if len(results) >= max_results:
                        break
            if len(results) >= max_results and (batch["has_more"] or position < len(rows)):
                stop_reason = "result_limit"
                break
            if not batch["scanned"] or not batch["has_more"]:
                stop_reason = "no_results" if not total else "source_exhausted"
                break
            page += 1
        else:
            if page > max_pages:
                stop_reason = "page_limit"

        return {
            "ok": True,
            "source": SOURCE,
            "official_base_url": self.base_url,
            "query": criteria.query,
            "filters": criteria.public_filters(),
            "total": total,
            "returned": len(results),
            "scanned": scanned,
            "total_scope": "before_local_filters",
            "pages_fetched": pages_fetched,
            "max_results": max_results,
            "max_pages": max_pages,
            "truncated": scanned < total or stop_reason == "result_limit",
            "stop_reason": stop_reason,
            "results": results,
        }

    def get_document(
        self, document_id: str, *, refresh: bool = False, persist: bool = True
    ) -> dict[str, Any]:
        if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", document_id):
            raise YargitayError(
                "different_identifier",
                "Use chamber and E/K to resolve a Bedesten ID.",
                details={
                    "official_url": "https://karararama.yargitay.gov.tr/kararlar/" + document_id
                },
            )
        if not re.fullmatch(r"[0-9]+", document_id):
            raise YargitayError("invalid_arguments", "document_id must contain digits only.")
        if not refresh:
            cached = self.cache.get(document_id)
            if (
                cached is not None
                and cached.get("document_id") == document_id
                and cached.get("source") == SOURCE
                and cached.get("ok") is True
                and isinstance(cached.get("text"), str)
                and cached["text"].strip()
            ):
                result = dict(cached)
                result["cache"] = "hit"
                return result

        response = self.transport.request_json(
            "POST", DOCUMENT_PATH, payload={"data": {"documentId": document_id}}
        )
        data = _require_mapping(response.get("data"), "data")
        content = data.get("content")
        if data.get("mimeType") != "text/html" or not isinstance(content, str):
            raise YargitayError("schema_changed", "Expected a base64 HTML decision.")
        try:
            document_html = base64.b64decode("".join(content.split()), validate=True).decode(
                "utf-8-sig"
            )
        except (ValueError, binascii.Error) as exc:
            raise YargitayError("schema_changed", "Invalid decision encoding.") from exc
        parser = DecisionHtmlParser()
        parser.feed(document_html)
        text = parser.text()
        if not text:
            raise YargitayError(
                "document_not_found",
                "The official source returned no decision text for this document ID.",
                details={"document_id": document_id},
            )
        result: dict[str, Any] = {
            "cache_version": CACHE_VERSION,
            "ok": True,
            "source": SOURCE,
            "document_id": document_id,
            "source_method": "POST",
            "official_source_url": _document_url(self.base_url),
            "retrieved_at": _utc_now(),
            "official_source_retrieved": True,
            "text": text,
        }
        cache_written = persist and self.cache.put(document_id, result)
        result["cache"] = "miss" if cache_written else "disabled_or_write_failed"
        return result


def _citation_fields(number: str, prefix: str) -> dict[str, str]:
    pattern = r"([0-9]{4})/(?:[0-9]+-)?([0-9]+)" if prefix == "case" else r"([0-9]{4})/([0-9]+)"
    match = re.fullmatch(pattern, number)
    if not match or not int(match[1]) or len(match[2]) > 12 or int(match[2]) < 1:
        raise YargitayError("invalid_arguments", f"Invalid {prefix} number.")
    return {prefix + "_year": match[1], prefix + "_first": match[2], prefix + "_last": match[2]}


def _decision_identity(text: str) -> dict[str, str | None]:
    header = re.match(
        r"^\s*(?:Yargıtay\s+)?(?:\(Kapatılan\)\s*)?"
        r"(?P<daire>(?:\d+\.\s*(?:Ceza|Hukuk)\s+Dairesi|(?:Ceza|Hukuk)\s+Genel\s+Kurulu))"
        r"\s+(?P<esas_no>\d{4}/(?:\d+-)?\d+)\s+E\.\s*,?\s*"
        r"(?P<karar_no>\d{4}/\d+)\s+K\.",
        text[:350],
        re.I,
    )
    dissent = re.search(
        r"^[ \t\-:–]*(?:k[ \t]*a[ \t]*r[ \t]*ş[ \t]*ı[ \t]*o[ \t]*y"
        r"(?:[ \t]+(?:yazısı|gerekçesi|şerhi))?|muhalefet[ \t]+şerhi)[ \t\-:–.]*\r?$",
        text,
        re.I | re.M,
    )
    end = dissent.start() if dissent else len(text)
    closing = re.search(
        r"(?<!\d)(\d{1,2})[./](\d{1,2})[./](\d{4})\s+"
        r"(?:tarihinde|gününde|günü),?\s+[^.!?]{0,100}karar\s+verildi[.\s]*\Z",
        text[max(0, end - 400) : end],
        re.I,
    )
    day = None
    if closing:
        try:
            day = datetime.strptime(".".join(closing.groups()), "%d.%m.%Y").strftime("%d.%m.%Y")
        except ValueError:
            pass
    return {**(header.groupdict() if header else {}), "karar_tarihi": day}


def _number_candidate(value: str | None, requested: str) -> bool:
    if value == requested:
        return True
    return "-" in requested and value == re.sub(r"/\d+-", "/", requested)


def verify(client: YargitayClient, args: argparse.Namespace) -> dict[str, Any]:
    chamber = _chamber_name(args.chamber)
    if not chamber or (
        args.date is not None
        and (not _date_to_iso(args.date) or not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", args.date))
    ):
        raise YargitayError(
            "invalid_arguments", "Provide a chamber and a valid optional DD.MM.YYYY date."
        )
    if args.document_id is not None and not re.fullmatch(r"[0-9]+", args.document_id):
        raise YargitayError("invalid_arguments", "Use a numeric Bedesten document ID.")
    if args.quote is not None and not args.quote.strip():
        raise YargitayError("invalid_arguments", "Quote cannot be empty.")
    case = _citation_fields(args.esas, "case")
    decision = _citation_fields(args.karar, "decision")
    attempts = []
    warnings: list[str] = []
    result: dict[str, Any] = {
        "source": SOURCE,
        "client_version": VERSION,
        "scope": "citation_and_literal_quote",
        "requested": {
            "daire": args.chamber,
            "esas_no": args.esas,
            "karar_no": args.karar,
            "karar_tarihi": args.date,
            "document_id": args.document_id,
        },
        "searches": attempts,
        "warnings": warnings,
        "full_text_checked": False,
    }

    def finish(status: str, **details: Any) -> dict[str, Any]:
        return {
            **result,
            **details,
            "checked_at": _utc_now(),
            "ok": status != "UNAVAILABLE",
            "status": status,
            "verified": status == "VERIFIED",
        }

    def lookup(label: str, **filters: str) -> list[dict[str, Any]]:
        batch = client.search(SearchCriteria(**filters), page=1, page_size=MAX_PAGE_SIZE)
        attempts.append(
            {
                "step": label,
                "total": batch["total"],
                "scanned": batch["scanned"],
                "incomplete": batch["scanned"] < batch["total"],
            }
        )
        if batch["total"] and (
            not batch["results"]
            or any(
                not r["daire"] or not r["esas_no"] or not r["karar_no"] for r in batch["results"]
            )
        ):
            raise YargitayError(
                "inconsistent_search", "No usable records for the supplied filters."
            )
        return batch["results"]

    try:
        rows = lookup("exact", chamber=chamber, **case, **decision)
        if not rows:
            rows = lookup("without_chamber", **case, **decision)
        if not rows:
            by_case = lookup("case_only", **case)
            by_decision = lookup("decision_only", **decision)
            left = [
                r
                for r in by_case
                if _chamber_name(r["daire"] or "") == chamber
                and _number_candidate(r["esas_no"], args.esas)
            ]
            right = [
                r
                for r in by_decision
                if _chamber_name(r["daire"] or "") == chamber and r["karar_no"] == args.karar
            ]
            overlap = {r["id"] for r in left} & {r["id"] for r in right}
            status = (
                "AMBIGUOUS"
                if overlap
                or any(a["incomplete"] for a in attempts)
                or any(r["karar_no"] == args.karar for r in left)
                or any(_number_candidate(r["esas_no"], args.esas) for r in right)
                else "NOT_FOUND"
            )
            return finish(
                status,
                possible_mixed_citation=bool(status == "NOT_FOUND" and left and right),
                partial_matches={"case_only": left, "decision_only": right},
            )
        result["candidates"] = rows
        if any(a["incomplete"] for a in attempts):
            return finish("AMBIGUOUS", reason="incomplete_search")
        exact = [
            r
            for r in rows
            if _chamber_name(r["daire"] or "") == chamber
            and (
                _number_candidate(r["esas_no"], args.esas)
                or _number_candidate(args.esas, r["esas_no"])
            )
            and r["karar_no"] == args.karar
        ]
        if not exact:
            return finish("AMBIGUOUS", reason="no_exact_match")
        ids = list(dict.fromkeys(r["id"] for r in exact))
        if len(ids) > 1 and args.document_id:
            if args.document_id not in ids:
                return finish(
                    "MISMATCH", checks={"document_id": False}, reason="unknown_document_id"
                )
            exact = [r for r in exact if r["id"] == args.document_id]
            ids = [args.document_id]
            warnings.append("SELECTED_BY_ID")
        if len(ids) > MAX_VERIFY_DOCUMENTS:
            return finish("AMBIGUOUS", reason="document_limit")
        row = exact[0]
        doc = client.get_document(row["id"], refresh=True, persist=False)
        if len(ids) > 1:
            for other_id in ids[1:]:
                other = client.get_document(other_id, refresh=True, persist=False)
                if other["text"] != doc["text"]:
                    return finish("AMBIGUOUS", reason="different_texts")
            result["identical_document_ids"] = ids
            warnings.append("IDENTICAL_DOCUMENTS")
        if len({r["karar_tarihi"] for r in exact}) > 1:
            warnings.append("CONFLICTING_DATES")
    except YargitayError as exc:
        if exc.code == "invalid_arguments":
            raise
        return finish("UNAVAILABLE", error=exc.as_dict())

    text = doc["text"]
    identity = _decision_identity(text)
    result.update(
        document_id=row["id"],
        full_text_checked=True,
        header=identity,
        official_source_url=doc["official_source_url"],
        source_method="POST",
    )
    if args.include_text:
        result["text"] = text
    checks: dict[str, bool | None] = {
        "document_id": doc["document_id"] == row["id"] and args.document_id in (None, row["id"]),
        "chamber": _chamber_name(identity["daire"]) == chamber if identity.get("daire") else None,
        "esas": identity["esas_no"] == args.esas if "esas_no" in identity else None,
        "karar": identity["karar_no"] == args.karar if "karar_no" in identity else None,
        "date": identity["karar_tarihi"] == row["karar_tarihi"]
        if identity["karar_tarihi"] and row["karar_tarihi_iso"]
        else None,
    }
    if args.date:
        checks["requested_date"] = (
            args.date == row["karar_tarihi"] if row["karar_tarihi_iso"] else None
        )
    if not identity.get("esas_no"):
        warnings.append("HEADER_NOT_PARSED")
    elif (checks["esas"] is False and _number_candidate(args.esas, identity["esas_no"])) or (
        checks["esas"] is True
        and any(
            r["esas_no"] != args.esas and _number_candidate(args.esas, r["esas_no"]) for r in exact
        )
    ):
        checks["esas"] = None
        warnings.append("COMPOSITE_ESAS")
    if not identity["karar_tarihi"]:
        warnings.append("DATE_NOT_PARSED")
    if not row["karar_tarihi_iso"]:
        warnings.append("METADATA_DATE_MISSING")
    if "CONFLICTING_DATES" in warnings:
        checks["date"] = None
        if args.date:
            checks["requested_date"] = None
    result["checks"] = checks
    mismatch = False in checks.values()
    review = None in checks.values()
    if args.quote:
        quote = " ".join(args.quote.split())
        normalized = " ".join(text.split())
        start = normalized.find(quote)
        checks["quote"] = start >= 0
        if start < 0:
            warnings.append("QUOTE_NOT_FOUND")
        else:
            result["quote_context"] = normalized[max(0, start - 100) : start + len(quote) + 100]
    if mismatch:
        return finish("MISMATCH")
    if review:
        return finish("NEEDS_REVIEW")
    if checks.get("quote") is False:
        return finish("QUOTE_NOT_FOUND")
    return finish("VERIFIED")


def _normalize_result(row: Any, base_url: str) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise YargitayError("schema_changed", "A search result is not an object.")
    if _require_mapping(row.get("itemType"), "itemType").get("name") != "YARGITAYKARARI":
        raise YargitayError("schema_changed", "Unexpected court type.")
    document_id = str(row.get("documentId", "")).strip()
    if not re.fullmatch(r"[0-9]+", document_id):
        raise YargitayError("schema_changed", "A search result has no document ID.")
    raw_date = _optional_string(row.get("kararTarihiStr"))
    return {
        "id": document_id,
        "daire": _optional_string(row.get("birimAdi")),
        "esas_no": _optional_string(row.get("esasNo")),
        "karar_no": _optional_string(row.get("kararNo")),
        "karar_tarihi": raw_date,
        "karar_tarihi_iso": _date_to_iso(raw_date),
        "source_method": "POST",
        "official_source_url": _document_url(base_url),
    }


def _optional_string(value: Any) -> str | None:
    return None if value is None else str(value).strip() or None


def _date_to_iso(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None


def _document_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}{DOCUMENT_PATH}"


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise YargitayError(
            "schema_changed", f"The official response field {name!r} is not an object."
        )
    return value


def _validate_pagination(page: int, page_size: int) -> None:
    if page < 1:
        raise YargitayError("invalid_arguments", "page must be at least 1.")
    if not 1 <= page_size <= MAX_PAGE_SIZE:
        raise YargitayError(
            "invalid_arguments", f"page_size must be between 1 and {MAX_PAGE_SIZE}."
        )


def _validate_number_range(name: str, year: str, first: str, last: str) -> None:
    values = (year, first, last)
    if any(values) and not all(values):
        raise YargitayError(
            "invalid_arguments",
            f"{name} filtering requires year, first, and last together.",
        )
    if first and last and int(first) > int(last):
        raise YargitayError(
            "invalid_arguments", f"{name}_first cannot be greater than {name}_last."
        )


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _safe_excerpt(raw: bytes, limit: int = 500) -> str:
    return raw[:limit].decode("utf-8", "replace").replace("\x00", "")


def _official_error_from_response(
    response: Mapping[str, Any],
) -> YargitayError | None:
    """Translate the website's JSON error envelope before schema validation."""
    metadata = response.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    official_type = _metadata_text(metadata.get("FMTY"))
    if official_type.casefold() not in {"error", "fail", "failure"}:
        return None

    official_code = _metadata_text(metadata.get("FMC"))
    official_message = _metadata_text(metadata.get("FMTE")) or _metadata_text(metadata.get("FMU"))
    searchable = f"{official_code} {official_message}".casefold()
    details = {
        key: value
        for key, value in {
            "official_type": official_type,
            "official_code": official_code,
            "official_message": official_message[:500],
        }.items()
        if value
    }

    if _contains_any(
        searchable,
        (
            "rate limit",
            "rate_limit",
            "too many",
            "429",
            "erişim sınırı",
            "erisim siniri",
            "çok fazla istek",
            "cok fazla istek",
            "access denied",
            "forbidden",
            "captcha",
            "waf",
        ),
    ):
        return YargitayError(
            "rate_limited",
            "The official Ministry of Justice Bedesten service applied an access limit.",
            retryable=True,
            details=details,
        )

    if _contains_any(
        searchable,
        ("not found", "not_found", "bulunamadı", "bulunamadi"),
    ):
        return YargitayError(
            "document_not_found",
            "The official source did not find the requested document.",
            details=details,
        )

    if _contains_any(
        searchable,
        (
            "deserialize",
            "not a valid",
            "validation",
            "invalid argument",
            "illegal argument",
            "geçersiz",
            "gecersiz",
            "zorunlu",
            "required",
        ),
    ):
        return YargitayError(
            "official_error",
            "The official website rejected the request data.",
            details=details,
        )

    return YargitayError(
        "upstream_error",
        "The official Ministry of Justice Bedesten service returned a temporary error envelope.",
        retryable=True,
        details=details,
    )


def _metadata_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _contains_any(value: str, patterns: Sequence[str]) -> bool:
    return any(pattern in value for pattern in patterns)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def default_cache_dir() -> Path:
    override = os.environ.get("YARGITAY_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "yargitay-research"
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg) / "yargitay-research"
    return Path.home() / ".cache" / "yargitay-research"


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        description="Search and retrieve decisions from the official Ministry of Justice Bedesten service."
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--min-interval", type=float, default=DEFAULT_MIN_INTERVAL)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--retry-base", type=float, default=5.0)
    parser.add_argument("--cache-dir", type=Path, default=default_cache_dir())
    parser.add_argument("--no-cache", action="store_true")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("health", help="Check endpoint reachability and schema compatibility.")

    search = subparsers.add_parser("search", help="Fetch one search result page.")
    _add_search_arguments(search)
    search.add_argument("--page", type=int, default=1)
    search.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)

    search_all = subparsers.add_parser("search-all", help="Fetch bounded, deduplicated pages.")
    _add_search_arguments(search_all)
    search_all.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    search_all.add_argument("--max-results", type=int, default=DEFAULT_MAX_RESULTS)
    search_all.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)

    check = subparsers.add_parser(
        "verify", help="Check a citation against fresh Bedesten full text."
    )
    check.add_argument("--chamber", required=True)
    check.add_argument("--esas", required=True, help="YYYY/N or YYYY/N-N")
    check.add_argument("--karar", required=True, help="YYYY/N")
    check.add_argument("--date", help="DD.MM.YYYY")
    check.add_argument("--document-id", help="Expected numeric Bedesten ID")
    check.add_argument("--quote", help="Literal passage checked locally, ignoring whitespace runs")
    check.add_argument(
        "--include-text", action="store_true", help="Include full text for legal review"
    )

    get = subparsers.add_parser("get", help="Retrieve an official decision full text.")
    get.add_argument("document_id")
    get.add_argument("--refresh", action="store_true")
    return parser


def _add_search_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--query", default="")
    parser.add_argument("--chamber", default="")
    parser.add_argument("--case-year", default="")
    parser.add_argument("--case-first", default="")
    parser.add_argument("--case-last", default="")
    parser.add_argument("--decision-year", default="")
    parser.add_argument("--decision-first", default="")
    parser.add_argument("--decision-last", default="")
    parser.add_argument("--date-from", default="")
    parser.add_argument("--date-to", default="")


def _criteria_from_args(args: argparse.Namespace) -> SearchCriteria:
    return SearchCriteria(
        query=args.query,
        chamber=args.chamber,
        case_year=args.case_year,
        case_first=args.case_first,
        case_last=args.case_last,
        decision_year=args.decision_year,
        decision_first=args.decision_first,
        decision_last=args.decision_last,
        date_from=args.date_from,
        date_to=args.date_to,
    )


def run(args: argparse.Namespace) -> dict[str, Any]:
    if args.timeout <= 0 or args.min_interval < 0 or args.max_retries < 0 or args.retry_base < 0:
        raise YargitayError(
            "invalid_arguments",
            "timeout must be positive; intervals, retry counts, and retry base cannot be negative.",
        )
    config = ClientConfig(
        timeout=args.timeout,
        min_interval=args.min_interval,
        max_retries=args.max_retries,
        retry_base=args.retry_base,
        rate_limit_path=args.cache_dir / RATE_LIMIT_STATE_FILENAME,
    )
    cache = DocumentCache(None if args.no_cache else args.cache_dir)
    client = YargitayClient(UrlLibTransport(config), cache, config.base_url)
    if args.command == "verify":
        return verify(client, args)
    if args.command == "health":
        return client.health()
    if args.command == "search":
        return client.search(_criteria_from_args(args), page=args.page, page_size=args.page_size)
    if args.command == "search-all":
        return client.search_all(
            _criteria_from_args(args),
            page_size=args.page_size,
            max_results=args.max_results,
            max_pages=args.max_pages,
        )
    if args.command == "get":
        return client.get_document(args.document_id, refresh=args.refresh)
    raise AssertionError(f"unknown command: {args.command}")


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    try:
        args = build_parser().parse_args(argv)
        result = run(args)
        json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 2 if not result["ok"] else 0
    except YargitayError as exc:
        json.dump({"ok": False, "error": exc.as_dict()}, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 2
    except KeyboardInterrupt:
        json.dump(
            {
                "ok": False,
                "error": {
                    "code": "interrupted",
                    "message": "Interrupted by user.",
                    "retryable": True,
                },
            },
            sys.stdout,
            ensure_ascii=False,
            indent=2,
        )
        sys.stdout.write("\n")
        return 130


def _configure_stdio() -> None:
    """Keep JSON and diagnostics UTF-8 on Windows and redirected consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="strict")


if __name__ == "__main__":
    raise SystemExit(main())
