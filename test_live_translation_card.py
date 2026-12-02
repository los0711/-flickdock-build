"""Synthetic editor regression coverage for the floating, incremental translator."""
import ctypes
import sys
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QEnterEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QWidget

from live_translation import (CARD_INITIAL_WIDTH, CARD_MIN_HEIGHT, CARD_REBOUND_MAX_PX,
    CARD_REBOUND_PEAK_TIME, EDITOR_TOOLBAR_HEIGHT, FOOTER_HEIGHT, LiveEditorTranslation,
    LiveTranslationCard, fit_card)
from live_translation_draft import LiveDraft
from live_translation_editor import (EditorSelection, EditorState, _application_scope, _draft_text,
    _automation, _is_mac_document_address, _is_web_document, _sample_windows_selection, _windows_draft,
    _windows_has_generated_placeholder, _windows_web_context)
from live_translation_motion import LiveTranslationMark, LiveTranslationNotice
from native_ui_common import colors
from translator_store import TranslatorStore
import ui_theme


def complete(request, *texts):
    _, data, finish = request
    rows = data['units']
    assert len(rows) == len(texts)
    result = [dict(id=row['id'], text=text) for row, text in zip(rows, texts)]
    finish(dict(operation='translate_units', units=result), None)


class UnitsApi(QObject):
    units_ready = Signal(int, object, str)

    def __init__(self):
        super().__init__()
        self.calls = []

    def cancel(self):
        return None

    def translate_units(self, generation, rows, target):
        self.calls.append((generation, rows, target))

    def resolve(self, *translations):
        generation, rows, _ = self.calls[-1]
        assert len(rows) == len(translations)
        translated = [dict(id=row['id'], text=text) for row, text in zip(rows, translations)]
        self.units_ready.emit(generation, {'units': translated}, '')


class Transport:
    def __init__(self):
        self.requests = []
        self.alignment_requests = []

    def request(self, method, path, finished, *, data, **kwargs):
        ticket = object()
        pending = self.alignment_requests if path == '/v1/align' else self.requests
        pending.append((ticket, data, finished))
        return ticket

    def cancel(self, ticket):
        return None


def wait_for(app, predicate, limit=1.5):
    deadline = time.monotonic() + limit
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.004)
    return predicate()


class LiveTranslationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def test_global_translation_requires_opt_in_and_restores_the_saved_choice(self):
        from app_settings import SettingsStore
        from flickdock import ShelfManager
        with tempfile.TemporaryDirectory() as directory:
            settings = SettingsStore(directory)
            self.assertFalse(settings.live_editor_translation_enabled)
            started = []
            manager = SimpleNamespace(settings=settings, _quitting=False,
                _ensure_translator_dialog=lambda:started.append(True))
            ShelfManager._start_default_editor_translation(manager)
            self.assertEqual(started,[])
            settings.update(live_editor_translation_enabled=True)
            manager.settings = SettingsStore(directory)
            ShelfManager._start_default_editor_translation(manager)
            self.assertEqual(started,[True])
            settings.update(live_editor_translation_enabled=False)
            manager.settings = SettingsStore(directory)
            self.assertFalse(manager.settings.live_editor_translation_enabled)
            ShelfManager._start_default_editor_translation(manager)
            self.assertEqual(started,[True])

    def test_document_apps_are_excluded_without_a_chat_allowlist(self):
        for platform, identifier in (
            ('win32', r'C:\Office\WINWORD.EXE'), ('win32', 'wps.exe'),
            ('darwin', 'com.apple.iWork.Pages'), ('darwin', 'com.apple.TextEdit'),
            ('darwin', 'com.apple.Notes'), ('darwin', 'com.kingsoft.wpsoffice.writer'),
        ):
            self.assertEqual(_application_scope(platform, identifier), 'document')
        for platform, identifier in (
            ('win32', 'qq.exe'), ('win32', 'UnknownMessenger.exe'),
            ('darwin', 'org.telegram.desktop'), ('darwin', 'org.example.custom-editor'),
        ):
            self.assertEqual(_application_scope(platform, identifier), 'editor')
        self.assertEqual(_application_scope('win32', 'firefox.exe'), 'browser')
        self.assertEqual(_application_scope('darwin', 'com.apple.Safari'), 'browser')

    def test_only_document_sites_and_editor_routes_are_excluded(self):
        for address in (
            'https://docs.google.com/document/d/sample/edit',
            'https://web.kdocs.cn/l/sample', 'https://docs.qq.com/doc/sample',
            'https://www.notion.so/workspace/page', 'https://word.cloud.microsoft/',
            'https://www.office.com/launch/word', 'https://office.sharepoint.com/_layouts/15/Doc.aspx',
            'https://word-edit.officeapps.live.com/we/wordeditorframe.aspx',
        ):
            self.assertTrue(_is_web_document(address), address)
        for address in (
            None, 'https://web.whatsapp.com/', 'https://chatgpt.com/', 'https://claude.ai/chat/',
            'https://copilot.microsoft.com/', 'https://www.office.com/chat',
            'https://office.sharepoint.com/sites/home', 'https://docs.google.com.example.org/',
        ):
            self.assertFalse(_is_web_document(address), address)

    def test_cocoa_document_paths_exclude_open_files_without_excluding_chat(self):
        self.assertTrue(_is_mac_document_address('file:///Users/test/meeting%20notes.DOCX'))
        self.assertTrue(_is_mac_document_address('https://docs.google.com/document/d/example/edit'))
        self.assertFalse(_is_mac_document_address('https://web.whatsapp.com/'))
        self.assertFalse(_is_mac_document_address('https://example.test/draft.docx'))

    def test_windows_finds_document_ancestry_without_requiring_a_chat_label_or_url(self):
        class Automation:
            def __init__(self, address):
                self.address = address

            def object(self, provider, slot, *arguments):
                return 'walker' if slot == 16 else {'editor':'inner', 'inner':'tab'}.get(arguments[0])

            def read(self, provider, slot, value_type):
                return SimpleNamespace(value=50030 if provider == 'tab' else 50004)

            def pattern(self, provider, pattern, iid):
                return provider

            def string(self, provider, slot):
                return self.address

        for address, is_document in (('https://docs.google.com/document/d/test/edit', True),
                                     ('https://claude.ai/new', False), (None, False)):
            self.assertEqual(_windows_web_context(Automation(address), 'automation', 'editor', Event()),
                             (True,is_document))

    @unittest.skipUnless(sys.platform=='win32','Windows UI Automation timeouts')
    def test_windows_automation_uses_a_provider_with_live_timeouts(self):
        from live_translation_editor import _method, _INT, UIA_CONNECTION_TIMEOUT_MS, UIA_TRANSACTION_TIMEOUT_MS
        with _automation() as apartment:
            self.assertIsNotNone(apartment)
            automation,_=apartment
            for slot,limit in ((60,UIA_CONNECTION_TIMEOUT_MS),(62,UIA_TRANSACTION_TIMEOUT_MS)):
                value=ctypes.c_ulong()
                self.assertEqual(_method(automation,slot,_INT,ctypes.POINTER(ctypes.c_ulong))(
                    automation,ctypes.byref(value)),0)
                self.assertEqual(value.value,limit)

    def test_seda_selection_traverses_embedded_document_but_requires_foreground_ancestry(self):
        target=(28,100)
        class Automation:
            def __init__(self,related,protected=False):
                self.related=related
                self.protected=protected
                self.read_text=0
                self.chain=['leaf',*[f'group{i}' for i in range(12)],'document','foreground']
            def object(self,owner,slot,*args):
                if owner=='api':
                    return {7:'leaf',16:'walker',6:'foreground'}[slot]
                if owner=='walker':
                    element=args[0]
                    return self.chain[self.chain.index(element)+1] if element!='foreground' and (
                        self.related or element!='document') else None
                if owner=='pattern' and slot==5:return 'ranges'
                if owner=='ranges' and slot==4:return 'span'
                raise AssertionError((owner,slot))
            def read(self,owner,slot,value_type,*args):
                if owner=='api' and slot==3:return SimpleNamespace(value=args[0]==args[1])
                if owner=='ranges':return SimpleNamespace(value=1)
                if slot==35:return SimpleNamespace(value=self.protected and owner=='leaf')
                if slot==21:return SimpleNamespace(value=50030 if owner=='document' else 50033)
                if slot==20:return SimpleNamespace(value=200)
                raise AssertionError(slot)
            def pattern(self,owner,*args):
                self.assertIsDocument(owner)
                return 'pattern'
            def assertIsDocument(self,owner):
                assert owner=='document'
            def string(self,owner,*args):
                self.read_text+=1
                return 'Bonjour à tous'
            def runtime_id(self,owner):
                return (200,45)
        for related,protected in ((True,False),(False,False),(True,True)):
            com=Automation(related,protected)
            with patch('live_translation_editor._windows_selection_point',return_value=(80,80)):
                result=_sample_windows_selection(com,'api',None,target,Event(),(80,80))
            if related and not protected:
                self.assertEqual(result,EditorSelection((target,(200,45)),'Bonjour à tous'))
            else:
                self.assertIsNone(result)
                self.assertEqual(com.read_text,0)

    def test_windows_editor_uses_editable_value_to_discard_placeholder_ranges(self):
        prompt = '有什么可以帮你？'
        document, editor, value = 'document', 'editor', 'value'
        cases = (
            (prompt, '', None, (0, 0), ''),
            (prompt, None, prompt, (0, 0), ''),
            (prompt, None, prompt, (3, 3), ''),
            (prompt + '\r\n', None, prompt, None, ''),
            ('Type\u2060 a\r\n message…', None, 'Type a message…', (6, 6), ''),
            (prompt + '\n真实草稿', '真实草稿', prompt, (4, 4), '真实草稿'),
            ('', '真实草稿', prompt, (4, 4), '真实草稿'),
            ('真实草稿', None, prompt, (4, 4), '真实草稿'),
            (prompt, prompt, prompt, (len(prompt), len(prompt)), prompt),
            ('\u200b \r\n\ufeff', None, None, None, ''),
        )
        for shown, actual, hint, selection, expected in cases:
            with self.subTest(shown=shown, actual=actual, hint=hint, selection=selection):
                fields = {(document, 12): shown, (value, 4): actual, (editor, 31): hint}
                com = SimpleNamespace(string=lambda owner, slot, *_: fields[owner, slot])
                with patch('live_translation_editor._windows_selection', return_value=selection):
                    self.assertEqual(_windows_draft(com, editor, value, 'pattern', document),
                                     (expected, selection if expected else None))

    def test_mac_placeholder_metadata_preserves_real_input_and_offsets(self):
        self.assertEqual(_draft_text(' Type a message.\n', (0, 0), lambda: 'Type a message.'), '')
        original = ' Type a message.\n'
        self.assertEqual(_draft_text(original, (16, 16), lambda: 'Type a message.'), original)
        self.assertEqual(_draft_text(' 你好 ', None, lambda: '有什么可以帮你？'), ' 你好 ')

    def test_focusing_and_clearing_a_placeholder_only_draft_keeps_the_card_hidden(self):
        bounds = (60, 150, 570, 110)
        hint = '有什么可以帮你？'
        transport = Transport()
        observed = [hint, (0, 0)]

        def probe(_cancel):
            text, selection = observed
            return EditorState(('composer',), bounds, _draft_text(text, selection, lambda: hint), selection)

        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            live = LiveEditorTranslation(transport, store, probe=probe)
            try:
                with patch('live_translation._editor_geometry', side_effect=lambda bounds: (QRect(*bounds), self.app.primaryScreen())):
                    live.start('en')
                    self.assertTrue(wait_for(self.app, lambda: live.editor is not None))
                    self.assertEqual(live.editor.text, '')
                    self.assertFalse(live.card.isVisible())
                    self.assertEqual(transport.requests, [])
                    observed[:] = ['你好。', (3, 3)]
                    self.assertTrue(wait_for(self.app, lambda: len(transport.requests) == 1))
                    self.assertTrue(wait_for(self.app, live.card.isVisible))
                    observed[:] = [hint, (0, 0)]
                    self.assertTrue(wait_for(self.app, lambda: live.editor.text == '' and not live.card.isVisible()))
                    complete(transport.requests[0], 'Hello.')
                    self.app.processEvents()
                    self.assertFalse(live.card.isVisible())
                    self.assertEqual(len(transport.requests), 1)
            finally:
                live.stop()
                live.pool.waitForDone(1000)
                live.card.close()
                store.close()

    def test_codex_generated_prompt_is_hidden_until_the_empty_paragraph_decoration_is_removed(self):
        bounds = (60, 150, 570, 110)
        phrase = '请描述你要做的事。'
        transport = Transport()
        classes = {'editor': 'ProseMirror', 'paragraph': 'placeholder before:composer-placeholder'}
        children = {('api', 16): 'walker', ('walker', 4, 'editor'): 'paragraph'}
        com = SimpleNamespace(string=lambda node, slot: classes[node],
                              object=lambda *args: children.get(args))

        def probe(cancel):
            empty = _windows_has_generated_placeholder(com, 'api', 'editor', cancel)
            return EditorState(('composer',), bounds, '' if empty else phrase)

        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            live = LiveEditorTranslation(transport, store, probe=probe)
            try:
                with patch('live_translation._editor_geometry', return_value=(QRect(*bounds), self.app.primaryScreen())):
                    live.start('en')
                    self.assertTrue(wait_for(self.app, lambda: live.editor is not None))
                    self.assertEqual(live.editor.text, '')
                    self.assertEqual(transport.requests, [])
                    classes['paragraph'] = ''
                    self.assertTrue(wait_for(self.app, lambda: len(transport.requests) == 1))
                    self.assertTrue(wait_for(self.app, live.card.isVisible))
                    classes['paragraph'] = 'placeholder before:composer-placeholder'
                    self.assertTrue(wait_for(self.app, lambda: live.editor.text == '' and not live.card.isVisible()))
                    self.assertEqual(len(transport.requests), 1)
            finally:
                live.stop()
                live.pool.waitForDone(1000)
                live.card.close()
                store.close()

    def test_append_sends_only_the_new_sentence(self):
        api = UnitsApi()
        draft = LiveDraft(api)
        self.addCleanup(draft.reset)
        draft.edit('你好。预算已确认。', immediate=True)
        api.resolve('Hello.', 'The budget is approved.')
        draft.edit('你好。预算已确认。周五出货。', immediate=True)
        self.assertEqual(api.calls[-1][1], [{'id': '2', 'text': '周五出货。', 'before': '', 'after': ''}])
        api.resolve('We ship on Friday.')
        self.assertEqual(draft.result, 'Hello. The budget is approved. We ship on Friday.')

    def test_long_draft_is_translated_incrementally(self):
        api = UnitsApi()
        draft = LiveDraft(api)
        self.addCleanup(draft.reset)
        original = '会议纪要的详细内容。' * 215
        self.assertGreater(len(original), 2000)
        draft.edit(original, immediate=True)
        for _ in range(2):
            rows = api.calls[-1][1]
            api.resolve(*('Meeting notes.' for _ in rows))
        self.assertTrue(draft.ready)
        draft.edit(original + '请回复。', immediate=True)
        self.assertEqual(api.calls[-1][1], [{'id': '215', 'text': '请回复。', 'before': '', 'after': ''}])
        api.resolve('Please reply.')
        self.assertTrue(draft.ready)

    def test_editing_the_middle_reuses_both_neighbors(self):
        api = UnitsApi()
        draft = LiveDraft(api)
        self.addCleanup(draft.reset)
        draft.edit('你好。预算已确认。周五出货。', immediate=True)
        api.resolve('Hello.', 'The budget is approved.', 'We ship on Friday.')
        draft.edit('你好。预算还在审批。周五出货。', immediate=True)
        self.assertEqual(api.calls[-1][1], [
            {'id': '1', 'text': '预算还在审批。', 'before': '你好。', 'after': '周五出货。'}])
        api.resolve('The budget is pending.')
        self.assertEqual(draft.result, 'Hello. The budget is pending. We ship on Friday.')

    def test_burst_is_coalesced_and_superseded_result_is_never_shown(self):
        api = UnitsApi()
        draft = LiveDraft(api)
        self.addCleanup(draft.reset)
        for text in ('你', '你好', '你好。'):
            draft.edit(text)
        self.assertEqual(api.calls, [])
        self.assertTrue(wait_for(self.app, lambda: len(api.calls) == 1))
        self.assertEqual(api.calls[-1][1][0]['text'], '你好。')
        draft.edit('你好！', immediate=True)
        self.assertEqual(len(api.calls), 1)
        api.resolve('Stale text.')
        self.assertEqual(draft.result, '')
        self.assertEqual(len(api.calls), 2)
        api.resolve('Hello!')
        self.assertTrue(draft.ready)
        self.assertEqual(draft.result, 'Hello!')

    def test_clearing_immediately_invalidates_in_flight_preview(self):
        api = UnitsApi()
        draft = LiveDraft(api)
        self.addCleanup(draft.reset)
        draft.edit('你好。', immediate=True)
        draft.edit('')
        api.resolve('Late greeting.')
        self.assertEqual(draft.result, '')
        self.assertFalse(draft.ready or draft.loading)

    def test_settled_rewrite_replaces_a_slow_obsolete_request(self):
        api = UnitsApi()
        draft = LiveDraft(api)
        self.addCleanup(draft.reset)
        draft.edit('请安排周一开会。', immediate=True)
        old_generation, _, _ = api.calls[0]
        draft.edit('下个月我们去上海。')
        self.assertEqual(len(api.calls), 1)
        self.assertTrue(wait_for(self.app, lambda: len(api.calls) == 2))
        self.assertEqual(api.calls[1][1][0]['text'], '下个月我们去上海。')
        api.units_ready.emit(old_generation, {'units': [{'id': '0', 'text': 'Old draft.'}]}, '')
        self.assertEqual(draft.result, '')
        api.resolve('We are going to Shanghai next month.')
        self.assertTrue(draft.ready)

    def test_insert_does_not_wait_for_an_outstanding_focus_read(self):
        from threading import Event

        bounds = (60, 150, 570, 110)
        editor = EditorState(('chat',), bounds, '明天见。')
        read_started, release_read, inserted = Event(), Event(), Event()

        def probe(cancel, *, expected=None, insertion=None):
            if insertion is not None:
                if not cancel.is_set() and expected == editor and insertion == 'See you tomorrow.':
                    inserted.set()
                    return True
                return False
            read_started.set()
            release_read.wait(2)
            return None

        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            transport = Transport()
            live = LiveEditorTranslation(transport, store, probe=probe)
            try:
                live.start('en')
                self.assertTrue(read_started.wait(1))
                live.editor = editor
                live.draft.edit(editor.text, immediate=True)
                complete(transport.requests[-1], 'See you tomorrow.')
                live._insert()
                self.assertTrue(wait_for(self.app, inserted.is_set, limit=.5))
                self.assertFalse(release_read.is_set())
            finally:
                release_read.set()
                live.stop()
                live.pool.waitForDone(1000)
                live.card.close()
                store.close()

    def test_timed_out_editor_probe_recovers_and_rejects_late_snapshot(self):
        bounds=(60,150,570,110)
        released,entered=Event(),Event()
        old=EditorState(('old',),bounds,'过期文字。')
        current=EditorState(('current',),bounds,'当前输入。')
        def probe(cancel):
            if not entered.is_set():
                entered.set()
                released.wait(3)
                return old
            return current
        with tempfile.TemporaryDirectory() as directory:
            store=TranslatorStore(directory,autoload=False)
            transport=Transport()
            with patch.object(LiveEditorTranslation,'PROBE_TIMEOUT_MS',80):
                live=LiveEditorTranslation(transport,store,probe=probe)
            try:
                live.start('en')
                self.assertTrue(wait_for(self.app,entered.is_set))
                self.assertTrue(wait_for(self.app,lambda:live.editor is current))
                self.assertFalse(released.is_set())
                released.set()
                self.assertTrue(wait_for(self.app,lambda:len(transport.requests)==1))
                self.assertIs(live.editor,current)
                self.assertEqual(transport.requests[0][1]['units'][0]['text'],current.text)
            finally:
                released.set()
                live.stop()
                live.pool.waitForDone(1000)
                live.card.close()
                store.close()

    def test_drag_never_intersects_the_editor(self):
        area = QRect(0, 0, 1160, 740)
        editor = QRect(260, 260, 660, 130)
        for x in range(0, 1160, 16):
            for y in range(0, 740, 16):
                rect = fit_card(area, editor, QSize(400, 158), QPoint(x, y))
                self.assertTrue(area.contains(rect))
                self.assertFalse(rect.intersects(editor.adjusted(-9, -9, 9, 9)))
        self.assertTrue(fit_card(area, area, QSize(400, 158)).isEmpty())

    def test_composer_toolbar_stays_clear_on_open_and_drag(self):
        screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1100, 760))
        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            card = LiveTranslationCard(store)
            try:
                with patch('live_translation._editor_geometry', side_effect=lambda bounds: (QRect(*bounds), screen)):
                    for y in (38, 575):
                        bounds = (300, y, 490, 90)
                        editor = QRect(*bounds)
                        send = QRect(editor.right() - 20, editor.bottom() + 8, 46, 40)
                        attach = QRect(editor.left() - 22, editor.bottom() + 8, 40, 40)
                        card.drag_offset = QPoint()
                        self.assertTrue(card.set_bounds(bounds))
                        if y > 500:
                            self.assertLess(card.goal.bottom(), editor.top())
                        else:
                            self.assertGreater(card.goal.top(), send.bottom())
                        for offset in (0, 14):
                            card._place(offset)
                            for control in (send, attach):
                                self.assertFalse(card.screen_frame().intersects(control))
                        card.drag_origin = QPoint(10, 10)
                        global_pos = QPointF(send.topLeft() + card.drag_origin)
                        event = QMouseEvent(QEvent.MouseMove, QPointF(10, 10), global_pos,
                                            Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
                        self.assertTrue(card.eventFilter(card.surface, event))
                        for control in (send, attach):
                            self.assertFalse(card.screen_frame().intersects(control))
            finally:
                card.close()
                store.close()

    def test_language_tool_samples_one_finished_selection(self):
        bounds = (60, 150, 570, 110)
        field = [EditorState(('scenario',), bounds, '')]
        transport = Transport()
        samples = []
        selected = EditorSelection(('other-control',), 'Bonjour à tous')

        buttons = [0]

        def probe(cancel, *, sample=False, at_pointer=False):
            if sample:
                samples.append(at_pointer)
                return selected
            return field[0]

        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            live = LiveEditorTranslation(transport, store, probe=probe)
            try:
                with patch('live_translation.content_language', return_value='fr'), \
                        patch('live_translation.mouse_buttons_mask', side_effect=lambda: buttons[0]), \
                        patch('live_translation.sample_pointer_position', return_value=(680,320)):
                    live.start('en')
                    self.assertTrue(wait_for(self.app, lambda: live.editor is not None))
                    field[0] = EditorState(('scenario',), bounds, '今天有消息。')
                    self.assertTrue(wait_for(self.app, lambda: len(transport.requests) == 1))
                    complete(transport.requests[-1], 'There is news today.')
                    self.assertTrue(wait_for(self.app, live.card.isVisible))
                    live.card.sample.setChecked(True)
                    live._toggle_sample()
                    self.assertEqual(samples, [])
                    buttons[0] = 1
                    self.assertTrue(wait_for(self.app, lambda: live._sample_pressed))
                    buttons[0] = 0
                    self.assertTrue(wait_for(self.app, lambda: live.draft.target == 'fr'))
                    self.assertFalse(live.card.sample.isChecked())
                    self.assertEqual(samples, [(680,320)])
                    self.assertTrue(live.card.isVisible())
                    self.assertEqual(live.card.result.toPlainText(), 'There is news today.')
                    self.assertFalse(live.card.insert.isEnabled())
                    self.assertEqual(len(transport.requests), 2)
                    sampled_field = EditorState(('other-control',), bounds, 'Bonjour à tous')
                    field[0] = sampled_field
                    with patch.object(live.card,'withdraw',wraps=live.card.withdraw) as withdraw, \
                            patch.object(live,'_observed',wraps=live._observed) as observed:
                        self.assertTrue(wait_for(self.app, lambda: any(
                            call.args[0] is sampled_field for call in observed.call_args_list)))
                        withdraw.assert_not_called()
                        self.assertEqual(live.editor.identity, ('scenario',))
                    field[0] = None
                    live._language_focus_grace = time.monotonic() - .05
                    self.assertTrue(wait_for(self.app, lambda: live._language_focus_grace > time.monotonic()))
                    self.assertTrue(live.card.isVisible())
                    complete(transport.requests[-1], 'Il y a des nouvelles aujourd’hui.')
                    self.assertTrue(live.draft.ready)
                    self.assertTrue(live.card.isVisible())
                    self.assertEqual(live.card.result.toPlainText(), 'Il y a des nouvelles aujourd’hui.')
                    field[0] = EditorState(('scenario',), bounds, '')
                    self.assertTrue(wait_for(self.app, lambda: not live.card.isVisible()))
            finally:
                live.stop()
                live.pool.waitForDone(1000)
                live.card.close()
                store.close()

    def test_card_moves_from_editor_then_unfolds_and_grows_without_resizing_host(self):
        screen=SimpleNamespace(availableGeometry=lambda:QRect(0,0,1120,760))
        with tempfile.TemporaryDirectory() as directory:
            store=TranslatorStore(directory,autoload=False)
            try:
                for y in (49,580):
                    with self.subTest(y=y), patch('live_translation.reduced_motion',return_value=False), \
                            patch('live_translation._editor_geometry',side_effect=lambda bounds:(QRect(*bounds),screen)):
                        card=LiveTranslationCard(store)
                        try:
                            bounds=(280,y,520,65)
                            card.result.setPlainText('Sample.')
                            self.assertTrue(card.set_bounds(bounds,'测试'))
                            card.present()
                            flight=card._flight
                            self.assertTrue(flight.isVisible())
                            self.assertTrue(flight.windowFlags() & Qt.WindowTransparentForInput)
                            self.assertFalse(card.isVisible())
                            origin=flight.frame.translated(flight.x(),flight.y())
                            destination=flight.destination
                            self.assertTrue(QRectF(QRect(*bounds)).contains(origin))
                            self.assertEqual(origin.size(),destination.size())
                            self.assertFalse(destination.intersects(QRectF(card.obstacle)))
                            flight.motion.setCurrentTime(flight.motion.duration()//2)
                            middle=flight.frame.translated(flight.x(),flight.y())
                            self.assertLess(abs(middle.y()-destination.y()),abs(origin.y()-destination.y()))
                            self.assertLess((middle.y()-destination.y())*(destination.y()-origin.y()),0)
                            self.assertFalse(card.isVisible())
                            flight.motion.setCurrentTime(round(flight.motion.duration()*CARD_REBOUND_PEAK_TIME))
                            peak=flight.frame.translated(flight.x(),flight.y())
                            self.assertGreater((peak.y()-destination.y())*(destination.y()-origin.y()),0)
                            self.assertLessEqual(abs(peak.y()-destination.y()),CARD_REBOUND_MAX_PX)
                            flight.motion.setCurrentTime(flight.motion.duration())
                            self.assertFalse(flight.isVisible())
                            self.assertTrue(card.isVisible())
                            motion=card._shape_motion
                            self.assertEqual(motion.state(),motion.Running)
                            start=card._shape_layer.frame
                            self.assertEqual(start.width(),CARD_MIN_HEIGHT)
                            self.assertEqual(start.height(),CARD_MIN_HEIGHT)
                            edge='bottom' if card._above_editor() else 'top'
                            self.assertEqual(getattr(start,edge)(),getattr(QRectF(card.surface.geometry()),edge)())
                            host=card.screen_frame()
                            self.assertEqual(start.translated(host.x(),host.y()),destination)
                            motion.setCurrentTime(motion.duration()//2)
                            self.assertGreater(card._shape_layer.frame.width(),start.width())
                            self.assertLess(card._shape_layer.frame.width(),CARD_INITIAL_WIDTH)
                            motion.setCurrentTime(motion.duration())
                            self.assertEqual(card.surface.width(), CARD_INITIAL_WIDTH)
                            self.assertFalse(card._shape_layer.isVisible())
                            text=('A much longer translation that fits better when the card has more room. '*4+'\n')*3
                            card.result.setPlainText(text)
                            self.assertTrue(card.set_bounds(bounds,text))
                            self.assertEqual(motion.state(),motion.Running)
                            motion.setCurrentTime(motion.duration())
                            self.assertGreater(card.surface.width(),CARD_INITIAL_WIDTH)
                            self.assertGreater(card.surface.height(),CARD_MIN_HEIGHT)
                            self.assertEqual(card.screen_frame(),host)
                            self.assertFalse(host.intersects(QRect(*bounds)))
                            card.result.setPlainText('Short again.')
                            self.assertTrue(card.set_bounds(bounds,'短句'))
                            motion.setCurrentTime(motion.duration()//2)
                            self.assertGreater(card._shape_layer.frame.width(),CARD_INITIAL_WIDTH)
                            motion.setCurrentTime(motion.duration())
                            self.assertEqual(card.surface.width(),CARD_INITIAL_WIDTH)
                        finally:
                            card.close()
            finally:
                store.close()

    def test_first_reveal_has_no_full_card_flash_or_second_expansion(self):
        screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1120, 760))
        bounds = (190, 115, 480, 65)
        text = 'A long translation that would previously expand again after reaching the half-width stop. ' * 3
        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            card = LiveTranslationCard(store)
            presentation = []
            card.arrived.connect(lambda: presentation.append((card.surface.isHidden(), card._shape_layer.isVisible())))
            try:
                with patch('live_translation.reduced_motion', return_value=False), \
                        patch('live_translation._editor_geometry', return_value=(QRect(*bounds), screen)):
                    card.result.setPlainText('Short text')
                    self.assertTrue(card.set_bounds(bounds))
                    card.present()
                    flight = card._flight.motion
                    flight.setCurrentTime(flight.duration())
                    self.assertEqual(presentation, [(True, True)])
                    motion = card._shape_motion
                    intro_duration = motion.duration()
                    motion.setCurrentTime(intro_duration//2)
                    midpoint = QRectF(card._shape_layer.frame)
                    card.result.setPlainText(text)
                    self.assertTrue(card.set_bounds(bounds, text))
                    self.assertEqual(card._shape_layer.frame, midpoint)
                    self.assertEqual(motion.duration(), intro_duration-intro_duration//2)
                    motion.setCurrentTime(motion.duration())
                    self.assertGreater(card.surface.width(), CARD_INITIAL_WIDTH)
                    self.assertEqual(motion.state(), motion.Stopped)
                    self.assertFalse(card._opening_shape)
                    self.assertFalse(card._shape_layer.isVisible())
            finally:
                card.close()
                store.close()

    def test_hover_reveals_footer_below_stationary_text_and_tracks_input(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            card = LiveTranslationCard(store)
            try:
                def screen(bounds):
                    return QRect(*bounds), self.app.primaryScreen()

                with patch('live_translation._editor_geometry', side_effect=screen), \
                        patch('live_translation.reduced_motion', return_value=False), \
                        patch('native_ui_common.reduced_motion', return_value=False):
                    card.result.setPlainText('One line.')
                    first = (34, 100, 360, 36)
                    self.assertTrue(card.set_bounds(first))
                    card.present()
                    self.assertTrue(wait_for(self.app, lambda: card.isVisible() and not card._opening_shape))
                    card._set_footer(False)
                    self.assertTrue(wait_for(self.app, card.footer_clip.isHidden))
                    original_host = card.geometry()
                    original_text = card.result.geometry()
                    collapsed = card.surface.height()
                    self.assertEqual(card.width(), 620)
                    self.assertEqual(card.y(), QRect(*first).bottom() + EDITOR_TOOLBAR_HEIGHT + 11)
                    self.app.sendEvent(card, QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(10, 10)))
                    self.assertTrue(wait_for(self.app, lambda: collapsed < card.surface.height() < collapsed + FOOTER_HEIGHT))
                    self.assertTrue(wait_for(self.app, lambda: card.surface.height() == collapsed + FOOTER_HEIGHT))
                    self.assertEqual(card.geometry(), original_host)
                    self.assertEqual(card.result.geometry(), original_text)
                    self.app.sendEvent(card, QEvent(QEvent.Leave))
                    self.assertTrue(wait_for(self.app, lambda: collapsed < card.surface.height() < collapsed + FOOTER_HEIGHT))
                    self.assertTrue(wait_for(self.app, card.footer_clip.isHidden))
                    second = (first[0] + 90, first[1] + 85, *first[2:])
                    self.assertTrue(card.set_bounds(second))
                    card.present()
                    self.assertEqual(card.pos(), original_host.topLeft() + QPoint(90, 85))
                    self.assertFalse(card.geometry().intersects(QRect(*second)))
            finally:
                card.close()
                store.close()

    def test_new_translation_fades_once_without_moving_the_card(self):
        bounds=(60,105,450,120)
        field=[EditorState(('result-fade',),bounds,'这是一条测试消息。')]
        transport=Transport()
        with tempfile.TemporaryDirectory() as directory:
            store=TranslatorStore(directory,autoload=False)
            live=LiveEditorTranslation(transport,store,probe=lambda cancel:field[0])
            card=live.card
            try:
                with patch('live_translation._editor_geometry',return_value=(QRect(*bounds),self.app.primaryScreen())), \
                        patch('live_translation.reduced_motion',return_value=False):
                    live.start('en')
                    self.assertTrue(wait_for(self.app,lambda:transport.requests and card.surface.isVisible()))
                    before=card.screen_frame()
                    complete(transport.requests[-1],'A test message.')
                    motion=card._result_motion
                    if card._shape_motion.state()==card._shape_motion.Running:
                        card._shape_motion.setCurrentTime(card._shape_motion.duration())
                    self.assertEqual(motion.state(),motion.Running)
                    self.assertEqual(card.result.toPlainText(),'A test message.')
                    self.assertEqual(card.screen_frame(),before)
                    motion.setCurrentTime(motion.duration()//2)
                    alpha=card._result_effect.opacity()
                    self.assertGreater(alpha,.60)
                    self.assertLess(alpha,1.)
                    live._render()
                    self.assertEqual(card._result_effect.opacity(),alpha)
                    motion.setCurrentTime(motion.duration())
                    self.assertFalse(card._result_effect.isEnabled())
                    with patch('live_translation.reduced_motion',return_value=True):
                        card.set_result('Immediate text.',translated=True)
                        card.present()
                        self.assertEqual(motion.state(),motion.Stopped)
                        self.assertFalse(card._result_effect.isEnabled())
            finally:
                live.stop()
                live.pool.waitForDone(1000)
                card.close()
                store.close()

    def test_card_flight_retargets_from_current_position_and_cancels_on_clear(self):
        screen=SimpleNamespace(availableGeometry=lambda:QRect(0,0,1120,760))
        with tempfile.TemporaryDirectory() as directory:
            store=TranslatorStore(directory,autoload=False)
            card=LiveTranslationCard(store)
            try:
                with patch('live_translation.reduced_motion',return_value=False), \
                        patch('live_translation._editor_geometry',side_effect=lambda bounds:(QRect(*bounds),screen)):
                    self.assertTrue(card.set_bounds((100,115,440,60),'待翻译文字'))
                    card.present()
                    flight=card._flight
                    flight.motion.setCurrentTime(flight.motion.duration()//2)
                    position=flight.frame.translated(flight.x(),flight.y())
                    destination=flight.destination
                    self.assertTrue(card.set_bounds((165,115,440,60),'待翻译文字'))
                    self.assertEqual(flight.frame.translated(flight.x(),flight.y()),position)
                    self.assertNotEqual(flight.destination,destination)
                    card.withdraw(immediate=True)
                    self.assertFalse(flight.isVisible())
                    self.assertFalse(card.is_arriving())
                    self.assertFalse(card.isVisible())
                    with patch('live_translation.reduced_motion',return_value=True):
                        card.present()
                        self.assertTrue(card.isVisible())
                        self.assertFalse(flight.isVisible())
                        self.assertFalse(card._shape_layer.isVisible())
            finally:
                card.close()
                store.close()

    def test_live_card_paints_one_translucent_backdrop_in_both_themes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            previous_theme = ui_theme.current_theme()
            card = LiveTranslationCard(store)
            try:
                card._layout_surface(card.footer_motion.values)
                for theme in ('light', 'dark'):
                    with self.subTest(theme=theme):
                        ui_theme.set_theme(theme)
                        card.refresh_theme()
                        palette = colors(theme)
                        backdrop=QColor(palette['window_backdrop'])
                        backdrop.setAlphaF(.75)
                        self.assertEqual(card.surface.surface_style(), (backdrop, palette['glass_border'], 14))
                        self.assertIsNone(card.result._viewport_fill)
                        frame=card.grab(card.surface.geometry()).toImage()
                        self.assertEqual(frame.pixelColor(frame.width()//2,frame.height()//2).alpha(),backdrop.alpha())
            finally:
                card.close()
                store.close()
                ui_theme.set_theme(previous_theme)

    def test_language_sampler_uses_filled_high_contrast_accent_when_pressed_or_selected(self):
        import theme_accent

        previous_theme,previous_accent=ui_theme.current_theme(),theme_accent.current()
        with tempfile.TemporaryDirectory() as directory:
            store=TranslatorStore(directory,autoload=False)
            card=LiveTranslationCard(store)
            try:
                self.assertEqual(card.sample.glyph,'pipette-filled')
                for theme,accent in (('dark','#000000'),('light','#000000'),('dark','#E28B24')):
                    ui_theme.set_theme(theme)
                    theme_accent.set_color(accent)
                    palette=colors(theme)
                    for down,checked,surface in ((True,False,'action_pressed'),(False,True,'action')):
                        card.sample.setDown(down)
                        card.sample.setChecked(checked)
                        image=card.sample.grab().toImage()
                        self.assertEqual(image.pixelColor(16,4),QColor(palette[surface]))
                        self.assertIn(QColor(palette['on_action']),
                                      [image.pixelColor(x,y) for x in range(8,24) for y in range(8,24)])
            finally:
                card.close()
                store.close()
                theme_accent.set_color(previous_accent)
                ui_theme.set_theme(previous_theme)

    def test_follow_caret_and_selection_in_long_translation(self):
        bounds = (60, 105, 450, 120)
        samples = [EditorState(('long',), bounds, '')]
        original_sentences = [f'第 {index} 段消息。' for index in range(24)]
        source = '\n'.join(original_sentences)
        translated = [f'Translated paragraph number {index}.' for index in range(24)]
        transport = Transport()
        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            live = LiveEditorTranslation(transport, store, probe=lambda cancel: samples[0])
            try:
                with patch('live_translation._editor_geometry', return_value=(QRect(*bounds), self.app.primaryScreen())), \
                        patch('live_translation.mouse_buttons_mask', return_value=0):
                    live.start('en')
                    self.assertTrue(wait_for(self.app, lambda: live.editor is not None))
                    samples[0] = EditorState(('long',), bounds, source)
                    self.assertTrue(wait_for(self.app, lambda: len(transport.requests) == 1))
                    complete(transport.requests[-1], *translated)
                    scroll = live.card.result.verticalScrollBar()
                    self.assertTrue(wait_for(self.app, lambda: live.card.isVisible() and not live.card._opening_shape))
                    self.assertGreater(scroll.maximum(), 0)
                    self.assertEqual(scroll.value(), scroll.maximum())
                    samples[0] = EditorState(('long',), bounds, source, (0, 0))
                    self.assertTrue(wait_for(self.app, lambda: scroll.value() == 0))
                    begin = source.index(original_sentences[-1])
                    samples[0] = EditorState(('long',), bounds, source, (begin, len(source)))
                    self.assertTrue(wait_for(self.app, lambda: bool(live.card.result.extraSelections())))
                    self.assertGreater(scroll.value(), 0)
                    highlights = live.card.result.extraSelections()
                    self.assertEqual(highlights[0].cursor.selectedText(), translated[-1])
                    changed = source.replace(original_sentences[10], '第十段已更改。', 1)
                    samples[0] = EditorState(('long',), bounds, changed)
                    self.assertTrue(wait_for(self.app, lambda: len(transport.requests) == 2))
                    self.assertEqual(len(transport.requests[-1][1]['units']), 1)
                    complete(transport.requests[-1], 'Paragraph ten was updated.')
                    self.assertGreater(scroll.value(), 0)
                    self.assertLess(scroll.value(), scroll.maximum())
            finally:
                live.stop()
                live.pool.waitForDone(1000)
                live.card.close()
                store.close()

    def test_lottie_notice_is_one_shot_and_mark_loops_while_visible(self):
        parent = QWidget()
        parent.resize(600, 540)
        parent.show()
        notice = LiveTranslationNotice(parent)
        marker = LiveTranslationMark(parent)
        with patch('live_translation_motion.reduced_motion', return_value=False):
            notice.present()
            self.assertTrue(notice.isVisible())
            self.assertTrue(wait_for(self.app, lambda: not notice.isVisible(), limit=2.2))
            self.assertFalse(notice.pulse.isActive())
            marker.set_running(True)
            self.assertEqual(marker.repeat.interval(), 3000)
            self.assertTrue(marker.repeat.isActive())
            first = marker.started
            self.assertTrue(wait_for(self.app, lambda: marker.started is not None and marker.started != first, limit=3.4))
            marker.set_running(False)
            self.assertFalse(marker.repeat.isActive() or marker.pulse.isActive())
        parent.close()

    def test_popup_after_typing_clears_and_inserts_without_a_clipboard_call(self):
        bounds = (60, 150, 570, 110)
        fixture = [EditorState(('test-editor',), bounds, 'Existing text')]
        inserted = []

        def probe(cancel, *, expected=None, insertion=None):
            if cancel.is_set():
                return None
            if insertion is not None:
                if expected != fixture[0]:
                    return False
                inserted.append(insertion)
                fixture[0] = EditorState(('test-editor',), bounds, insertion)
                return True
            return fixture[0]

        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            transport = Transport()
            live = LiveEditorTranslation(transport, store, probe=probe)
            try:
                with patch('live_translation._editor_geometry', return_value=(QRect(*bounds), self.app.primaryScreen())):
                    live.start('en')
                    self.assertTrue(wait_for(self.app, lambda: live.editor is not None))
                    self.assertFalse(live.card.isVisible())
                    self.assertEqual(transport.requests, [])
                    fixture[0] = EditorState(('test-editor',), bounds, '这是新消息。')
                    self.assertTrue(wait_for(self.app, live.card.isVisible))
                    self.assertTrue(wait_for(self.app, lambda: bool(transport.requests)))
                    _, data, finish = transport.requests[-1]
                    self.assertEqual(data['units'][0]['text'], '这是新消息。')
                    self.assertTrue(live.card.geometry().intersected(QRect(*bounds)).isEmpty())
                    finish(dict(operation='translate_units', units=[dict(id='0', text='This is a new message.')]), None)
                    self.assertTrue(live.card.insert.isEnabled())
                    self.assertTrue(live.card.handle.isHidden())
                    self.assertFalse(hasattr(live.card.result, '_flickdock_edge_fade'))
                    self.assertEqual(live.card.result.verticalScrollBar().maximum(), 0)
                    self.assertLessEqual(live.card.surface.height(), 64)
                    completed_editor = fixture[0]
                    fixture[0] = None
                    self.assertTrue(wait_for(self.app, lambda: not live.card.isVisible()))
                    fixture[0] = completed_editor
                    self.assertTrue(wait_for(self.app, live.card.isVisible))
                    self.assertEqual(live.card.result.toPlainText(), 'This is a new message.')
                    self.assertEqual(len(transport.requests), 1)
                    live.card._set_footer(True)
                    self.assertTrue(wait_for(self.app, lambda: live.card.footer_clip.height() == FOOTER_HEIGHT))
                    live.card._choose_target()
                    self.assertTrue(live.card.popup.isVisible())
                    self.assertTrue(live.card.popup.windowFlags() & Qt.WindowStaysOnTopHint)
                    self.assertFalse(live.card.popup.geometry().intersects(QRect(*bounds)))
                    live.card.popup.hide()
                    live.card.insert.click()
                    self.assertTrue(wait_for(self.app, lambda: bool(inserted)))
                    self.assertEqual(inserted, ['This is a new message.'])
                    self.assertTrue(wait_for(self.app, lambda: not live.card.isVisible() and live.editor == fixture[0]))
                    fixture[0] = EditorState(('test-editor',), bounds, '再试一次。')
                    self.assertTrue(wait_for(self.app, live.card.isVisible))
                    fixture[0] = EditorState(('test-editor',), bounds, '')
                    self.assertTrue(wait_for(self.app, lambda: not live.card.isVisible()))
                    self.assertFalse(live.draft.ready)
            finally:
                live.stop()
                live.pool.waitForDone(1000)
                live.card.close()
                store.close()

    def test_live_language_picker_stays_open_through_arrival_and_incoming_text(self):
        from PySide6.QtTest import QTest

        screen = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1120, 760))
        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            card = LiveTranslationCard(store)
            picker = card.popup
            chosen = []
            picker.selected.connect(chosen.append)
            try:
                with patch('live_translation._editor_geometry', side_effect=lambda bounds: (QRect(*bounds), screen)), \
                        patch('live_translation.reduced_motion', return_value=True), \
                        patch('native_ui_common.reduced_motion', return_value=False), \
                        patch('dropdown_motion.QGuiApplication') as platform:
                    platform.platformName.return_value = 'windows'
                    bounds = (150, 120, 500, 65)
                    card.result.setPlainText('Short translation.')
                    self.assertTrue(card.set_bounds(bounds))
                    card.present()
                    card._set_footer(True)
                    original_width = card.surface.width()
                    QTest.mouseClick(card.language, Qt.LeftButton)
                    self.assertTrue(picker.isVisible())
                    motion = picker._dropdown_motion
                    self.assertTrue(wait_for(self.app, lambda: not motion.snapshot.isNull()))
                    self.assertFalse(motion.presentation.isWindow())
                    self.assertIs(motion.presentation.parentWidget(), picker)

                    text = 'A longer translation with enough words to expand the card after closing its menu. ' * 4
                    card.result.setPlainText(text)
                    self.assertTrue(card.set_bounds(bounds, text))
                    self.assertEqual(card.surface.width(), original_width)
                    self.assertTrue(wait_for(self.app, motion.presentation.isHidden))
                    self.assertTrue(picker.isVisible())
                    picker.search.setText('日语')
                    self.assertEqual(picker.list.count(), 1)
                    row = picker.list.visualItemRect(picker.list.item(0))
                    QTest.mouseClick(picker.list.viewport(), Qt.LeftButton, pos=row.center())
                    self.assertEqual(chosen, ['ja'])
                    self.assertFalse(picker.isVisible())
                    self.assertIsNone(motion.presentation)
                    self.assertTrue(wait_for(self.app, lambda: card.surface.width() > original_width))
            finally:
                card.close()
                store.close()

    @patch('native_ui_common.reduced_motion', return_value=False)
    @patch('dropdown_motion.QGuiApplication')
    @patch('platform_native.CocoaNonActivatingHost')
    def test_hosted_language_picker_animates_inside_its_only_window(self, host, _platform, _motion):
        from PySide6.QtTest import QTest
        from translator_widgets import LanguagePopup

        _platform.platformName.return_value='cocoa'
        anchor = QWidget()
        anchor.show()
        anchor_bounds = QRect(300, 400, 100, 32)
        with tempfile.TemporaryDirectory() as directory:
            store = TranslatorStore(directory, autoload=False)
            popup = LanguagePopup(store)
            motion = popup._dropdown_motion
            codes = []
            popup.selected.connect(codes.append)
            try:
                with patch.object(popup, 'setWindowOpacity', wraps=popup.setWindowOpacity) as opacity:
                    for upward, position in ((True, QPoint(300, 10)), (False, QPoint(300, 438))):
                        popup.configure('en', allow_auto=False)
                        popup.popup_below(anchor, position=position, passive_parent=object(),
                                          anchor_rect=anchor_bounds)
                        self.assertTrue(wait_for(self.app, lambda: not motion.snapshot.isNull()))
                        self.assertTrue(motion.presentation.isVisible())
                        self.assertIs(motion.presentation.parentWidget(), popup)
                        self.assertFalse(motion.presentation.isWindow())
                        self.assertEqual(motion.rows, ())
                        self.assertEqual(motion.upward, upward)
                        self.assertTrue(wait_for(self.app, motion.presentation.isHidden))
                        popup.search.setText('日语')
                        self.assertEqual(popup.list.count(), 1)
                        row = popup.list.visualItemRect(popup.list.item(0))
                        QTest.mouseClick(popup.list.viewport(), Qt.LeftButton, pos=row.center())
                        self.assertFalse(popup.isVisible())
                        self.assertIsNone(motion.presentation)
                    self.assertEqual(codes, ['ja', 'ja'])
                    host.assert_called_once_with(popup, keyboard=True)
                    opacity.assert_not_called()
            finally:
                popup.close()
                anchor.close()
                store.close()


if __name__ == '__main__':
    unittest.main()
