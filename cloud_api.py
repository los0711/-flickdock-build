"""Bounded asynchronous cloud transport. Session headers never follow redirects."""
from __future__ import annotations
import hashlib
import io
import json
import os
import re
import time
import queue
import threading
from collections import deque
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, QThreadPool, QTimer, QUrl, Qt, Signal, QFile, QIODevice
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest, QNetworkReply,QNetworkProxy
from network_environment import proxy_routes
from app_version import APP_VERSION
from cloud_config import CLOUD_ORIGINS
from download_writer import DownloadWriter
from transfer_priority import bulk_delay
from sync_files import DiskWork

UPLOAD_READ_BYTES=64*1024
UPLOAD_PREFETCH_BYTES=1024*1024
PRIORITY_POLL_MS=25
DOWNLOAD_DRAIN_BYTES=256*1024
DISK_BACKPRESSURE_RETRY_MS=5
TRANSLATION_PATHS=frozenset(('/v1/translation','/v1/align'))
TRANSLATION_PROXY_WAIT_MS=2500
TRANSLATION_PROXY_CACHE_SECONDS=15.


class CloudError(Exception):
    def __init__(self, message, status=0, code='', details=None):
        super().__init__(message)
        self.status, self.code, self.details = status, code, details

class UploadSlice(QIODevice):
    """Seekable, bounded device: Qt reads only this part, never a 64MiB copy."""
    _prefetch_ready=Signal()
    read_failed=Signal()

    def __init__(self,path,offset,size,parent=None,*,bulk=False):
        super().__init__(parent)
        self._start=offset;self._length=size;self._bulk=bulk;self._last_read=time.monotonic()
        self._prefetch=bool(bulk and not isinstance(path,bytes))
        self._resume=QTimer(self);self._resume.setSingleShot(True);self._resume.timeout.connect(self._available)
        if self._prefetch:
            self._stream=None;self._condition=threading.Condition();self._chunks=deque()
            self._buffered=0;self._consumed=0;self._next_offset=0;self._generation=0
            self._reader_closed=False;self._read_error=None
            self._prefetch_ready.connect(self._available,Qt.ConnectionType.QueuedConnection)
        else:
            self._stream=io.BytesIO(path) if isinstance(path,bytes) else Path(path).open('rb')
            self._stream.seek(offset)
        self.open(QIODevice.OpenModeFlag.ReadOnly|QIODevice.OpenModeFlag.Unbuffered)
        if self._prefetch:
            self._reader=threading.Thread(target=self._read_ahead,args=(Path(path),),daemon=True,name='FlickDockUploadRead')
            self._reader.start()

    def isSequential(self):return False
    def size(self):return self._length
    def _remaining(self):
        if self._prefetch:return max(0,self._length-self._consumed) if not self._reader_closed else 0
        return 0 if self._stream.closed else max(0,self._start+self._length-self._stream.tell())
    def bytesAvailable(self):
        if self._blocked():return 0
        if self._prefetch:
            with self._condition:return self._buffered
        return self._remaining()
    def atEnd(self):return self._remaining()==0
    def _blocked(self):
        if self._bulk and self._remaining() and bulk_delay(self._last_read)>0:
            if not self._resume.isActive():self._resume.start(PRIORITY_POLL_MS)
            return True
        return False
    def _available(self):
        if self._prefetch:
            with self._condition:available=self._buffered;error=self._read_error;closed=self._reader_closed
            if closed:return
            if error:
                self.setErrorString('无法读取待上传文件。');self.read_failed.emit();return
            if available and not self._blocked():self.readyRead.emit()
        elif not self._stream.closed and not self._blocked() and self._remaining():self.readyRead.emit()
    def seek(self,position):
        if not 0<=position<=self._length:return False
        if self._prefetch:
            with self._condition:
                if self._reader_closed:return False
                if position!=self._consumed:
                    self._generation+=1;self._chunks.clear();self._buffered=0
                    self._consumed=position;self._next_offset=position;self._read_error=None
                    self._condition.notify_all()
        else:
            if self._stream.closed:return False
            self._stream.seek(self._start+position)
        return super().seek(position)
    def readData(self,maximum):
        if self._blocked():return b''
        if self._prefetch:
            with self._condition:
                if not self._chunks:return b''
                chunk=self._chunks.popleft();amount=min(maximum,len(chunk))
                data=chunk[:amount]
                if amount<len(chunk):self._chunks.appendleft(chunk[amount:])
                self._buffered-=amount;self._consumed+=amount;self._condition.notify_all()
            if data:self._last_read=time.monotonic()
            return data
        data=self._stream.read(min(maximum,self._remaining(),UPLOAD_READ_BYTES if self._bulk else maximum))
        if data:self._last_read=time.monotonic()
        return data

    def _read_ahead(self,path):
        try:
            with path.open('rb') as stream:
                while True:
                    with self._condition:
                        while (not self._reader_closed and
                               (self._buffered>=UPLOAD_PREFETCH_BYTES or self._next_offset>=self._length)):
                            self._condition.wait()
                        if self._reader_closed:return
                        position=self._next_offset;generation=self._generation
                        amount=min(UPLOAD_READ_BYTES,self._length-position)
                    stream.seek(self._start+position);data=stream.read(amount)
                    if not data:raise OSError('Upload source ended before the expected size')
                    with self._condition:
                        if self._reader_closed:return
                        if generation!=self._generation:continue
                        was_empty=self._buffered==0
                        self._chunks.append(data);self._buffered+=len(data);self._next_offset+=len(data)
                    if was_empty:self._prefetch_ready.emit()
        except (OSError,ValueError,RuntimeError) as error:
            with self._condition:
                if self._reader_closed:return
                self._read_error=error
            try:self._prefetch_ready.emit()
            except RuntimeError:pass

    def close(self):
        self._resume.stop()
        if self._prefetch:
            with self._condition:
                self._reader_closed=True;self._chunks.clear();self._buffered=0;self._condition.notify_all()
        elif not self._stream.closed:self._stream.close()
        super().close()


class CloudApi(QObject):
    unauthorized = Signal()
    origin_changed = Signal(str)
    supports_file_upload = True
    supports_file_slices = True

    def __init__(self, origin, parent=None, *, network=None, allow_test_http=False):
        super().__init__(parent)
        self.origin = str(origin).rstrip('/')
        self.network = network or QNetworkAccessManager(self)
        self.priority_network = network or QNetworkAccessManager(self)
        self._owns_network=network is None;self._direct_networks={};self._proxy_profile=None;self.prefers_direct=False
        self.token = ''
        self._requests = {}
        self._deferred = {}
        self._translation_waiters={}
        self._translation_lookup=None
        self._translation_routes=None
        self._translation_networks={}
        self._fallback_aliases={}
        self._handoffs={}
        self._closed = False
        self._allow_test_http = allow_test_http
        self.diagnostics_dir=None
        self._writers=set()

    def _url(self, path):
        base = QUrl(self.origin)
        local_test = (self._allow_test_http and base.scheme() == 'http'
                      and base.host() in ('127.0.0.1', 'localhost', '::1'))
        if (not base.isValid() or not base.host() or base.userName() or base.password()
                or base.hasQuery() or base.hasFragment() or base.path() not in ('','/')
                or not (base.scheme() == 'https' or local_test)):
            raise CloudError('云同步服务尚未连接。')
        if not path.startswith('/v1/') or '://' in path or '#' in path:
            raise CloudError('同步请求无效。')
        return QUrl(self.origin + path)

    def _request_translation_routes(self,callback,resume):
        key=uuid4().hex
        cached=self._translation_routes
        if cached is not None and cached[0]==self.origin and time.monotonic()<cached[1]:
            resume(cached[2],key)
            return key
        timer=QTimer(self,singleShot=True,interval=TRANSLATION_PROXY_WAIT_MS)
        self._translation_waiters[key]=(timer,callback,resume)
        timer.timeout.connect(lambda:self._fail_translation_route(
            key,CloudError('系统代理响应超时，请稍后重试。',code='NETWORK_UNREACHABLE')))
        timer.start()
        if self._translation_lookup is None:
            origin=self.origin
            job=DiskWork(lambda cancel:None if cancel.is_set() else tuple(proxy_routes(origin)))
            self._translation_lookup=(origin,job)
            job.signals.done.connect(self._translation_routes_ready,Qt.QueuedConnection)
            QThreadPool.globalInstance().start(job)
        return key

    def _fail_translation_route(self,key,error):
        timer,callback,_=self._translation_waiters.pop(key)
        timer.stop();timer.deleteLater()
        if not self._closed:callback(None,error)

    def _translation_routes_ready(self,routes,error):
        origin,_=self._translation_lookup
        self._translation_lookup=None
        if self._closed:return
        if error is not None or not routes or origin!=self.origin:
            for key in tuple(self._translation_waiters):
                if key in self._translation_waiters:self._fail_translation_route(
                    key,CloudError('无法确定系统代理，请稍后重试。',code='NETWORK_UNREACHABLE'))
            return
        self._translation_routes=(origin,time.monotonic()+TRANSLATION_PROXY_CACHE_SECONDS,routes)
        for key in tuple(self._translation_waiters):
            if pending:=self._translation_waiters.pop(key,None):
                timer,_,resume=pending
                timer.stop();timer.deleteLater()
                resume(routes,key)

    def request(self, method, path, callback, *, data=None, raw=None, source=None, source_offset=0, source_size=None, headers=None,
                authenticated=True, destination=None, expected=None, timeout_ms=45000,
                progress=None, receive_progress=None,priority='normal',_fallback_used=False,_deadline=None,_direct_route=None,
                _resolved_routes=None,_key=None):
        """callback(result,error); optional progress callbacks report network bytes.

        Upload progress counts bytes handed to the network, not committed R2
        content. Only the successful protocol response confirms acceptance.
        """
        if self._owns_network and path in TRANSLATION_PATHS and _resolved_routes is None and not self._closed:
            deadline=_deadline or (time.monotonic()+timeout_ms/1000)
            return self._request_translation_routes(callback,lambda routes,key:self.request(
                method,path,callback,data=data,raw=raw,source=source,source_offset=source_offset,source_size=source_size,
                headers=headers,authenticated=authenticated,destination=destination,expected=expected,timeout_ms=timeout_ms,
                progress=progress,receive_progress=receive_progress,priority=priority,
                _fallback_used=_fallback_used,_deadline=deadline,_direct_route=_direct_route,
                _resolved_routes=routes,_key=key))
        key = _key or uuid4().hex
        source_file = None
        try:
            if self._closed: raise CloudError('同步服务已关闭。')
            if _deadline is not None and time.monotonic()>=_deadline:raise CloudError('同步请求超时，请检查网络。')
            request = QNetworkRequest(self._url(path))
            if priority=='high':request.setPriority(QNetworkRequest.Priority.HighPriority)
            elif source is not None:request.setPriority(QNetworkRequest.Priority.LowPriority)
            request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                                 QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
            request.setRawHeader(b'Accept', b'application/json')
            request.setRawHeader(b'User-Agent',('FlickDock/'+APP_VERSION+' (CloudSync)').encode('ascii'))
            request.setRawHeader(b'Cache-Control', b'no-store')
            if authenticated:
                if not self.token: raise CloudError('请先登录账号。', 401, 'unauthorized')
                request.setRawHeader(b'Authorization', ('Bearer ' + self.token).encode('ascii'))
            if source is not None and (raw is not None or data is not None):
                raise CloudError('同步请求不能重复提供文件内容。')
            payload = raw if raw is not None else json.dumps(data, ensure_ascii=False).encode('utf8') if data is not None else b''
            upload_size = len(payload)
            if source is not None:
                path_to_send = Path(source)
                if path_to_send.is_symlink() or not path_to_send.is_file():
                    raise CloudError('待上传文件已改变。')
                file_size=path_to_send.stat().st_size
                upload_size=file_size-source_offset if source_size is None else source_size
                if (type(source_offset) is not int or type(upload_size) is not int or source_offset<0 or upload_size<0
                        or source_offset+upload_size>file_size):raise CloudError('上传分块范围无效。')
                if source_offset or source_size is not None or priority!='high':
                    source_file=UploadSlice(path_to_send,source_offset,upload_size,self,bulk=priority!='high')
                else:
                    source_file = QFile(str(path_to_send))
                    if not source_file.open(QIODevice.OpenModeFlag.ReadOnly):
                        raise CloudError('无法读取待上传文件。')
                # Qt otherwise may buffer the complete 80 MiB payload before
                # sending it. QFile remains open until this reply finishes.
                request.setAttribute(QNetworkRequest.Attribute.DoNotBufferUploadDataAttribute, True)
                request.setRawHeader(b'Content-Length', str(upload_size).encode('ascii'))
            elif raw is not None and priority!='high' and re.fullmatch(r'/v1/uploads/[^/]+/parts/\d+',path):
                source_file=UploadSlice(payload,0,upload_size,self,bulk=True)
                request.setAttribute(QNetworkRequest.Attribute.DoNotBufferUploadDataAttribute,True)
                request.setRawHeader(b'Content-Length',str(upload_size).encode('ascii'))
            # A large streamed R2 PUT is one network request rather than many
            # small requests. Keep Qt's idle timeout, while allowing the total
            # upload time to scale with bytes on a slower uplink.
            total_timeout = (max(timeout_ms, min(15 * 60 * 1000,
                60000 + (upload_size * 1000 // (256 * 1024))))
                if (raw is not None or source is not None) and upload_size > 4 * 1024 * 1024 else timeout_ms)
            request.setTransferTimeout(timeout_ms)
            request.setRawHeader(b'Content-Type', b'application/octet-stream' if raw is not None or source is not None else b'application/json')
            for name, value in (headers or {}).items(): request.setRawHeader(name.encode('ascii'), str(value).encode('ascii'))
            network=self.priority_network if priority=='high' else self.network
            routes=_resolved_routes if _resolved_routes is not None else (tuple(proxy_routes(self.origin)) if self._owns_network else ())
            if routes!=self._proxy_profile:self._proxy_profile=routes;self.prefers_direct=False
            proxied=any(route.type()!=QNetworkProxy.NoProxy for route in routes)
            direct=bool(proxied and (self.prefers_direct if _direct_route is None else _direct_route))
            if direct:
                lane='high' if priority=='high' else 'normal'
                if lane not in self._direct_networks:
                    manager=QNetworkAccessManager(self);manager.setProxy(QNetworkProxy(QNetworkProxy.NoProxy));self._direct_networks[lane]=manager
                network=self._direct_networks[lane]
            elif _resolved_routes is not None:
                # A Qt-owned implicit proxy lookup could also block send().
                # Bind the resolved route on a translation-only manager.
                lane='high' if priority=='high' else 'normal'
                if lane not in self._translation_networks:
                    self._translation_networks[lane]=QNetworkAccessManager(self)
                network=self._translation_networks[lane]
                if network.proxy()!=routes[0]:network.setProxy(routes[0])
            reply = network.sendCustomRequest(request, method.encode('ascii'), source_file or payload)
            timer = QTimer(self); timer.setSingleShot(True)
            state = {'reply':reply,'callback':callback,'timer':timer,'body':bytearray(),
                     'received':0,'expected':expected,'destination':Path(destination) if destination else None,
                     'part':None,'file':None,'hash':hashlib.sha256(),'source_file':source_file,
                     'progress':progress if callable(progress) and (raw is not None or source is not None) else None,
                     'upload_total':upload_size,'upload_sent':-1,'progress_at':0.,
                     'receive_progress':receive_progress if callable(receive_progress) and destination else None,
                     'download_reported':-1,'download_at':0.,
                     'auth_token':self.token if authenticated else None,
                     'origin':self.origin,'sent':None,'connect_timer':None,
                     'started':time.monotonic(),'budget':max(total_timeout,300000) if destination else total_timeout,
                     'retry':None,'route_retry':False,'proxy_profile':routes,'direct_route':direct}
            state.update(writer=None,writer_result=None,writer_finishing=False,writer_completed=False,disk_priority=priority,
                         deferred_error=None,drain_scheduled=False,last_payload=time.monotonic())
            if destination and callable(getattr(reply,'setReadBufferSize',None)):reply.setReadBufferSize(1024*1024)
            if _deadline is not None:state['budget']=min(state['budget'],max(1,round((_deadline-time.monotonic())*1000)))
            deadline=state['deadline']=time.monotonic()+state['budget']/1000
            if proxied and not _fallback_used:
                state['route_retry']=True
                state['retry']=lambda remaining,done:self.request(method,path,done,data=data,raw=raw,source=source,
                    source_offset=source_offset,source_size=source_size,headers=dict(headers) if headers else None,
                    authenticated=authenticated,destination=destination,expected=expected,timeout_ms=remaining,
                    progress=progress,receive_progress=receive_progress,priority=priority,_fallback_used=True,_deadline=deadline,_direct_route=not direct,_resolved_routes=_resolved_routes)
            elif len(CLOUD_ORIGINS)>1 and self.origin in CLOUD_ORIGINS and not _fallback_used:
                state['retry']=lambda remaining,done:self.request(method,path,done,data=data,raw=raw,source=source,
                    source_offset=source_offset,source_size=source_size,headers=dict(headers) if headers else None,
                    authenticated=authenticated,destination=destination,expected=expected,timeout_ms=remaining,
                    progress=progress,receive_progress=receive_progress,priority=priority,_fallback_used=True,_deadline=deadline)
            state['method']=str(method).upper()
            self._requests[key] = state
            if isinstance(source_file,UploadSlice):
                source_file.read_failed.connect(lambda:self._finish(key,error=CloudError('无法读取待上传文件。')))
            sent_signal=getattr(reply,'requestSent',None)
            if sent_signal is not None:
                state['sent']=False
                connect_timer=QTimer(self);connect_timer.setSingleShot(True);state['connect_timer']=connect_timer
                def sent():
                    state['sent']=True;connect_timer.stop()
                sent_signal.connect(sent)
                if getattr(reply,'metaDataChanged',None) is not None:reply.metaDataChanged.connect(sent)
                if getattr(reply,'encrypted',None) is not None:reply.encrypted.connect(connect_timer.stop)
                if getattr(reply,'uploadProgress',None) is not None:
                    reply.uploadProgress.connect(lambda count,_:connect_timer.stop() if count>0 else None)
                connect_timer.timeout.connect(lambda:self._finish(key,error=CloudError('连接云同步服务超时。',code='NETWORK_UNREACHABLE')))
                connect_timer.start(min(10000,timeout_ms))
            timer.timeout.connect(lambda: self._finish(key, error=CloudError('同步请求超时，请检查网络。')))
            reply.readyRead.connect(lambda: self._drain(key))
            reply.finished.connect(lambda: self._finish(key))
            if state['progress'] is not None:
                # Delivery is queued onto this object's GUI event loop. State
                # lookup then discards signals already queued before cancel.
                signal=getattr(reply,'uploadProgress',None)
                if signal is not None:
                    report=lambda sent,total:self._upload_progress(key,sent,total)
                    try:signal.connect(report,Qt.ConnectionType.QueuedConnection)
                    except TypeError:signal.connect(report)  # Minimal injected test transports.
            timer.start(state['budget'])
        except Exception as error:
            if source_file is not None and key not in self._requests:
                source_file.close()
                source_file.deleteLater()
            problem = error if isinstance(error, CloudError) else CloudError('无法连接云同步服务。')
            if not self._closed:
                self._deferred[key]=(callback,problem)
                QTimer.singleShot(0,lambda:self._validation_error(key))
        return key

    def _validation_error(self,key):
        pending=self._deferred.pop(key,None)
        if pending is not None and not self._closed:pending[0](None,pending[1])

    def _upload_progress(self,key,sent,total):
        state=self._requests.get(key)
        if (self._closed or state is None or state['progress'] is None
                or state['auth_token'] is not None and state['auth_token']!=self.token):return
        try:sent=int(sent)
        except (TypeError,ValueError,OverflowError):return
        if sent<0:return
        total=state['upload_total'];sent=min(sent,total)
        if sent<=state['upload_sent']:return
        now=time.monotonic()
        if state['upload_sent']>=0 and sent<total and now-state['progress_at']<.06:return
        state['upload_sent'],state['progress_at']=sent,now
        try:state['progress'](sent,total)
        except Exception:pass  # A stale/deleted view must not abort a transfer.

    def _download_progress(self,state):
        report=state['receive_progress']
        if report is None or state['auth_token'] is not None and state['auth_token']!=self.token:
            return
        expected=state['expected'] or {}
        total=expected.get('size',0)
        received=min(state['received'],total)
        if received<=state['download_reported']:return
        now=time.monotonic()
        if state['download_reported']>=0 and received<total and now-state['download_at']<.06:return
        state['download_reported'],state['download_at']=received,now
        try:report(received,total)
        except Exception:pass

    def _drain(self, key):
        state = self._requests.get(key)
        if state is None: return
        if state['deferred_error'] is not None:return
        reply = state['reply']
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0
        try:
            bulk=state['destination'] is not None and status==200 and state['disk_priority']!='high'
            if bulk and bulk_delay(state['last_payload'])>0:
                if not state['drain_scheduled']:
                    state['drain_scheduled']=True
                    def resume_priority():
                        if key in self._requests:
                            state['drain_scheduled']=False;self._drain(key)
                    QTimer.singleShot(PRIORITY_POLL_MS,self,resume_priority)
                return
            # Yield to Qt between bounded batches without imposing a network
            # rate limit. Disk backpressure and clipboard priority still apply.
            budget = DOWNLOAD_DRAIN_BYTES if bulk else 512 * 1024
            while reply.bytesAvailable() and budget > 0:
                limit=min(65536,budget)
                if state['destination'] is not None and status==200:
                    writer=self._download_writer(key,state)
                    limit=min(limit,writer.capacity())
                    if not limit:break
                chunk = bytes(reply.read(limit)); budget -= len(chunk)
                if not chunk: break
                state['last_payload']=time.monotonic()
                state['received'] += len(chunk)
                if state['destination'] is not None and status == 200:
                    expected = state['expected'] or {}
                    if state['received'] > expected.get('size', 0): raise CloudError('同步文件大小与记录不符。')
                    writer.write(chunk)
                    self._download_progress(state)
                else:
                    if len(state['body']) + len(chunk) > 2 * 1024 * 1024: raise CloudError('云服务响应超过限制。')
                    state['body'].extend(chunk)
            if reply.bytesAvailable() and not state['drain_scheduled']:
                state['drain_scheduled']=True
                def resume():
                    if key not in self._requests:return
                    state['drain_scheduled']=False;self._drain(key)
                disk_full=(state['writer'] is not None and state['writer'].capacity()==0)
                QTimer.singleShot(DISK_BACKPRESSURE_RETRY_MS if disk_full else 0,resume)
        except Exception as error:
            self._finish(key, error=error if isinstance(error, CloudError) else CloudError('无法保存同步文件。'))

    def _download_writer(self,key,state):
        if state['writer'] is None:
            try:writer=DownloadWriter(state['destination'],key,self,priority=state['disk_priority'])
            except queue.Full:raise CloudError('本地文件保存队列繁忙，请稍后重试。',code='DOWNLOAD_QUEUE_BUSY')
            state['writer']=writer
            self._writers.add(writer)
            def completed(result):
                self._writers.discard(writer)
                current=self._requests.get(key)
                if current is state:
                    state['writer_result']=result;state['writer_completed']=True
                    if state['deferred_error'] is not None:self._finish(key,error=state['deferred_error'])
                    elif result and result.get('code')=='cancelled':
                        self._finish(key,error=CloudError('同步操作已取消。',code='cancelled'))
                    elif result and result.get('code')=='DOWNLOAD_SAVE_FAILED':
                        self._finish(key,CloudError('无法保存云端文件，请检查保存位置或文件占用。',code='DOWNLOAD_SAVE_FAILED',details=result))
                    elif state['writer_finishing']:self._finish(key)
                writer.deleteLater()
            writer.finished.connect(completed,Qt.ConnectionType.QueuedConnection)
        return state['writer']

    def _finish(self, key, error=None):
        state = self._requests.get(key)
        if state is None: return
        if state['deferred_error'] is not None:
            if not state['writer_completed']:return
            error=state['deferred_error']
        if error is not None and state['writer'] is not None and not state['writer_completed']:
            # Do not confirm cancellation while an older disk commit could
            # still publish. This is asynchronous: Qt remains responsive.
            state['deferred_error']=error;state['writer'].cancel();state['timer'].stop()
            if state['connect_timer'] is not None:state['connect_timer'].stop()
            if not state['reply'].isFinished():state['reply'].abort()
            return
        if error is None:
            self._drain(key)
            state = self._requests.get(key)
            if state is None: return
            if state['reply'].bytesAvailable():
                QTimer.singleShot(10, lambda: self._finish(key)); return
            status=int(state['reply'].attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0)
            if status==200 and state['destination'] is not None and state['writer_result'] is None:
                if not state['writer_finishing']:
                    state['writer_finishing']=True
                    expected=state['expected'] or {}
                    digest=expected.get('sha256') or bytes(state['reply'].rawHeader('X-Content-SHA256')).decode('ascii','replace')
                    try:self._download_writer(key,state).finish(expected.get('size',0),digest)
                    except CloudError as problem:self._finish(key,error=problem)
                return
        self._requests.pop(key, None)
        state['timer'].stop(); state['timer'].deleteLater()
        if state['connect_timer'] is not None:state['connect_timer'].stop();state['connect_timer'].deleteLater()
        reply = state['reply']
        status = int(reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) or 0)
        result = None
        phase = 'response'
        try:
            if error is not None: raise error
            if status==0 and reply.error()!=QNetworkReply.NetworkError.NoError:
                problem=reply.error()
                text=('服务地址无法解析' if problem==QNetworkReply.NetworkError.HostNotFoundError else
                      '系统代理不可用' if problem in (QNetworkReply.NetworkError.ProxyConnectionRefusedError,QNetworkReply.NetworkError.ProxyConnectionClosedError,QNetworkReply.NetworkError.ProxyNotFoundError,QNetworkReply.NetworkError.ProxyTimeoutError) else
                      'TLS 加密连接失败，请检查系统时间和证书' if problem==QNetworkReply.NetworkError.SslHandshakeFailedError else '网络连接失败')
                raise CloudError('无法连接云同步服务：'+text+'。',code='NETWORK_UNREACHABLE')
            # A proxy can close an HTTP response after delivering every byte
            # of the original. For downloads, the expected length and SHA-256
            # below decide whether the file is complete; Qt's socket error
            # alone must not turn verified content into a retry.
            if status == 200 and state['destination'] is not None:
                phase = 'download_verify'
                saved=state['writer_result'] or {}
                if saved.get('code'):
                    code=saved['code']
                    message=('下载连接中断，正在恢复。' if code=='DOWNLOAD_TRUNCATED' else
                        '云端下载响应缺少有效校验信息，正在重试。' if code=='DOWNLOAD_HEADER_INVALID' else
                        '下载内容校验不一致，正在重新获取该分块。')
                    raise CloudError(message,status,code,details=saved)
                result=({'path':saved['path'],'sha256':saved['sha256']}
                        if state['expected'].get('with_digest') else saved['path'])
            else:
                response_body = bytes(state['body'])
                if status in (429, 503, 1027) and b'1027' in response_body and b'cloudflare' in response_body.lower():
                    now = time.time()
                    raise CloudError('云同步免费请求额度今日已用完。', status, 'PLATFORM_QUOTA',
                                     {'error': {'retry_after': int(86400 - now % 86400) + 1}})
                if status in (403,502,503,504) and response_body.lstrip().startswith(b'<'):
                    raise CloudError('云服务入口暂时不可用，已准备备用连接。',status,'NETWORK_UNREACHABLE')
                try: parsed = json.loads(state['body'].decode('utf8')) if state['body'] else {}
                except (UnicodeError,ValueError): raise CloudError('云同步服务返回了无效响应。',status)
                if status not in (200,201,202,204):
                    problem = parsed.get('error', {}) if isinstance(parsed,dict) else {}
                    if isinstance(problem,str): problem = {'message':problem}
                    if not isinstance(problem,dict): problem = {}
                    raise CloudError(problem.get('message') or '云同步请求失败，请稍后重试。',status,problem.get('code',''),parsed)
                if not isinstance(parsed,dict) or parsed.get('schema_version') != 1:
                    raise CloudError('云同步服务版本不匹配。',status)
                # A fully decoded protocol response is useful even if a
                # proxy closes the socket before Qt sees normal EOF. Invalid
                # or incomplete JSON still fails above and is retried.
                result = parsed
        except Exception as problem:
            if isinstance(problem,CloudError):
                error = problem
            else:
                # OS exception strings can include a private local path. Keep
                # diagnostics useful without carrying paths or credentials.
                details = {'phase':phase,'cause':type(problem).__name__}
                import traceback
                frames=traceback.extract_tb(problem.__traceback__)
                if frames:details['location']=Path(frames[-1].filename).name+':'+str(frames[-1].lineno)
                if isinstance(problem,OSError) and isinstance(problem.errno,int):
                    details['errno'] = problem.errno
                error = (CloudError('无法保存云端文件，请检查保存位置或文件占用。',status,
                                    'DOWNLOAD_SAVE_FAILED',details)
                         if isinstance(problem,OSError) and state['destination'] is not None else
                         CloudError('云同步处理失败，稍后会自动重试。',status,
                                    'CLIENT_PROCESSING_ERROR',details))
        finally:
            if not reply.isFinished(): reply.abort()
            reply.deleteLater()
            if state['source_file'] is not None:
                state['source_file'].close()
                state['source_file'].deleteLater()
            if state['writer'] is not None and not state['writer_completed']:
                state['writer'].cancel()
        if status == 401 and state['auth_token'] and state['auth_token'] == self.token and not self._closed:
            self.unauthorized.emit()
        if error is not None:
            from network_diagnostics import record_event
            record_event(self.diagnostics_dir,'cloud','request',getattr(error,'code','') or 'REQUEST_FAILED',status,details=getattr(error,'details',None))
        if ((state['route_retry'] or len(CLOUD_ORIGINS)>1 and state['origin'] in CLOUD_ORIGINS)
                and not self._closed and error is not None and getattr(error,'code','')=='NETWORK_UNREACHABLE'):
            # Slots can cancel/close synchronously while the new entrance is
            # announced. Keep the original key cancellable throughout handoff.
            self._handoffs[key]=state
            if state['route_retry'] and self._proxy_profile==state['proxy_profile']:
                self.prefers_direct=not state['direct_route']
            elif not state['route_retry'] and self.origin==state['origin']:
                self.origin=CLOUD_ORIGINS[(CLOUD_ORIGINS.index(self.origin)+1)%len(CLOUD_ORIGINS)]
                self.origin_changed.emit(self.origin)
            self._handoffs.pop(key,None)
            if self._closed or state.get('cancelled'):return
            remaining=max(0,state['budget']-round((time.monotonic()-state['started'])*1000))
            before_connect=reply.error() in (QNetworkReply.NetworkError.HostNotFoundError,QNetworkReply.NetworkError.ConnectionRefusedError,
                QNetworkReply.NetworkError.ProxyConnectionRefusedError,QNetworkReply.NetworkError.ProxyNotFoundError,
                QNetworkReply.NetworkError.ProxyTimeoutError,QNetworkReply.NetworkError.ProxyAuthenticationRequiredError,QNetworkReply.NetworkError.SslHandshakeFailedError)
            # A timeout/closed connection is ambiguous for mutations. Only
            # idempotent reads or a definitive pre-HTTP failure can replay.
            if (state['retry'] is not None and remaining>0
                    and (state['method'] in ('GET','HEAD') or state['sent'] is False and before_connect)
                    and (state['auth_token'] is None or state['auth_token']==self.token)):
                def done(result,problem):
                    self._fallback_aliases.pop(key,None)
                    if not self._closed:state['callback'](result,problem)
                self._fallback_aliases[key]=state['retry'](remaining,done)
                return
        if not self._closed: state['callback'](result,error)

    def cancel(self, key):
        if key in self._translation_waiters:
            self._fail_translation_route(key,CloudError('同步操作已取消。',code='cancelled'))
            return
        handoff=self._handoffs.pop(key,None)
        if handoff is not None:
            handoff['cancelled']=True
            if not self._closed:handoff['callback'](None,CloudError('同步操作已取消。',code='cancelled'))
            return
        alias=self._fallback_aliases.pop(key,None)
        if alias is not None:self.cancel(alias);return
        pending=self._deferred.pop(key,None)
        if pending is not None:
            if not self._closed:pending[0](None,CloudError('同步操作已取消。',code='cancelled'))
            return
        self._finish(key, CloudError('同步操作已取消。',code='cancelled'))

    def cancel_all(self):
        for key in (*self._handoffs,*self._fallback_aliases,*self._requests,*self._deferred,*self._translation_waiters): self.cancel(key)

    def close(self):
        self._closed = True
        if self._translation_lookup is not None:self._translation_lookup[1].cancel.set()
        self.cancel_all()
