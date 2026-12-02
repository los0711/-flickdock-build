"""Asynchronous image capture and webpage metadata for native URL items.

The original URL lives in ContentRepository throughout resolution. This module
never creates text documents, opens external apps, runs HTML/JavaScript, ignores
TLS errors, or changes shelf references. The owner applies a returned image
path/metadata only while the original reference is still retained.
"""
from __future__ import annotations

import base64
from concurrent.futures import Future
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
import logging
import queue
import re
import sys
import threading
import weakref
from typing import Callable
from urllib.parse import unquote, unquote_to_bytes, urlsplit
from uuid import uuid4
import xml.etree.ElementTree as ET

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QObject, QSize, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QImageReader
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest, QSslSocket
from PySide6.QtSvg import QSvgRenderer

from download_writer import _DiskPool

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
TIMEOUT_MS = 15_000
MAX_REDIRECTS = 5
PREVIEW_WORKERS = 2
QUEUE_RETRY_MS = 50
_preview_pool = _DiskPool(PREVIEW_WORKERS, "FlickDock link preview")
LOG = logging.getLogger(__name__)


def _web_url(value: str, base: str = "", *, allow_data: bool = True) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or (not value.isprintable() and re.search(r"[\x00-\x1f]", value)):
        return None
    if allow_data and value[:11].lower() == "data:image/":
        return value
    url = QUrl(value)
    if base and url.isRelative():
        url = QUrl(base).resolved(url)
    if (url.isValid() and url.scheme().lower() in ("http", "https")
            and url.host() and not url.userInfo()):
        return url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
    return None


def _redirect_url(current: str, target: QUrl) -> str | None:
    resolved = _web_url(QUrl(current).resolved(target).toString(), allow_data=False)
    if resolved and not (QUrl(current).scheme().lower() == "https"
                         and QUrl(resolved).scheme().lower() == "http"):
        return resolved
    return None


class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.images = []
        self.links = []
        self.base = ""
        self.title_parts = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        values = {str(key).lower(): value or "" for key, value in attrs}
        tag = tag.lower()
        if tag == "meta":
            key = (values.get("property") or values.get("name") or "").lower()
            if key and values.get("content") and key not in self.meta:
                self.meta[key] = values["content"].strip()
        elif tag == "img" and values.get("src"):
            self.images.append(values["src"])
        elif tag == "a" and values.get("href"):
            self.links.append(values["href"])
        elif tag == "base" and not self.base:
            self.base = values.get("href", "")
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, text):
        if self._in_title:
            self.title_parts.append(text)

    @property
    def title(self):
        return " ".join(" ".join(self.title_parts).split())


def candidates(mime) -> list[str]:
    """Extract image/link drag URLs without converting ordinary text to URLs.

    An HTML image's actual source precedes its surrounding webpage URL. Local
    file references and raw QImage data remain ContentRepository's job.
    """
    if mime is None:
        return []
    if mime.hasImage():
        return []
    urls = [_web_url(url.toString()) for url in mime.urls() if not url.isLocalFile()]
    urls = [value for value in urls if value]
    html = mime.html() if mime.hasHtml() else ""
    parsed = _PageParser()
    if html:
        try:
            parsed.feed(html[:2 * 1024 * 1024])
        except (ValueError, AssertionError):
            pass
    source = re.search(r"(?im)^SourceURL:\s*(https?://[^\r\n]+)", html)
    base = _web_url(parsed.base, urls[0] if urls else "", allow_data=False)
    base = base or (source.group(1) if source else (urls[0] if urls else ""))
    image_urls = [_web_url(value, base) for value in parsed.images]
    values = [value for value in image_urls if value]
    if not values:
        values = urls
    if not values and mime.hasText():
        text = mime.text().strip()
        value = _web_url(text) if not re.search(r"\s", text) else None
        if value:
            values = [value]
    if not values:
        values = [value for raw in parsed.links if (value := _web_url(raw, base))]
    return list(dict.fromkeys(values))


def _decode_html(body: bytes, content_type: str) -> str:
    charset = re.search(r"charset\s*=\s*[\"']?([\w.-]+)", content_type, re.I)
    if charset is None:
        charset = re.search(br"charset\s*=\s*[\"']?([\w.-]+)", body[:2048], re.I)
    encoding = charset.group(1) if charset else "utf-8"
    if isinstance(encoding, bytes):
        encoding = encoding.decode("ascii", errors="ignore")
    try:
        return body[:2 * 1024 * 1024].decode(encoding, errors="replace")
    except LookupError:
        return body[:2 * 1024 * 1024].decode("utf-8", errors="replace")


def _external_css(value: str) -> bool:
    if re.search(r"@import|javascript:|expression\(", value, re.I):
        return True
    return any(not match.group(1).strip().strip("'\"").startswith("#")
               for match in re.finditer(r"url\(([^)]*)\)", value, re.I))


def _image_bytes(body: bytes, content_type: str) -> tuple[bytes, str] | None:
    """Validate real image data; SVG keeps vectors with external actions stripped."""
    prefix = body.lstrip()[:512].lower()
    svg_hint = "image/svg" in content_type or b"<svg" in prefix
    if svg_hint:
        if re.search(br"<!\s*(?:doctype|entity)\b", body, re.I):
            raise ValueError("SVG 包含不支持的外部实体")
        try:
            root = ET.fromstring(body)
        except ET.ParseError as ex:
            raise ValueError("SVG 图片内容不完整") from ex
        if root.tag.rsplit("}", 1)[-1].lower() != "svg":
            raise ValueError("返回内容不是 SVG 图片")
        for parent in list(root.iter()):
            for child in list(parent):
                if child.tag.rsplit("}", 1)[-1].lower() in (
                    "script", "foreignobject", "animate", "animatetransform", "animatemotion", "set"):
                    parent.remove(child)
            for key, value in list(parent.attrib.items()):
                local = key.rsplit("}", 1)[-1].lower()
                if local.startswith("on") or local == "base":
                    del parent.attrib[key]
                elif local in ("href", "src") and not value.strip().startswith("#"):
                    # External resources, including local files, never get a
                    # chance to load during an in-app SVG preview.
                    del parent.attrib[key]
                elif _external_css(value):
                    del parent.attrib[key]
            if parent.tag.rsplit("}", 1)[-1].lower() == "style" and parent.text:
                if _external_css(parent.text):
                    parent.text = ""
        safe = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        renderer = QSvgRenderer(QByteArray(safe))
        if not renderer.isValid():
            raise ValueError("SVG 无法预览")
        size = renderer.defaultSize()
        if size.width() <= 0 or size.height() <= 0 or size.width() * size.height() > MAX_IMAGE_PIXELS:
            raise ValueError("SVG 图片尺寸过大或无效")
        return safe, ".svg"

    signature = (body.startswith(b"\x89PNG\r\n\x1a\n") or body.startswith(b"\xff\xd8\xff")
                 or body.startswith((b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*"))
                 or (body.startswith(b"RIFF") and body[8:12] == b"WEBP"))
    if not signature and not content_type.startswith("image/"):
        return None
    buffer = QBuffer()
    buffer.setData(QByteArray(body))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    reader.setDecideFormatFromContent(True)
    if not reader.canRead():
        raise ValueError("图片格式无法识别")
    image_format = bytes(reader.format()).decode("ascii", errors="ignore").lower()
    size = reader.size()
    if size.width() <= 0 or size.height() <= 0 or size.width() * size.height() > MAX_IMAGE_PIXELS:
        raise ValueError("图片尺寸过大或无效")
    reader.setScaledSize(size.scaled(QSize(768, 768), Qt.AspectRatioMode.KeepAspectRatio))
    if reader.read().isNull():
        raise ValueError("图片内容不完整")
    extension = {"jpeg": ".jpg", "jpg": ".jpg", "png": ".png", "gif": ".gif",
                 "webp": ".webp", "bmp": ".bmp", "tiff": ".tiff", "ico": ".ico"}.get(image_format)
    if not extension:
        raise ValueError("暂不支持此图片格式")
    return body, extension


@dataclass
class _Job:
    ref: str
    source: str
    timer: QTimer
    reply: QNetworkReply | None = None
    body: bytearray = field(default_factory=bytearray)
    total: int = 0
    redirects: int = 0
    phase: str = "primary"
    result: dict = field(default_factory=dict)
    cancelled: threading.Event = field(default_factory=threading.Event)
    future: Future | None = None
    final_url: str = ""
    unpublished_path: Path | None = None


class _PreparedSignal(QObject):
    done = Signal(str, object, object, object)


class _StagedImage:
    """One worker-owned partial, transferred to the GUI for the final rename."""
    def __init__(self, path, partial):
        self.path, self.partial = path, partial
        # A queued completion can be destroyed with its QObject before delivery.
        self.discard = weakref.finalize(self, partial.unlink, missing_ok=True)

    def publish(self):
        self.partial.replace(self.path)
        self.discard.detach()
        return self.path


def _stage_image(directory, data, extension, source):
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    stem = unquote(Path(urlsplit(source).path).stem) if source[:5].lower() != "data:" else "网页图片"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .")[:70] or "网页图片"
    if stem.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        stem = "图片_" + stem
    path = directory / f"{stem}-{uuid4().hex[:10]}{extension}"
    partial = path.with_suffix(path.suffix + ".part")
    stream = partial.open("xb")
    staged = _StagedImage(path, partial)
    try:
        with stream:
            stream.write(data)
    except BaseException:
        staged.discard()
        raise
    return staged


def _data_body(url, limit, consumed):
    encoding_factor = 4 / 3 if ";base64," in url[:200].lower() else 3
    if len(url) > int(limit * encoding_factor) + 4096:
        raise ValueError("图片超过 20 MB 下载限制，已保留原内容")
    header, encoded = url.split(",", 1)
    media_type = header[5:].split(";", 1)[0].lower()
    if not media_type.startswith("image/"):
        raise ValueError("不支持的数据图片")
    if not url.isprintable() and re.search(r"[\x00-\x1f]", url):
        raise ValueError("链接格式不支持，已保留原内容")
    raw = unquote_to_bytes(encoded)
    if ";base64" in header.lower():
        raw = base64.b64decode(raw.translate(None, b" \t\r\n\v\f"), validate=True)
    if len(raw) + consumed > limit:
        raise ValueError("图片超过 20 MB 下载限制")
    return raw, media_type


def _prepare_body(directory, body, content_type, source, final_url, cover, cancel):
    """Parse on the worker. A result is either a staged image or page metadata and its cover."""
    if cancel.is_set():
        return None
    image = _image_bytes(body, content_type)
    if image and not cancel.is_set():
        return _stage_image(directory, image[0], image[1], final_url)
    if cancel.is_set():
        return None
    if cover:
        raise ValueError("网页封面无法预览")
    prefix = body.lstrip()[:1024].lower()
    if not ("text/html" in content_type or "application/xhtml" in content_type
            or any(marker in prefix for marker in (b"<!doctype html", b"<html", b"<head", b"<meta"))):
        raise ValueError("此链接没有可预览的图片或网页，已保留原链接")
    page = _PageParser()
    page.feed(_decode_html(body, content_type))
    title = page.meta.get("og:title") or page.meta.get("twitter:title") or page.title
    description = page.meta.get("og:description") or page.meta.get("description") or page.meta.get("twitter:description") or ""
    host = QUrl(final_url).host()
    result = {"kind": "link", "title": (title or host or "网页链接")[:500],
              "description": description[:2000], "source_url": source,
              "final_url": final_url, "site_name": page.meta.get("og:site_name", host)[:300],
              "error": ""}
    cover_url = page.meta.get("og:image") or page.meta.get("twitter:image") or page.meta.get("twitter:image:src")
    return result, _web_url(cover_url, final_url) if cover_url else None


class ContentResolver(QObject):
    resolved = Signal(str, dict)
    candidates = staticmethod(candidates)

    def __init__(self, repository, capture_dir_callable: Callable[[], Path],
                 is_retained: Callable[[str], bool], on_ready: Callable | None = None,
                 on_changed: Callable | None = None, parent=None, *,
                 timeout_ms: int = TIMEOUT_MS, max_download_bytes: int = MAX_DOWNLOAD_BYTES,
                 max_redirects: int = MAX_REDIRECTS):
        super().__init__(parent)
        self.repository = repository
        self.capture_dir_callable = capture_dir_callable
        self.is_retained = is_retained
        self.on_ready, self.on_changed = on_ready, on_changed
        self.timeout_ms = max(20, int(timeout_ms))
        self.max_download_bytes = max(1, min(MAX_DOWNLOAD_BYTES, int(max_download_bytes)))
        self.max_redirects = max(0, min(MAX_REDIRECTS, int(max_redirects)))
        if sys.platform == "win32" and "schannel" in QSslSocket.availableBackends():
            QSslSocket.setActiveBackend("schannel")
        self.network = QNetworkAccessManager(self)
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        # Admission precedes network reads: only these jobs may own response bodies.
        # A cancelled running worker keeps its slot until it releases its bytes.
        self._active_tokens = set()
        self._queued = {}
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.timeout.connect(self._start_queued)
        self._waiting = {}
        # Unparented sender stays alive through a running worker. Qt disconnects
        # the bound receiving slot automatically when the resolver is destroyed.
        self._prepared = _PreparedSignal()
        self._prepared.done.connect(self._accept_body, Qt.QueuedConnection)
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.timeout.connect(self._submit_waiting)
        if parent is not None:
            parent.destroyed.connect(self.close)

    @property
    def pending_refs(self):
        return frozenset(self._jobs)

    def _retained(self, ref):
        try:
            return not self._closed and bool(self.is_retained(ref))
        except (RuntimeError, KeyError):
            return False

    def resolve(self, ref: str, url: str) -> bool:
        self.cancel(ref)
        if not self._retained(ref):
            return False
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        job = _Job(ref, str(url), timer)
        self._jobs[ref] = job
        timer.timeout.connect(lambda: self._error(job, "下载超时，已保留原链接"))
        timer.start(self.timeout_ms)
        if self.on_changed:
            self.on_changed(ref)
        # Even data URIs and invalid URLs complete asynchronously, after the
        # owner has finished inserting its native URL placeholder.
        if self._jobs.get(ref) is job:
            self._queued[ref] = job
            self._schedule_start()
        return True

    def _schedule_start(self):
        if self._queued and len(self._active_tokens) < PREVIEW_WORKERS and not self._start_timer.isActive():
            self._start_timer.start(0)

    def _start_queued(self):
        while self._queued and len(self._active_tokens) < PREVIEW_WORKERS:
            ref = next(iter(self._queued))
            job = self._queued.pop(ref)
            self._active_tokens.add(job.cancelled)
            self._start(job, job.source)

    def _release_slot(self, token):
        self._active_tokens.discard(token)
        self._schedule_start()

    def _live(self, job):
        if self._jobs.get(job.ref) is not job:
            return False
        if not self._retained(job.ref):
            if self._jobs.get(job.ref) is job:
                self.cancel(job.ref)
            return False
        return self._jobs.get(job.ref) is job

    def _start(self, job, value):
        if not self._live(job):
            return
        value = value.strip()
        if value[:11].lower() == "data:image/":
            self._process_body(job, None, "", value)
            return
        url = _web_url(value, allow_data=False)
        if url:
            self._request(job, QUrl(url))
        else:
            self._error(job, "链接格式不支持，已保留原内容")

    def _request(self, job, url):
        if not self._live(job):
            return
        request = QNetworkRequest(url)
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setMaximumRedirectsAllowed(self.max_redirects)
        request.setTransferTimeout(self.timeout_ms)
        request.setRawHeader(b"User-Agent", b"FlickDock/1.6 LinkPreview")
        request.setRawHeader(b"Accept", b"image/*,text/html;q=0.9,*/*;q=0.1")
        job.body.clear()
        reply = self.network.get(request)
        reply.setReadBufferSize(128 * 1024)
        job.reply = reply
        reply.metaDataChanged.connect(lambda: self._metadata(job, reply))
        reply.readyRead.connect(lambda: self._drain(job, reply))
        reply.finished.connect(lambda: self._finished(job, reply))

    def _metadata(self, job, reply):
        if not self._live(job) or job.reply is not reply:
            return
        length = reply.header(QNetworkRequest.KnownHeaders.ContentLengthHeader)
        try:
            if length is not None and int(length) + job.total - len(job.body) > self.max_download_bytes:
                self._error(job, "内容超过 20 MB 下载限制，已保留原链接")
        except (TypeError, ValueError):
            pass

    def _drain(self, job, reply):
        if not self._live(job) or job.reply is not reply:
            return
        while reply.bytesAvailable() > 0:
            chunk = bytes(reply.read(min(65536, self.max_download_bytes - job.total + 1)))
            if not chunk:
                break
            job.total += len(chunk)
            if job.total > self.max_download_bytes:
                self._error(job, "内容超过 20 MB 下载限制，已保留原链接")
                return
            job.body.extend(chunk)

    def _finished(self, job, reply):
        if not self._live(job) or job.reply is not reply:
            return
        self._drain(job, reply)
        if not self._live(job) or job.reply is not reply:
            return
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        target = reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute)
        final_url = reply.url().toString()
        content_type = bytes(reply.rawHeader("Content-Type")).decode("ascii", errors="ignore").lower()
        error = reply.error()
        body, job.body = job.body, bytearray()
        job.reply = None
        reply.deleteLater()
        if target is not None and not QUrl(target).isEmpty() and status in (301, 302, 303, 307, 308):
            redirected = _redirect_url(final_url, QUrl(target))
            if not redirected or job.redirects >= self.max_redirects:
                self._error(job, "链接重定向过多或不支持，已保留原链接")
                return
            job.redirects += 1
            self._request(job, QUrl(redirected))
            return
        if error != QNetworkReply.NetworkError.NoError or (status is not None and int(status) >= 400):
            self._error(job, f"链接暂时无法下载{f'（HTTP {status}）' if status else ''}，已保留原链接")
            return
        self._process_body(job, body, content_type, final_url)

    def _process_body(self, job, body, content_type, final_url):
        try:
            directory = Path(self.capture_dir_callable())
        except (OSError, ValueError) as error:
            self._error(job, str(error))
            return
        if not self._live(job):
            return
        ref, token, signal = job.ref, job.cancelled, self._prepared
        source, cover = job.source, job.phase == "cover"
        limit, consumed = self.max_download_bytes, job.total
        job.final_url = final_url

        def prepare():
            result, extra_bytes, problem = None, 0, None
            try:
                if not token.is_set():
                    if body is None:
                        payload, media_type = _data_body(final_url, limit, consumed)
                        extra_bytes = len(payload)
                    else:
                        payload, media_type = bytes(body), content_type
                    result = _prepare_body(directory, payload, media_type, source, final_url, cover, token)
            except (OSError, ValueError) as error:
                problem = str(error) or "内容暂时无法预览，已保留原链接"
            except Exception:
                LOG.exception("Content preview worker failed")
                problem = "内容暂时无法预览，已保留原链接"
            if token.is_set() and isinstance(result, _StagedImage):
                result.discard()
                result = None
            signal.done.emit(ref, token, (result, extra_bytes), problem)

        self._waiting[ref] = prepare
        self._submit_waiting()

    def _submit_waiting(self):
        while self._waiting:
            ref = next(iter(self._waiting))
            try:
                self._jobs[ref].future = _preview_pool.submit(self._waiting[ref])
            except queue.Full:
                if not self._retry.isActive():
                    self._retry.start(QUEUE_RETRY_MS)
                return
            del self._waiting[ref]
        self._retry.stop()

    @Slot(str, object, object, object)
    def _accept_body(self, ref, token, payload, error):
        result, extra_bytes = payload
        job = self._jobs.get(ref)
        if job is not None and job.cancelled is token:
            job.future = None
        if job is None or job.cancelled is not token or not self._live(job):
            if isinstance(result, _StagedImage):
                result.discard()
            self._release_slot(token)
            return
        job.total += extra_bytes
        if error is not None:
            self._error(job, error)
        elif isinstance(result, _StagedImage):
            try:
                path = result.publish()
                job.unpublished_path = path
            except OSError as problem:
                result.discard()
                self._error(job, str(problem))
                return
            if job.phase == "cover":
                job.result["preview_image"] = str(path)
                self._finish(job, job.result)
            else:
                self._finish(job, {"kind": "image", "path": str(path), "title": path.name,
                                   "source_url": job.source, "final_url": job.final_url, "error": ""})
        else:
            job.result, cover_url = result
            if cover_url:
                job.phase, job.redirects = "cover", 0
                self._start(job, cover_url)
            else:
                self._finish(job, job.result)

    def _error(self, job, message):
        if not self._live(job):
            return
        if job.phase == "cover":
            result = dict(job.result)
        else:
            host = "" if job.source.strip()[:5].lower() == "data:" else QUrl(job.source).host()
            result = {"kind": "link", "title": host or "网页链接", "source_url": job.source}
        result["error"] = message
        self._finish(job, result)

    def _finish(self, job, result):
        if not self._live(job):
            return
        self._jobs.pop(job.ref, None)
        job.unpublished_path = None
        self._dispose(job)
        self.resolved.emit(job.ref, dict(result))
        if self.on_ready:
            self.on_ready(job.ref, dict(result))
        if self.on_changed:
            self.on_changed(job.ref)

    def _dispose(self, job):
        job.cancelled.set()
        self._queued.pop(job.ref, None)
        self._waiting.pop(job.ref, None)
        if job.future is None:
            self._release_slot(job.cancelled)
        if not self._waiting:
            self._retry.stop()
        job.timer.stop()
        job.timer.deleteLater()
        if job.reply is not None:
            reply, job.reply = job.reply, None
            if reply.isRunning():
                reply.abort()
            reply.deleteLater()
        job.body.clear()

    def cancel(self, ref):
        job = self._jobs.pop(ref, None)
        if job is None:
            return False
        self._dispose(job)
        if job.unpublished_path is not None:
            job.unpublished_path.unlink(missing_ok=True)
        return True

    def cancel_all(self):
        for ref in list(self._jobs):
            self.cancel(ref)

    def close(self):
        self._closed = True
        self.cancel_all()
        self._start_timer.stop()
