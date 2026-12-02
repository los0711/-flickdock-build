"""Persistent local clipboard history. All database and image work is off the GUI thread."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage


PAGE = 12
MAX_ITEM_BYTES = 20*1024*1024
MAX_IMAGE_PIXELS = 24*1024*1024
MIGRATION_COPY_BYTES = 1024*1024
_INVALID_TEXT = re.compile(r'[\x00\ud800-\udfff]')


def _valid_history_text(text):
    return isinstance(text,str) and _INVALID_TEXT.search(text) is None


def _check_history_path(path):
    """Never copy through links or special devices inside the managed store."""
    info=path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info,'st_file_attributes',0)&stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
        raise ValueError('历史目录包含链接或特殊文件，已保留原数据。')


def _flush_directory(directory):
    if os.name!='nt':
        fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)


def replace_history_file(source,target):
    if os.name!='nt':
        os.replace(source,target)
        return
    # Unlike a directory fsync on POSIX, opening a directory for flushing
    # requires elevated privileges on Windows. Request write-through at rename.
    import ctypes
    from ctypes import wintypes
    move=ctypes.WinDLL('kernel32',use_last_error=True).MoveFileExW
    move.argtypes=(wintypes.LPCWSTR,wintypes.LPCWSTR,wintypes.DWORD)
    move.restype=wintypes.BOOL
    replace_existing,write_through=0x01,0x08
    if not move(str(source),str(target),replace_existing|write_through):
        raise ctypes.WinError(ctypes.get_last_error())


def encode_png(image):
    data=QByteArray()
    buffer=QBuffer(data)
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer,'PNG'):
        raise ValueError('无法保存剪贴板图片')
    return bytes(data)


def decode_history_image(payload):
    image=QImage.fromData(payload)
    if not image.isNull() or not payload or sys.platform!='darwin':
        return image
    # Old histories may contain native TIFF/HEIC from the pasteboard. The
    # installed Qt build need not ship the same image plugins as its writer.
    import objc
    from AppKit import NSBitmapImageFileTypePNG, NSBitmapImageRep
    from Foundation import NSData
    with objc.autorelease_pool():
        data=NSData.dataWithBytes_length_(payload,len(payload))
        bitmap=NSBitmapImageRep.imageRepWithData_(data)
        if bitmap is None or not 0 < bitmap.pixelsWide()*bitmap.pixelsHigh() <= MAX_IMAGE_PIXELS:
            return QImage()
        png=bitmap.representationUsingType_properties_(NSBitmapImageFileTypePNG,{})
        return QImage.fromData(bytes(png)) if png is not None else QImage()


class ClipboardHistoryStore:
    def __init__(self,root,*,include_file_references=True,profile_root=None):
        self.root=Path(root)
        self.profile_root=Path(profile_root) if profile_root is not None else self.root
        self._io_lock=threading.Lock()
        self._stopping=threading.Event()
        self.include_file_references=include_file_references

    @property
    def path(self):
        return self.root/'clipboard-history.sqlite3'

    @property
    def files(self):
        return self.root/'clipboard-history-files'

    def stop_relocation(self):
        self._stopping.set()

    def relocate(self, directory, commit):
        """Switch settings and queued history operations to one complete copy."""
        def check_cancelled(*_):
            if self._stopping.is_set():
                raise RuntimeError('应用正在退出，剪贴板历史仍保存在原位置。')

        def check_children(directory,names):
            check_cancelled()
            for name in names:_check_history_path(Path(directory)/name)
            return ()

        def copy_attachment(source,target):
            check_cancelled()
            try:os.link(source,target)
            except OSError:
                with open(source,'rb') as src, open(target,'xb') as dst:
                    while chunk:=src.read(MIGRATION_COPY_BYTES):
                        check_cancelled()
                        dst.write(chunk)
                    dst.flush();os.fsync(dst.fileno())
                shutil.copystat(source,target)
            return target

        with self._io_lock:
            check_cancelled()
            target=Path(directory).resolve()
            if target==self.root.resolve():
                return commit()
            if (target.is_relative_to(self.files.resolve())
                    or target.is_relative_to((self.profile_root/'clipboard-cache').resolve())):
                raise ValueError('请选择剪贴板附件和临时缓存以外的文件夹。')
            source_db,source_files=self.path,self.files
            dest_db,dest_files=target/source_db.name,target/source_files.name
            reserved=(dest_files,dest_db,*(Path(str(dest_db)+ext) for ext in ('-wal','-shm','-journal')))
            if any(os.path.lexists(path) for path in reserved):
                raise ValueError('目标文件夹已有剪贴板历史文件，请选择其他位置。')
            if self.root!=self.profile_root and not source_db.is_file():
                raise OSError('当前历史数据库不可用，请先连接原存储位置。')
            for owned in (source_db,source_files,*(Path(str(source_db)+ext) for ext in ('-wal','-shm','-journal'))):
                if os.path.lexists(owned):_check_history_path(owned)
            self._execute('list',0,0)
            # Reserve only our own names. Unrelated contents of either folder
            # must survive a collision, copy failure, or a failed settings write.
            migrated=[]
            with tempfile.TemporaryDirectory(dir=target,prefix='.flickdock-history-',ignore_cleanup_errors=True) as temporary:
                stage=Path(temporary)
                (stage/source_db.name).touch(mode=0o600)
                with closing(sqlite3.connect(source_db)) as src, closing(sqlite3.connect(stage/source_db.name)) as dest:
                    src.backup(dest,pages=256,progress=check_cancelled)
                    rows=src.execute("SELECT id,payload FROM clips WHERE kind='file'")
                    for key,payload in rows:
                        if not re.fullmatch('[0-9a-f]{64}',key):
                            continue
                        if self._is_retained_attachment(key,payload):
                            _check_history_path(source_files/key)
                            shutil.copytree(source_files/key,stage/key,
                                            symlinks=True,ignore=check_children,copy_function=copy_attachment)
                            migrated.append(key)
                        # Local references to an earlier retained attachment can
                        # have a different row ID. Keep those references usable.
                        paths=json.loads(payload)
                        relocated=[str(dest_files/Path(p).relative_to(source_files))
                                   if Path(p).is_relative_to(source_files) else p for p in paths]
                        if paths!=relocated:
                            dest.execute('UPDATE clips SET payload=? WHERE id=?',
                                         (json.dumps(relocated,ensure_ascii=False).encode(),key))
                    dest.commit()
                check_cancelled()
                if os.name!='nt':
                    for folder,_,_ in os.walk(stage,topdown=False):_flush_directory(folder)
                dest_db.touch(mode=0o600,exist_ok=False)
                created_files=False
                try:
                    if migrated:
                        dest_files.mkdir(mode=0o700)
                        created_files=True
                        for key in migrated:replace_history_file(stage/key,dest_files/key)
                        _flush_directory(dest_files)
                    replace_history_file(stage/source_db.name,dest_db)
                    _flush_directory(target)
                    result=commit()
                    self.root=target
                except Exception:
                    dest_db.unlink(missing_ok=True)
                    if created_files:shutil.rmtree(dest_files)
                    raise
            # Once settings point at the verified copy, a locked original may
            # only leave a duplicate; it must never roll back the new location.
            try:
                _flush_directory(self.profile_root)
                source_db.unlink()
                for key in migrated:shutil.rmtree(source_files/key)
                if source_files.is_dir() and not any(source_files.iterdir()):source_files.rmdir()
            except OSError:
                logging.getLogger(__name__).exception('Could not clean up previous clipboard history')
            return result

    def _snapshot(self,value):
        if not value:return None
        kind,data=value
        if kind=='text':
            text=data['text']
            # Embedded NULs and lone surrogates indicate a binary format or
            # incomplete native Unicode masquerading as text.
            if not _valid_history_text(text):return None
            title=next((line.strip() for line in text[:2048].splitlines() if line.strip()),'')
            if not title:return None
            html=data.get('html','')
            if len(text)+len(html)>MAX_ITEM_BYTES:return None
            payload=json.dumps({'text':text,'html':html},ensure_ascii=False).encode('utf-8')
            try:
                parsed=urlsplit(title) if title==text.strip() and len(title)<8192 else None
            except ValueError:
                parsed=None
            if parsed is not None and parsed.scheme in ('https','http') and parsed.hostname:
                kind,title='link',parsed.hostname
            return kind,title[:160],text[:640],payload,b'',''
        if kind=='image':
            raw=data.get('raw')
            image=data.get('image') or decode_history_image(raw or b'')
            if image.isNull():return None
            # Keep a portable lossless copy when it fits. Older records and
            # large images already in native formats can still be read.
            payload=raw if raw and raw.startswith(b'\x89PNG\r\n\x1a\n') else encode_png(image)
            if len(payload)>MAX_ITEM_BYTES and raw and len(raw)<=MAX_ITEM_BYTES:payload=raw
            pixels=image.convertToFormat(QImage.Format_RGBA8888_Premultiplied)
            digest=hashlib.sha256(pixels.constBits()).hexdigest()
            fingerprint=f'{pixels.width()}x{pixels.height()}:{digest}'
            return ('image','剪贴板图片',f'{image.width()} × {image.height()}',
                    payload,encode_png(image.scaled(300,196,Qt.KeepAspectRatio,Qt.SmoothTransformation)),fingerprint)
        if kind=='files' and self.include_file_references:
            paths=[str(path) for path in data
                   if Path(path).is_absolute() and 'clipboard-cache' not in Path(path).parts]
            if not paths:return None
            title=Path(paths[0]).name if len(paths)==1 else f'{len(paths)} 个文件'
            return 'file',title[:160],'\n'.join(paths)[:640],json.dumps(paths).encode('utf-8'),b'',''
        return None

    @staticmethod
    def _keep_file(source,target):
        try:
            return os.link(source,target)
        except OSError:
            return shutil.copy2(source,target)

    def _remember_cloud_files(self,db,identity,paths,directory):
        source_root=(Path(directory)/'files').resolve()
        if source_root.parent.parent!= (self.profile_root/'clipboard-cache').resolve():return None
        paths=[Path(path) for path in paths]
        if not paths or any(path.is_symlink() or path.is_junction()
                            or path.resolve().parent!=source_root or not path.exists()
                            for path in paths):return None
        key=hashlib.sha256(b'cloud-files\0'+identity.encode('utf-8')).hexdigest()
        target_root=self.files/key
        retained=[str(target_root/path.name) for path in paths]
        title=paths[0].name if len(paths)==1 else f'{len(paths)} 个文件'
        payload=json.dumps(retained,ensure_ascii=False).encode('utf-8')
        if not target_root.is_dir():
            self.files.mkdir(mode=0o700,parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='receiving-',dir=self.files) as temporary:
                staging=Path(temporary)/'files'
                staging.mkdir()
                for source in paths:
                    target=staging/source.name
                    if source.is_dir():shutil.copytree(source,target,copy_function=self._keep_file)
                    else:self._keep_file(source,target)
                staging.rename(target_root)
        db.execute('''INSERT INTO clips VALUES (?,?,?,?,?,?,?,0)
            ON CONFLICT(id) DO UPDATE SET updated=excluded.updated''',
            (key,'file',title[:160],'\n'.join(path.name for path in paths)[:640],payload,b'',time.time()))
        return key

    def _remove_retained_files(self,keys):
        for key in keys:
            if len(key)!=64 or any(c not in '0123456789abcdef' for c in key):continue
            directory=self.files/key
            if directory.is_dir():shutil.rmtree(directory)

    def _file_payload(self,key,paths):
        retained=self.files/key
        result=[]
        for original in paths:
            path=Path(original)
            relocated=retained/path.name
            if path.parts[-3:-1]==(self.files.name,key) and relocated.exists():
                result.append(str(relocated))
            else:
                result.append(original)
        return result

    def _is_retained_attachment(self,key,payload):
        # Cloud arrivals have their own managed directory named after the row
        # ID. Local file references, including duplicate copies of an existing
        # attachment, have a different row ID and no directory of their own.
        try:
            paths=json.loads(payload)
            return bool(paths) and isinstance(paths,list) and all(
                Path(path).parts[-3:-1]==(self.files.name,key) for path in paths)
        except (ValueError,TypeError):
            return False

    def execute(self,operation,*arguments):
        with self._io_lock:
            return self._execute(operation,*arguments)

    def _execute(self,operation,*arguments):
        snapshot=self._snapshot(arguments[0]) if operation=='remember' else None
        if operation=='remember' and (snapshot is None or len(snapshot[3])>MAX_ITEM_BYTES):return None
        if self.root==self.profile_root:
            self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        elif not self.path.is_file():
            raise OSError('剪贴板历史存储位置不可用，请检查磁盘连接。')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory=sqlite3.Row
            db.execute('PRAGMA secure_delete=ON')
            db.execute('''CREATE TABLE IF NOT EXISTS clips (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, excerpt TEXT NOT NULL,
                payload BLOB NOT NULL, thumbnail BLOB NOT NULL, updated REAL NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0
            )''')
            db.execute('CREATE INDEX IF NOT EXISTS clips_order ON clips (pinned DESC, updated DESC)')
            db.execute('CREATE TABLE IF NOT EXISTS clip_images (fingerprint TEXT PRIMARY KEY, clip_id TEXT NOT NULL)')
            if operation=='remember_cloud_files':
                return self._remember_cloud_files(db,*arguments)
            if operation=='remember':
                kind,title,excerpt,payload,thumb,fingerprint=snapshot
                key=hashlib.sha256(kind.encode()+b'\0'+payload).hexdigest()
                if fingerprint:
                    existing=db.execute('SELECT clip_id FROM clip_images JOIN clips ON clips.id=clip_images.clip_id WHERE fingerprint=?',(fingerprint,)).fetchone()
                    if existing:key=existing[0]
                db.execute('''INSERT INTO clips VALUES (?,?,?,?,?,?,?,0)
                    ON CONFLICT(id) DO UPDATE SET updated=excluded.updated''',
                    (key,kind,title,excerpt,payload,thumb,time.time()))
                if fingerprint:db.execute('INSERT OR REPLACE INTO clip_images VALUES (?,?)',(fingerprint,key))
                return key
            if operation in ('list','page'):
                visible=''
                if not self.include_file_references:
                    db.create_function('retained_attachment',2,self._is_retained_attachment,deterministic=True)
                    visible=" WHERE kind<>'file' OR retained_attachment(id,payload)"
                rows=[dict(row) for row in db.execute(
                    'SELECT id,kind,title,excerpt,thumbnail,updated,pinned FROM clips'+visible+
                    ' ORDER BY pinned DESC,updated DESC,id LIMIT ? OFFSET ?',arguments)]
                for row in rows:
                    if row['kind'] in ('text','link') and not _valid_history_text(row['excerpt']):
                        row['title']=row['excerpt']='记录内容无法读取'
                return (rows,db.execute('SELECT COUNT(*) FROM clips'+visible).fetchone()[0]) if operation=='page' else rows
            if operation=='pin':
                db.execute('UPDATE clips SET pinned=NOT pinned WHERE id=?',arguments)
                return True
            if operation=='remove':
                db.execute('DELETE FROM clip_images WHERE clip_id=?',arguments)
                db.execute('DELETE FROM clips WHERE id=?',arguments)
                db.commit()
                self._remove_retained_files(arguments)
                return True
            if operation=='clear':
                files=[row[0] for row in db.execute("SELECT id FROM clips WHERE kind='file'")]
                db.execute('DELETE FROM clip_images')
                db.execute('DELETE FROM clips')
                db.commit()
                self._remove_retained_files(files)
                return True
            if operation=='payload':
                row=db.execute('SELECT kind,payload FROM clips WHERE id=?',arguments).fetchone()
                if row is None:return None
                kind,payload=row
                if kind=='image':return kind,payload
                if kind=='file' and not self.include_file_references and not self._is_retained_attachment(arguments[0],payload):
                    return None
                value=json.loads(payload)
                if kind in ('text','link') and not _valid_history_text(value.get('text')):return None
                return kind,self._file_payload(arguments[0],value) if kind=='file' else value
            raise ValueError('未知的历史操作')
