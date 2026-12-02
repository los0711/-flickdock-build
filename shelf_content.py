"""Native shelf content, optionally with an owned TXT backing for pasted text.

File references remain paths. Text references are opaque IDs backed by the
state's JSON mapping. A native text-only drag exposes only text/plain, so an
input field receives characters rather than a .txt file attachment.
"""
from __future__ import annotations

import os
import re
import math
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QMimeData, QUrl
from PySide6.QtGui import QImage, QPixmap

from flickdock_icons import document_pixmap, file_pixmap

TEXT_PREFIX = "flickdock:text:"
_CAPTURED_TEXT_NAME = re.compile(r"^拖入的文字(?: \(\d+\))?\.txt$", re.IGNORECASE)
_TITLE_START = re.compile(r"\S")
_LINE_BREAK_CHARS = r"\n\r\v\f\x1c-\x1e\x85\u2028\u2029"
_LINE_BREAK = re.compile(f"[{_LINE_BREAK_CHARS}]")
_TITLE_TAIL = re.compile(rf"[\S{_LINE_BREAK_CHARS}]")
_TEXT_TITLE_LENGTH = 100


def _format_shelf_timestamp(stamp, compact=False):
    if isinstance(stamp,bool) or not isinstance(stamp,(int,float)) or stamp<=0:
        return None
    try:
        if not math.isfinite(stamp):return None
        return datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M:%S' if compact else '%Y-%m-%d %H:%M:%S')
    except (OSError,OverflowError,ValueError):return None


def shelf_added_time(content, ref, *, compact=False):
    """Return the recorded intake/sync time, without inferring file dates."""
    stamp=getattr(content,'metadata',{}).get(ref,{}).get('added_at')
    if stamp is None:stamp=getattr(content,'pending',{}).get(ref,{}).get('added_at')
    return _format_shelf_timestamp(stamp,compact)


def ensure_observed_times(metadata, refs, *, now=None):
    """Record when legacy entries were first observed, not a fabricated intake."""
    now=time.time() if now is None else now
    for ref in refs:
        item=metadata.setdefault(ref,{})
        if not _format_shelf_timestamp(item.get('added_at')) and not _format_shelf_timestamp(item.get('observed_at')):
            item['observed_at']=now


def shelf_time_info(content, ref, *, compact=False):
    item=getattr(content,'metadata',{}).get(ref,{})
    pending=getattr(content,'pending',{}).get(ref,{})
    stamp=shelf_added_time(content,ref,compact=compact)
    if stamp:return ('同步时间' if item.get('added_at_source')=='sync' else '放入时间',stamp)
    observed=item.get('observed_at',pending.get('observed_at',getattr(content,'observed_at',None)))
    return ('记录时间',_format_shelf_timestamp(observed,compact) or _format_shelf_timestamp(time.time(),compact))


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030", errors="replace")


def _unique_image_path(directory: Path, suffix='.png') -> Path:
    candidate = directory / ('拖入的图片'+suffix)
    if not candidate.exists():
        return candidate
    # UUID fallback has no fixed collection-size limit and avoids races with
    # another capture using the same human-readable file name.
    return directory / f"拖入的图片-{uuid4().hex[:12]}{suffix}"


class ContentRepository:
    def __init__(self, texts: dict[str, str] | None = None, metadata: dict | None = None):
        self.observed_at=time.time()
        self.thumbnail_provider = None
        self.pending = {}
        self.transfers = {}
        self.metadata = {str(ref): dict(value) for ref, value in (metadata or {}).items()
                         if isinstance(ref, str) and isinstance(value, dict)} if isinstance(metadata, dict) else {}
        self.texts: dict[str, str] = {}
        if isinstance(texts, dict):
            self.texts = {
                str(ref): value for ref, value in texts.items()
                if self.is_text(ref) and isinstance(value, str)
            }

    @staticmethod
    def is_text(ref: str) -> bool:
        return isinstance(ref, str) and ref.startswith(TEXT_PREFIX)

    @staticmethod
    def is_pending(ref):
        return isinstance(ref,str) and ref.startswith('flickdock:transfer:')

    def exists(self, ref: str) -> bool:
        if self.is_pending(ref): return ref in self.pending
        if self.is_text(ref):
            return ref in self.texts
        return isinstance(ref, str) and bool(ref) and Path(ref).exists()

    def title(self, ref: str, *, live=True) -> str:
        if self.is_pending(ref): return str(self.pending.get(ref,{}).get('name','正在接收'))[:160]
        transfer=self.transfers.get(ref,{})
        if live and transfer.get('remote') and isinstance(transfer.get('name'),str) and transfer['name'].strip():
            return transfer['name'].strip().splitlines()[0][:160]
        title = self.metadata.get(ref, {}).get('title')
        if isinstance(title, str) and title.strip():
            return title.strip().splitlines()[0][:160]
        if self.is_text(ref):
            content = self.texts.get(ref, "")
            start = _TITLE_START.search(content)
            if start is None:return "文字片段"
            begin=start.start()
            limit=begin+_TEXT_TITLE_LENGTH
            end=_LINE_BREAK.search(content,begin,limit)
            if end:return content[begin:end.start()].rstrip()
            title=content[begin:limit]
            # Only the next non-space character or line break decides whether
            # the title needs an ellipsis, even for single-line pasted JSON.
            tail=_TITLE_TAIL.search(content,limit)
            return title+"…" if tail and not tail.group().isspace() else title.rstrip()
        return Path(ref).name or str(ref)

    def text(self, ref: str) -> str | None:
        return self.texts.get(ref) if self.is_text(ref) else None

    def add_text(self, text: str) -> str:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("A shelf text item requires nonempty text")
        for ref, existing in self.texts.items():
            if existing == text:
                return ref
        ref = TEXT_PREFIX + uuid4().hex
        self.texts[ref] = text
        return ref

    def export_texts(self, refs: list[str] | None = None) -> dict[str, str]:
        if refs is None:
            return dict(self.texts)
        return {ref: self.texts[ref] for ref in refs if ref in self.texts}

    def materialize_pasted_text(self,ref,capture_dir):
        """Keep the text identity/MIME while giving a clipboard item a TXT file."""
        raw=self.text(ref)
        if raw is None:return None
        from owned_files import owned_copy_spec
        meta=self.metadata.get(ref,{})
        existing=meta.get('text_file')
        if existing and owned_copy_spec(existing,meta,capture_dir) and Path(existing).is_file():return str(existing)
        root=Path(capture_dir).absolute();batch=root/'imports'/('capture-text-'+uuid4().hex)
        batch.mkdir(parents=True,exist_ok=False)
        path=batch/'粘贴的文字.txt'
        try:
            with path.open('xb') as stream:stream.write(raw.encode('utf8'))
        except Exception:
            path.unlink(missing_ok=True);batch.rmdir();raise
        self.metadata.setdefault(ref,{}).update(text_file=str(path),title=path.name,
            capture_mode='copy',owned_root=str(root),pasted_text=True)
        return str(path)

    def prune(self, refs: list[str]) -> None:
        keep = set(refs)
        self.texts = {ref: text for ref, text in self.texts.items() if ref in keep}
        self.metadata = {ref: data for ref, data in self.metadata.items() if ref in keep}

    def category(self, ref: str) -> str:
        if self.is_pending(ref):
            kind=self.pending.get(ref,{}).get('kind')
            if kind in ('text','url'):return 'text' if kind=='text' else 'links'
            ref = self.title(ref)
        if self.is_text(ref):
            text = (self.text(ref) or '').strip()
            return 'links' if re.fullmatch(r'https?://\S+', text, re.IGNORECASE) else 'text'
        suffix = Path(ref).suffix.lower()
        if suffix in {'.png','.jpg','.jpeg','.webp','.gif','.bmp','.ico','.tif','.tiff','.svg','.svgz','.avif','.heic','.heif'}:
            return 'images'
        if suffix == '.ts':
            cache=getattr(self,'file_metadata',None)
            if cache is not None:
                # Classification is eventually corrected by the metadata
                # worker; never read file bytes on an interactive frame.
                return cache.ts_category(ref) or 'files'
            try:
                with Path(ref).open('rb') as stream: probe=stream.read(376)
                return 'video' if len(probe)>188 and probe[0]==0x47 and probe[188]==0x47 else 'files'
            except OSError: return 'files'
        if suffix in {'.mp4','.m4v','.mov','.mkv','.webm','.avi','.wmv','.mpg','.mpeg','.3gp','.m2ts','.vob'}:
            return 'video'
        if suffix in {'.mp3','.wav','.flac','.ogg','.aac','.m4a','.wma','.opus','.aiff','.aif','.amr','.mid','.midi'}:
            return 'audio'
        if suffix in {'.txt','.md','.markdown','.log','.csv','.tsv','.rtf'}:
            return 'text'
        return 'files'

    def export_metadata(self, refs=None):
        retained = None if refs is None else set(refs)
        return {ref: dict(data) for ref, data in self.metadata.items()
                if retained is None or ref in retained}

    def mime_for(self, refs: list[str]) -> QMimeData:
        mime = QMimeData()
        paths = []
        text = []
        for ref in refs:
            if self.is_pending(ref): continue
            if self.is_text(ref):
                content = self.text(ref)
                if content is not None:
                    text.append(content)
            elif self.exists(ref):
                paths.append(QUrl.fromLocalFile(str(Path(ref).resolve())))
        if paths:
            mime.setUrls(paths)
        if text:
            mime.setText("\n\n".join(text))
        # In particular, native-only text has no text/uri-list and no CF_HDROP.
        return mime

    def capture_mime(self, mime: QMimeData, capture_dir: Path) -> list[str]:
        local = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]
        if local:
            return [str(Path(path).resolve()) for path in local]
        # A cloud image or encoded original is already lossless. Preserve its
        # exact bytes rather than converting every photo to a new PNG.
        for format in ('image/png','image/jpeg','image/webp','image/bmp','image/tiff'):
            if not mime.hasFormat(format):continue
            raw=bytes(mime.data(format))
            if not raw:continue
            from PySide6.QtCore import QBuffer,QByteArray,QIODevice
            from PySide6.QtGui import QImageReader
            buffer=QBuffer();buffer.setData(QByteArray(raw));buffer.open(QIODevice.ReadOnly)
            reader=QImageReader(buffer);actual=bytes(reader.format()).decode('ascii',errors='ignore').lower()
            suffix={'png':'.png','jpeg':'.jpg','jpg':'.jpg','webp':'.webp','bmp':'.bmp','tiff':'.tiff'}.get(actual)
            valid=bool(suffix and reader.canRead());buffer.close()
            if valid:
                directory=Path(capture_dir);directory.mkdir(parents=True,exist_ok=True)
                path=_unique_image_path(directory,suffix)
                with path.open('xb') as stream:stream.write(raw)
                return [str(path.resolve())]
        if mime.hasImage():
            image = mime.imageData()
            if isinstance(image, QPixmap):
                image = image.toImage()
            if isinstance(image, QImage) and not image.isNull():
                capture_dir = Path(capture_dir)
                capture_dir.mkdir(parents=True, exist_ok=True)
                path = _unique_image_path(capture_dir)
                if image.save(str(path), "PNG"):
                    return [str(path.resolve())]
        content = mime.text() if mime.hasText() else ""
        if not content and mime.hasUrls():
            content = "\n".join(url.toString() for url in mime.urls())
        if content.strip():
            return [self.add_text(content)]
        return []

    def item_pixmap(self, ref: str, size: int = 90, stack: int = 1, dpr=None) -> QPixmap:
        from async_images import RASTER_SUFFIXES
        if self.is_pending(ref):
            name=self.title(ref)
            return document_pixmap(Path(name).suffix or ('TEXT' if self.pending.get(ref,{}).get('kind') in ('text','url') else 'FILE'),size,stack,dpr=dpr)
        provider = self.thumbnail_provider
        cover=self.metadata.get(ref,{}).get('preview_image')
        if (not self.is_text(ref) and provider is not None and isinstance(cover,str)
                and Path(cover).suffix.lower() in RASTER_SUFFIXES and Path(cover).is_file()):
            return provider(cover,size,dpr=dpr)
        if self.is_text(ref):
            cover = self.metadata.get(ref, {}).get('preview_image')
            if provider is not None and isinstance(cover, str) and Path(cover).suffix.lower() in RASTER_SUFFIXES:
                return provider(cover, size, dpr=dpr)
            if isinstance(cover, str) and Path(cover).is_file():
                return file_pixmap(cover, size, stack, dpr=dpr)
            return document_pixmap("link" if self.category(ref)=='links' else "TEXT", size, stack, dpr=dpr)
        if provider is not None and Path(ref).suffix.lower() in RASTER_SUFFIXES:
            return provider(ref, size, dpr=dpr)
        return file_pixmap(ref, size, stack, dpr=dpr)

    def import_legacy(self, ref: str) -> str:
        if self.is_text(ref) or not isinstance(ref, str):
            return ref
        source = Path(ref)
        if source.parent.name.casefold() == "captured" and _CAPTURED_TEXT_NAME.fullmatch(source.name):
            try:
                text = _decode_text(source.read_bytes())
                if text.strip():
                    return self.add_text(text)
            except OSError:
                pass
        return ref


def merge_shelves(data: dict) -> dict:
    """Merge old groups into one shelf while retaining both zone semantics.

    IDs from separate groups can collide. Resolve each ID against its own
    group's text mapping and create/reuse a global ID by actual text content.
    Real .txt files remain file items unless they match our known old capture
    naming convention. No source capture file is deleted during migration.
    """
    data = data if isinstance(data, dict) else {}
    groups = data.get("shelves", [data])
    if not isinstance(groups, list):
        groups = []
    repository = ContentRepository()
    merged: dict = {"temporary": [], "permanent": [], "texts": {}}
    seen = {"temporary": set(), "permanent": set()}
    global_texts = data.get("texts", {})
    global_texts = global_texts if isinstance(global_texts, dict) else {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        local_texts = group.get("texts", {})
        local_texts = local_texts if isinstance(local_texts, dict) else {}
        for mode in ("temporary", "permanent"):
            refs = group.get(mode, group.get("paths", []) if mode == "permanent" else [])
            if not isinstance(refs, list):
                continue
            for ref in refs:
                if not isinstance(ref, str) or not ref:
                    continue
                if repository.is_text(ref):
                    text = local_texts.get(ref, global_texts.get(ref))
                    if not isinstance(text, str) or not text.strip():
                        continue
                    identical = next((key for key, value in repository.texts.items() if value == text), None)
                    if identical is not None:
                        ref = identical
                    elif ref not in repository.texts:
                        # Keep stable IDs when loading the already-merged
                        # format. A conflicting old group gets a fresh ID.
                        repository.texts[ref] = text
                    else:
                        ref = repository.add_text(text)
                else:
                    ref = repository.import_legacy(ref)
                key = ref if repository.is_text(ref) else os.path.normcase(os.path.abspath(ref))
                if key not in seen[mode]:
                    seen[mode].add(key)
                    merged[mode].append(ref)
        if "pos" not in merged and isinstance(group.get("pos"), list) and len(group["pos"]) == 2:
            merged["pos"] = list(group["pos"])
    merged["texts"] = repository.export_texts()
    return merged
