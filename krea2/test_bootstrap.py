import contextlib
import hashlib
import http.client
import http.server
import importlib.util
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('bootstrap', Path(__file__).with_name('bootstrap.py'))
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


@contextlib.contextmanager
def serve(payload=None, data=None):
    class Handler(http.server.BaseHTTPRequestHandler):
        requests = []
        def log_message(self, *_): pass
        def do_GET(self):
            self.requests.append(self.headers.get('Range'))
            if payload is not None:
                raw = json.dumps(payload).encode(); self.send_response(200)
            else:
                start = int(self.headers.get('Range', 'bytes=0-').split('=')[1].split('-')[0])
                raw = data[start:]; self.send_response(206 if start else 200)
                if start: self.send_header('Content-Range', f'bytes {start}-{len(data)-1}/{len(data)}')
            self.send_header('Content-Length', str(len(raw))); self.end_headers(); self.wfile.write(raw)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    try: yield f'http://127.0.0.1:{server.server_port}', Handler.requests
    finally: server.shutdown(); server.server_close(); thread.join()


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bundle = self.root / 'bundle'; self.bundle.mkdir()
        self.comfy = self.root / 'workspace/ComfyUI'; self.comfy.mkdir(parents=True)
        (self.comfy / 'main.py').write_text('# fixture')
        (self.comfy / 'venv/bin').mkdir(parents=True)
        (self.comfy / 'venv/bin/python').symlink_to('/usr/bin/true')
        self.data = b'checked-model-fixture' * 30
        self.model = {'path': 'models/diffusion_models/test.safetensors', 'bytes': len(self.data), 'sha256': hashlib.sha256(self.data).hexdigest(), 'url': 'https://example.invalid/test'}
        self.lock = {'version': 1, 'models': [self.model], 'nodes': []}
        self.graph = {'nodes': [{'type': 'group-id'}, {'type': 'easy positive'}], 'definitions': {'subgraphs': [{'id': 'group-id', 'nodes': [{'type': 'UNETLoader'}, {'type': 'CLIPLoader'}, {'type': 'VAELoader'}]}]}}
        self.save()
        self.runtime = self.root / 'runtime'
        self.runtime.mkdir()
        self.live = self.runtime / 'comfyui-ready'
        self.setup = b.Setup(self.bundle, self.root / 'workspace', self.comfy, self.runtime)
        self.path = self.comfy / self.model['path']

    def save(self):
        (self.bundle / 'setup.lock.json').write_text(json.dumps(self.lock))
        (self.bundle / 'workflow.json').write_text(json.dumps(self.graph))

    def tearDown(self): self.temp.cleanup()

    def ready_info(self):
        return {'easy positive': {}, 'UNETLoader': {'input': {'required': {'unet_name': [['test.safetensors']]}}}, 'CLIPLoader': {'input': {'required': {'clip_name': [[]]}}}, 'VAELoader': {'input': {'required': {'vae_name': [[]]}}}}

    def test_old_ready_marker_does_not_hide_missing_model(self):
        self.setup.marker.write_text('old ready')
        missing = self.setup.preflight()
        self.assertEqual(missing, [self.model]); self.assertFalse(self.setup.marker.exists())
        self.assertEqual(self.setup.python, self.comfy / 'venv/bin/python')

    def test_existing_good_model_reused_without_network(self):
        self.path.parent.mkdir(parents=True); self.path.write_bytes(self.data)
        self.assertEqual(self.setup.preflight(), [])

    def test_disk_shortage_fails_before_any_download(self):
        with mock.patch.object(b.shutil, 'disk_usage', return_value=type('Disk', (), {'free': 0})()):
            with self.assertRaisesRegex(b.SetupError, 'Not enough free'): self.setup.preflight()

    def test_partial_download_resumes_and_is_atomically_promoted(self):
        self.path.parent.mkdir(parents=True); part = self.path.with_suffix('.safetensors.part'); part.write_bytes(self.data[:17])
        with serve(data=self.data) as (url, ranges):
            model = dict(self.model, url=url); self.setup.download(model)
            self.assertEqual(ranges, ['bytes=17-'])
        self.assertEqual(self.path.read_bytes(), self.data); self.assertFalse(part.exists())

    def test_completed_partial_promoted_without_network(self):
        self.path.parent.mkdir(parents=True); self.path.with_suffix('.safetensors.part').write_bytes(self.data)
        with mock.patch.object(b.subprocess, 'run', side_effect=AssertionError('no network expected')): self.setup.download(self.model)
        self.assertEqual(self.path.read_bytes(), self.data)

    def test_corrupt_partial_is_retried_but_never_installed(self):
        with serve(data=b'x' * len(self.data)) as (url, _):
            with self.assertRaisesRegex(b.SetupError, 'Integrity check failed twice'): self.setup.download(dict(self.model, url=url))
        self.assertFalse(self.path.exists()); self.assertFalse(self.path.with_suffix('.safetensors.part').exists())

    def test_runtime_requires_custom_nodes_and_checks_inside_subgraphs(self):
        info = self.ready_info(); del info['easy positive']
        with serve(payload=info) as (url, _):
            with self.assertRaisesRegex(b.SetupError, 'easy positive'): self.setup.validate_runtime(url, timeout=2)

    def test_runtime_rejects_wrong_model_folder(self):
        info = self.ready_info(); info['UNETLoader']['input']['required']['unet_name'] = [['unrelated.safetensors']]
        with serve(payload=info) as (url, _):
            with self.assertRaisesRegex(b.SetupError, 'cannot see its required model'): self.setup.validate_runtime(url, timeout=2)

    def test_runtime_ready_requires_loaded_types_and_visible_models(self):
        with serve(payload=self.ready_info()) as (url, _): self.setup.validate_runtime(url, timeout=2)

    def test_failed_install_never_launches_comfyui_or_writes_ready(self):
        fake = self.setup
        with mock.patch.object(b, 'Setup', return_value=fake), mock.patch.object(fake, 'install', side_effect=b.SetupError('fixture download failure')), mock.patch.object(fake, 'run') as launch:
            self.assertEqual(b.main(), 1)
        launch.assert_not_called()
        self.assertFalse(fake.marker.exists())
        self.assertFalse(self.live.exists())
        self.assertEqual(fake.status['state'], 'failed')

    def test_import_failure_removes_old_ready_and_blocks_canvas(self):
        fake = self.setup
        fake.marker.write_text('stale')
        self.live.touch()
        with mock.patch.object(b, 'Setup', return_value=fake), mock.patch.object(fake, 'install'), mock.patch.object(fake, 'run'), mock.patch.object(fake, 'validate_runtime', side_effect=b.SetupError('node import failed')), mock.patch.object(b.subprocess, 'run') as stop:
            self.assertEqual(b.main(), 1)
        stop.assert_called_once_with(['fuser', '-k', '3001/tcp'], check=False)
        self.assertFalse(fake.marker.exists())
        self.assertFalse(self.live.exists())
        self.assertEqual(fake.status['state'], 'failed')

    def test_success_marks_ready_only_after_runtime_check(self):
        fake = self.setup

        def runtime():
            self.assertFalse(fake.marker.exists())
            self.assertFalse(self.live.exists())
            self.assertIn('Loading ComfyUI', (self.runtime / 'status.html').read_text())

        with mock.patch.object(b, 'Setup', return_value=fake), mock.patch.object(fake, 'install'), mock.patch.object(fake, 'run'), mock.patch.object(fake, 'validate_runtime', side_effect=runtime):
            self.assertEqual(b.main(), 0)
        self.assertEqual(fake.status['state'], 'ready')
        self.assertTrue(fake.marker.exists())
        self.assertTrue(self.live.exists())

    def test_install_does_not_overwrite_saved_workflow(self):
        workflows = self.comfy / 'user/default/workflows'; workflows.mkdir(parents=True)
        for name in ['Krea2.json', 'NWTIA-Krea2-first-image.json']: (workflows / name).write_text('my changes')
        with mock.patch.object(self.setup, 'preflight', return_value=[]): self.setup.install()
        for name in ['Krea2.json', 'NWTIA-Krea2-first-image.json']: self.assertEqual((workflows / name).read_text(), 'my changes')

    def test_failure_page_is_clear_and_does_not_expose_raw_logs(self):
        self.setup.state('failed', 'Setup could not finish', 'Missing extensions <safe>')
        page = (self.runtime / 'status.html').read_text()
        self.assertIn('Setup needs attention', page)
        self.assertIn('Missing extensions &lt;safe&gt;', page)
        self.assertIn('GPU remains billable', page)
        self.assertNotIn('http-equiv="refresh"', page)

    @unittest.skipUnless(shutil.which('nginx'), 'nginx is required for the port 3000 integration test')
    def test_port_3000_serves_refreshing_page_through_runtime_validation(self):
        initial_page = self.bundle / 'initial-status.html'
        initial_page.write_text(b.render_status(b.INITIAL_STATUS))
        mime_types = self.root / 'mime.types'
        mime_types.write_text('types { text/html html; }')
        with socket.socket() as bound:
            bound.bind(('127.0.0.1', 0))
            port = bound.getsockname()[1]
        url = f'http://127.0.0.1:{port}'

        class Comfy(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path.startswith('/ws') and self.headers.get('Upgrade') == 'websocket':
                    self.send_response(101)
                    self.send_header('Upgrade', 'websocket')
                    self.send_header('Connection', 'Upgrade')
                    self.end_headers()
                    return
                body = b'ComfyUI content'
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        comfy = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Comfy)
        self.addCleanup(comfy.server_close)
        config = (Path(__file__).with_name('nginx.conf').read_text()
                  .replace('http {', 'http { access_log off;')
                  .replace('/etc/nginx/mime.types', str(mime_types))
                  .replace('listen 3000;', f'listen 127.0.0.1:{port};')
                  .replace('127.0.0.1:3001', f'127.0.0.1:{comfy.server_port}')
                  .replace('/dev/shm/nwtia', str(self.runtime))
                  .replace('/opt/nwtia/initial-status.html', str(initial_page)))
        config_path = self.root / 'nginx.conf'
        config_path.write_text(config)
        process = subprocess.Popen(
            ['nginx', '-p', str(self.root), '-c', str(config_path), '-e', 'stderr',
             '-g', f'daemon off; master_process off; pid {self.root / "nginx.pid"};'],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.terminate)

        def page():
            with b.urllib.request.urlopen(url, timeout=2) as response:
                return response.headers, response.read().decode()

        for _ in range(30):
            try:
                headers, body = page()
                break
            except OSError:
                if process.poll() is not None:
                    self.fail(process.stderr.read().decode())
                time.sleep(0.05)
        else:
            self.fail('nginx never became available')
        self.assertIn('Preparing workspace', body)
        self.assertIn('http-equiv="refresh" content="5"', body)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn('text/html', headers['Content-Type'])

        # ComfyUI can already accept connections while the bootstrap still validates it.
        thread = threading.Thread(target=comfy.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(comfy.shutdown)
        self.setup.state('installing', 'Loading ComfyUI and checking the workflow')
        self.assertIn('Loading ComfyUI', page()[1])
        self.live.touch()
        self.assertEqual(page()[1], 'ComfyUI content')
        prompt = b'{"prompt": {"test": "fixture"}}'
        request = b.urllib.request.Request(url + '/api/prompt', data=prompt)
        with b.urllib.request.urlopen(request, timeout=2) as response:
            self.assertEqual(response.read(), prompt)

        websocket = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        self.addCleanup(websocket.close)
        websocket.request('GET', '/ws?clientId=test', headers={'Upgrade': 'websocket', 'Connection': 'Upgrade'})
        self.assertEqual(websocket.getresponse().status, 101)

        self.live.unlink()
        self.setup.state('failed', 'Invalid runtime')
        headers, body = page()
        self.assertIn('Invalid runtime', body)
        self.assertNotIn('http-equiv="refresh"', body)
        self.assertEqual(headers['Cache-Control'], 'no-store')

    def test_runtime_timeout_does_not_mark_ready(self):
        with self.assertRaisesRegex(b.SetupError, 'did not become ready'):
            self.setup.validate_runtime('http://127.0.0.1:1', timeout=0)
        self.assertFalse(self.setup.marker.exists())

    def test_dependency_failure_prevents_model_downloads(self):
        self.setup.lock['nodes'] = [{'name': 'fixture'}]
        with mock.patch.object(self.setup, 'preflight', return_value=[self.model]), mock.patch.object(self.setup, 'install_node', side_effect=b.SetupError('pip failed')), mock.patch.object(self.setup, 'download') as download:
            with self.assertRaisesRegex(b.SetupError, 'pip failed'): self.setup.install()
            download.assert_not_called()

    def test_interrupted_download_keeps_partial_for_next_boot(self):
        self.path.parent.mkdir(parents=True)
        part = self.path.with_suffix('.safetensors.part'); part.write_bytes(self.data[:10])
        with mock.patch.object(b.subprocess, 'run', return_value=type('Result', (), {'returncode': 18})()):
            with self.assertRaisesRegex(b.SetupError, 'Download interrupted'): self.setup.download(self.model)
        self.assertEqual(part.read_bytes(), self.data[:10]); self.assertFalse(self.path.exists())

    def test_locked_models_cover_all_enabled_workflow_loras_and_loaders(self):
        bundle = Path(__file__).parent
        lock = json.loads((bundle / 'setup.lock.json').read_text())
        graph = json.loads((bundle / 'workflow.json').read_text())
        names = {Path(m['path']).name for m in lock['models']}
        for model in lock['models']:
            self.assertEqual(len(model['sha256']), 64)
            self.assertGreater(model['bytes'], 0)
            self.assertTrue(model['url'].startswith('https://huggingface.co/'))
        nodes = graph['nodes'] + [n for group in graph['definitions']['subgraphs'] for n in group['nodes']]
        for node in nodes:
            values = node.get('widgets_values', [])
            if node['type'] in ('UNETLoader', 'CLIPLoader', 'VAELoader'):
                self.assertIn(values[0], names)
                key = {'UNETLoader': 'unet_name', 'CLIPLoader': 'clip_name', 'VAELoader': 'vae_name'}[node['type']]
                if 'widgets_values_named' in node:
                    self.assertEqual(node['widgets_values_named'][key], values[0])
            if node['type'] == 'Power Lora Loader (rgthree)':
                for value in values:
                    if isinstance(value, dict) and value.get('on'):
                        self.assertIn(value['lora'], names)
        for node in lock['nodes']:
            self.assertEqual(len(node['revision']), 40)

    def test_shared_workspace_refuses_a_concurrent_installer(self):
        with (self.setup.workspace / '.nwtia-krea2-setup.lock').open('a') as lock:
            b.fcntl.flock(lock, b.fcntl.LOCK_EX | b.fcntl.LOCK_NB)
            with mock.patch.object(self.setup, '_install') as install:
                with self.assertRaisesRegex(b.SetupError, 'Another setup'): self.setup.install()
                install.assert_not_called()

    def test_full_disk_does_not_hide_failure_status(self):
        original_write = Path.write_text

        def limited_disk(path, *args, **kwargs):
            if path.parent == self.setup.logdir:
                raise OSError('full disk')
            return original_write(path, *args, **kwargs)

        with mock.patch.object(Path, 'write_text', limited_disk):
            self.setup.state('failed', 'Storage full', 'Stop the Pod and check storage.')
        self.assertEqual(self.setup.status['state'], 'failed')
        self.assertEqual(self.setup.status['stage'], 'Storage full')
        self.assertIn('Storage full', (self.runtime / 'status.html').read_text())


if __name__ == '__main__': unittest.main()
