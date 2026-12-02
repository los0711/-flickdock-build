"""Tests for the release gate; no live account or signing key is required."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import release_pipeline as pipeline


class ReleasePipelineTests(unittest.TestCase):
    def test_mac_desktop_release_checks_apply_to_both_publication_targets(self):
        workflow = (pipeline.ROOT / '.github/workflows/central-release.yml').read_text(encoding='utf-8')
        mac_job = workflow.split('\n  macos:\n', 1)[1].split('\n  publish:\n', 1)[0]
        self.assertIn("inputs.target != 'windows-x64'", mac_job)
        self.assertIn('    uses: ./.github/workflows/macos-build.yml', mac_job)
        desktop_input = [line.strip() for line in mac_job.splitlines()
                         if line.strip().startswith('desktop_checks:')]
        self.assertEqual(desktop_input, ['desktop_checks: true'])

    def test_only_manual_main_runs_can_publish(self):
        env = {'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':pipeline.REPO,
               'GITHUB_REF':'refs/heads/main','GITHUB_EVENT_NAME':'workflow_dispatch',
               'GITHUB_SHA':'a'*40}
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(pipeline.context(),'a'*40)
            for key,value in (('GITHUB_REF','refs/heads/other'),('GITHUB_EVENT_NAME','push'),
                              ('GITHUB_REPOSITORY','other/repo'),('GITHUB_SHA','bad')):
                with self.subTest(key=key), patch.dict(os.environ,{key:value}):
                    with self.assertRaises((RuntimeError,ValueError)):
                        pipeline.context()

    def test_current_version_cannot_be_republished(self):
        env = {'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':pipeline.REPO,
               'GITHUB_REF':'refs/heads/main','GITHUB_EVENT_NAME':'workflow_dispatch',
               'GITHUB_SHA':'a'*40,'GITHUB_TOKEN':'fixture'}
        old = {key:{'version':pipeline.APP_VERSION} for key in pipeline.INDEX_NAMES}
        with patch.dict(os.environ,env,clear=True), patch.object(pipeline,'main_head',return_value='a'*40), \
             patch.object(pipeline,'baselines',return_value=(old,{})):
            with self.assertRaisesRegex(ValueError,'newer'):
                pipeline.preflight(publish=True)

    def test_changed_main_fails_before_reading_live_indices(self):
        env = {'GITHUB_ACTIONS':'true','GITHUB_REPOSITORY':pipeline.REPO,
               'GITHUB_REF':'refs/heads/main','GITHUB_EVENT_NAME':'workflow_dispatch',
               'GITHUB_SHA':'a'*40,'GITHUB_TOKEN':'fixture'}
        with patch.dict(os.environ,env,clear=True), patch.object(pipeline,'main_head',return_value='b'*40), \
             patch.object(pipeline,'baselines') as baselines:
            with self.assertRaisesRegex(RuntimeError,'changed'):
                pipeline.preflight(publish=True)
            baselines.assert_not_called()

    def test_mac_only_does_not_require_the_windows_version_to_advance(self):
        previous={name:{'version':'1.8.38'} for name in pipeline.INDEX_NAMES}
        previous['latest.json']['version']=pipeline.APP_VERSION
        env={'FLICKDOCK_RELEASE_TARGET':'mac-arm64','FLICKDOCK_RELEASE_NOTES':'优化体验'}
        with patch.dict(os.environ,env,clear=True), patch.object(pipeline,'context',return_value='a'*40), \
             patch.object(pipeline,'main_head',return_value='a'*40), \
             patch.object(pipeline,'baselines',return_value=(previous,{})):
            pipeline.preflight(publish=True)
            self.assertEqual(pipeline.release_indices(),pipeline.MAC_ARM_INDICES)

    def test_mac_only_updates_the_mac_website_link(self):
        previous={name:{'version':'1.8.38'} for name in pipeline.INDEX_NAMES}
        previous['latest.json']['installer']={'filename':'FlickDock-Setup-1.8.38.exe'}
        previous['macos-arm64.json']['installer']={'filename':'FlickDock-1.8.38-macOS-arm64.dmg'}
        fixture='v1.8.38/FlickDock-Setup-1.8.38.exe Windows x64 · 1.8.38 v1.8.38/FlickDock-1.8.38-macOS-arm64.pkg Mac Apple 芯片 · 1.8.38'
        with patch.dict(os.environ,{'FLICKDOCK_RELEASE_TARGET':'mac-arm64'}), \
             patch.object(pipeline,'APP_VERSION','1.8.39'),patch.object(Path,'read_text',return_value=fixture):
            html=pipeline._next_html(previous)
        self.assertIn('v1.8.38/FlickDock-Setup-1.8.38.exe',html)
        self.assertIn('v1.8.39/FlickDock-1.8.39-macOS-arm64.pkg',html)

    def test_same_version_revision_links_advance_only_on_selected_channels(self):
        previous={
            'latest.json':{'version':'1.8.40','installer':{'filename':'FlickDock-Setup-1.8.40-latency.exe'}},
            'macos-arm64.json':{'version':'1.8.40','installer':{'filename':'FlickDock-1.8.40-macOS-arm64-latency.dmg'}},
        }
        win='v1.8.40/FlickDock-Setup-1.8.40-latency.exe Windows x64 · 1.8.40'
        mac='v1.8.40/FlickDock-1.8.40-macOS-arm64-latency.pkg Mac Apple 芯片 · 1.8.40'
        with patch.dict(os.environ,{'FLICKDOCK_RELEASE_TARGET':'mac-arm64'}),patch.object(pipeline,'APP_VERSION','1.8.41'):
            with patch.object(Path,'read_text',return_value=win+' '+mac):
                self.assertEqual(pipeline._next_html(previous),win+' v1.8.41/FlickDock-1.8.41-macOS-arm64.pkg Mac Apple 芯片 · 1.8.41')
            with patch.object(Path,'read_text',return_value=win+' '+mac.replace('-latency.pkg','.pkg')):
                with self.assertRaisesRegex(ValueError,'website release link'):
                    pipeline._next_html(previous)

    def test_windows_only_uses_the_existing_mac_version_and_writes_only_the_windows_index(self):
        previous={name:{'version':'1.8.39'} for name in pipeline.INDEX_NAMES}
        previous['latest.json']['version']='1.8.38'
        previous['latest.json']['installer']={'filename':'FlickDock-Setup-1.8.38.exe'}
        previous['macos-arm64.json']['installer']={'filename':'FlickDock-1.8.39-macOS-arm64.dmg'}
        env={'FLICKDOCK_RELEASE_TARGET':'windows-x64','FLICKDOCK_RELEASE_NOTES':'优化体验'}
        fixture='v1.8.38/FlickDock-Setup-1.8.38.exe Windows x64 · 1.8.38 v1.8.39/FlickDock-1.8.39-macOS-arm64.pkg Mac Apple 芯片 · 1.8.39'
        with patch.dict(os.environ,env,clear=True), patch.object(pipeline,'context',return_value='a'*40), \
             patch.object(pipeline,'APP_VERSION','1.8.39'), \
             patch.object(pipeline,'main_head',return_value='a'*40), \
             patch.object(pipeline,'baselines',return_value=(previous,{})):
            pipeline.preflight(publish=True)
            self.assertEqual(pipeline.release_indices(),('latest.json',))
            with patch.object(Path,'read_text',return_value=fixture):
                self.assertEqual(pipeline._next_html(previous),fixture.replace('1.8.38','1.8.39'))
            previous['macos-arm64-auto-v2.json']['version']='1.8.38'
            with self.assertRaisesRegex(ValueError,'existing Apple Silicon'):
                pipeline.preflight(publish=True)

    def test_site_guidance_preserves_current_index_bytes_and_installer_links(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            public=root/'website'/'public'
            public.mkdir(parents=True)
            index=public/'index.html'
            html='data-update-guide /v1.8.38/FlickDock-Setup-1.8.38.exe /v1.8.39/FlickDock-1.8.39-macOS-arm64.pkg'
            index.write_text(html,encoding='utf-8')
            versions={name:{'version':'1.8.39'} for name in pipeline.INDEX_NAMES}
            versions['latest.json']['version']='1.8.38'
            raw={name:(name+'\n').encode() for name in pipeline.INDEX_NAMES}
            with patch.object(pipeline,'ROOT',root),patch.object(pipeline,'context'), \
                 patch.object(pipeline,'baselines',return_value=(versions,raw)):
                pipeline.site_guidance(prepare=True)
                self.assertEqual(raw,{name:(public/'updates'/name).read_bytes() for name in raw})
                index.write_text(html.replace('1.8.38','1.8.37'),encoding='utf-8')
                with self.assertRaisesRegex(ValueError,'change an installer download link'):
                    pipeline.site_guidance(prepare=True)

    def test_baseline_is_bounded_and_does_not_follow_redirects(self):
        response = MagicMock(status_code=200)
        response.iter_content.return_value = iter([b'x' * (1024*1024), b'x'])
        with patch.object(pipeline.requests,'get',return_value=response) as get:
            with self.assertRaisesRegex(ValueError,'too large'):
                pipeline._public_document(pipeline.BASE + '/updates/latest.json')
        self.assertFalse(get.call_args.kwargs['allow_redirects'])
        response.close.assert_called_once()

    def test_retry_can_reuse_a_passed_windows_build_only_for_the_same_application(self):
        run = MagicMock()
        run.json.return_value = dict(path='.github/workflows/central-release.yml',
                                     event='workflow_dispatch',head_branch='main',status='completed',
                                     head_repository={'full_name':pipeline.REPO},head_sha='b'*40)
        jobs = MagicMock()
        jobs.json.return_value = {'jobs':[{'name':'windows / build','conclusion':'success'}]}
        env = {'FLICKDOCK_RELEASE_TARGET':'windows-x64','GITHUB_TOKEN':'fixture'}
        with patch.dict(os.environ,env),patch.object(pipeline,'context',return_value='a'*40), \
             patch.object(pipeline.requests,'get',side_effect=[run,jobs,run,jobs,run,jobs]), \
             patch.object(pipeline.subprocess,'run'), \
             patch.object(pipeline.subprocess,'check_output',side_effect=[
                 b'release_pipeline.py\0',b'flickdock.py\0']):
            self.assertEqual(pipeline.verified_windows_build_sha('123'),'b'*40)
            with self.assertRaisesRegex(ValueError,'different application source'):
                pipeline.verified_windows_build_sha('123')
            jobs.json.return_value['jobs'][0]['conclusion']='failure'
            with self.assertRaisesRegex(ValueError,'did not pass'):
                pipeline.verified_windows_build_sha('123')

    def test_duplicate_manifest_fields_are_rejected(self):
        response = MagicMock(status_code=200)
        response.iter_content.return_value = iter([b'{"version":"1.0.0","version":"1.0.1"}'])
        with patch.object(pipeline.requests,'get',return_value=response):
            with self.assertRaises(ValueError):
                pipeline._public_document(pipeline.BASE + '/updates/latest.json')
        response.close.assert_called_once()

    def test_arbitrary_baseline_url_is_rejected_before_network(self):
        with patch.object(pipeline.requests,'get') as get:
            with self.assertRaises(ValueError):
                pipeline._public_document('https://elsewhere.invalid/updates/latest.json')
        get.assert_not_called()

    def test_private_source_access_can_be_verified_without_cloud_credentials(self):
        user = MagicMock(status_code=200)
        user.json.return_value = {'login':'rooogerluo'}
        source = MagicMock(status_code=200)
        source.json.return_value = {'private':True}
        with patch.dict(os.environ,{'GITEE_RELEASE_TOKEN':'fixture'},clear=True), \
             patch.object(pipeline,'context'), patch.object(pipeline,'publisher_signer'), \
             patch.object(pipeline.requests,'get',side_effect=[user,source]) as get:
            pipeline.credentials(gitee_only=True)
        self.assertEqual(get.call_count,2)

    def test_staging_keeps_current_indices_until_signing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public = root/'website'/'public'
            public.mkdir(parents=True)
            (root/'website'/'download-catalog.json').write_text('{}',encoding='utf-8')
            folder = root/'state'
            folder.mkdir()
            previous = {name:{'version':'1.8.36'} for name in pipeline.INDEX_NAMES}
            raw = {name:('old-' + name).encode() for name in previous}
            files = [root/name for name in ('installer.exe','archive.zip','disk.dmg','installer.pkg')]
            assets = [{'name':path.name} for path in files]
            env = {'FLICKDOCK_RELEASE_NOTES':'优化体验'}
            with patch.dict(os.environ,env), patch.object(pipeline,'ROOT',root), \
                 patch.object(pipeline,'work',return_value=folder), \
                 patch.object(pipeline,'context',return_value='a'*40), \
                 patch.object(pipeline,'preflight',return_value=(previous,raw)), \
                 patch.object(pipeline,'_verified_builds',return_value=(files[0],root/'win.json',files[1:],root/'mac.json',root/'cloud.json')), \
                 patch.object(pipeline,'publish_archives',return_value=assets), \
                 patch.object(pipeline,'_upload_origin') as upload, \
                 patch.object(pipeline,'read_catalog',return_value={}), \
                 patch.object(pipeline,'register',return_value={}), \
                 patch.object(pipeline,'write_catalog'), \
                 patch.object(pipeline,'_next_html',return_value='<html>next</html>'):
                pipeline.stage()
            self.assertEqual(upload.call_count,4)
            for name,data in raw.items():
                self.assertEqual((public/'updates'/name).read_bytes(),data)
            self.assertEqual((folder/'next-index.html').read_text(encoding='utf-8'),'<html>next</html>')


if __name__ == '__main__':
    unittest.main()
