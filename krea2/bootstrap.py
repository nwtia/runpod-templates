#!/usr/bin/env python3
"""Verified, resumable Krea2 setup. No credentials or RunPod API are required."""
import hashlib
import fcntl
import html
import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


class SetupError(RuntimeError):
    pass


def digest(path):
    sha = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            sha.update(chunk)
    return sha.hexdigest()


class Setup:
    def __init__(self, bundle=None, workspace=None, comfy=None):
        self.bundle = Path(bundle or os.environ.get('NWTIA_BUNDLE', '/opt/nwtia'))
        self.workspace = Path(workspace or os.environ.get('NWTIA_WORKSPACE', '/workspace'))
        candidates = [self.workspace / 'ComfyUI', self.workspace / 'runpod-slim/ComfyUI']
        self.comfy = Path(comfy or os.environ.get('COMFY_ROOT') or next((p for p in candidates if (p / 'main.py').is_file()), candidates[0]))
        self.lock = json.loads((self.bundle / 'setup.lock.json').read_text())
        self.logdir = self.workspace / 'logs'
        self.logdir.mkdir(parents=True, exist_ok=True)
        self.marker = self.workspace / '.nwtia-krea2-ready'
        self.status = {'state': 'installing', 'stage': 'Preparing workspace', 'message': 'Keep this page open. Models and tools are being checked.'}
        self.python = None

    def state(self, state, stage, message=''):
        self.status = {'state': state, 'stage': stage, 'message': message}
        tmp = self.logdir / 'nwtia-status.json.tmp'
        try:
            tmp.write_text(json.dumps(self.status))
            tmp.replace(self.logdir / 'nwtia-status.json')
        except OSError:
            # A full disk must not hide the diagnostic page or turn success into
            # a retry loop. The page reads the in-memory status, never raw logs.
            print('[NWTIA] Status could not be saved to disk.', file=sys.stderr)
        print(f'[NWTIA] {stage}: {message}', flush=True)

    def run(self, args, **kwargs):
        try:
            return subprocess.run([str(a) for a in args], check=True, timeout=1200, **kwargs)
        except (subprocess.SubprocessError, OSError) as exc:
            raise SetupError(f'{Path(str(args[0])).name} failed during {self.status["stage"]}. See nwtia-install.log.') from exc

    def valid(self, model, path):
        return path.is_file() and path.stat().st_size == model['bytes'] and digest(path) == model['sha256']

    def preflight(self):
        self.marker.unlink(missing_ok=True)  # Never leave stale readiness after an early failure.
        if not (self.comfy / 'main.py').is_file():
            raise SetupError('The ComfyUI workspace is missing. Use the NWTIA Krea2 template.')
        # Match the interpreter used by the base image's /start_comfyui.sh.
        self.python = self.comfy / 'venv/bin/python'
        if not os.access(self.python, os.X_OK):
            raise SetupError('The ComfyUI Python environment is missing. Base-image setup did not finish.')
        if not shutil.which('curl') or not shutil.which('git'):
            raise SetupError('The container is missing curl or git.')
        missing = []
        for model in self.lock['models']:
            path = self.comfy / model['path']
            if not self.valid(model, path):
                missing.append(model)
        remaining = 0
        for model in missing:
            part = (self.comfy / model['path']).with_suffix('.safetensors.part')
            remaining += max(0, model['bytes'] - (part.stat().st_size if part.is_file() else 0))
        if shutil.disk_usage(self.comfy).free < remaining + 512 * 1024 * 1024:
            raise SetupError(f'Not enough free workspace storage: need about {(remaining / 1024**3) + .5:.1f} GB for the remaining downloads. Stop the Pod and check its storage settings.')
        return missing

    def download(self, model):
        path = self.comfy / model['path']
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(path.suffix + '.part')
        # A completed partial left by a stopped Pod is promoted without redownloading.
        if self.valid(model, part):
            part.replace(path)
            return
        for attempt in range(2):
            if part.exists() and part.stat().st_size >= model['bytes']:
                part.unlink()
            command = ['curl', '--fail', '--location', '--retry', '3', '--retry-all-errors', '--retry-delay', '2', '--connect-timeout', '20', '--max-time', '1800', '--continue-at', '-', '--output', part, model['url']]
            result = subprocess.run([str(a) for a in command], check=False)
            if result.returncode:
                if result.returncode in (22, 33, 36) and part.exists() and attempt == 0:
                    # An unusable range response must not poison every future restart.
                    part.unlink()
                    continue
                raise SetupError(f'Download interrupted: {path.name}. Partial data is retained for a retry; see nwtia-install.log.')
            if self.valid(model, part):
                part.replace(path)  # Only verified weights are exposed to ComfyUI.
                return
            part.unlink(missing_ok=True)
        raise SetupError(f'Integrity check failed twice: {path.name}. The incomplete model was not installed.')

    def install_node(self, node):
        target = self.comfy / 'custom_nodes' / node['name']
        target.parent.mkdir(parents=True, exist_ok=True)
        if not (target / '.git').is_dir():
            # Preserve an interrupted/non-git folder instead of deleting customer files.
            if target.exists():
                backup = self.workspace / 'nwtia-backups' / (target.name + '.incomplete-' + str(time.time_ns()))
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(backup))
            temp = target.with_name(target.name + '.installing-' + str(time.time_ns()))
            self.run(['git', 'clone', '--filter=blob:none', node['url'], temp])
            temp.rename(target)
        head = self.run(['git', '-C', target, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        if head != node['revision']:
            changes = self.run(['git', '-C', target, 'status', '--porcelain'], capture_output=True, text=True).stdout
            if changes.strip():
                raise SetupError(f'{node["name"]} has local modifications. They were left untouched; contact support.')
            self.run(['git', '-C', target, 'fetch', '--depth=1', 'origin', node['revision']])
            self.run(['git', '-C', target, 'checkout', '--detach', node['revision']])
        requirements = target / 'requirements.txt'
        if requirements.is_file():
            self.run([self.python, '-m', 'pip', 'install', '--disable-pip-version-check', '--no-cache-dir', '--retries', '3', '--timeout', '30', '-r', requirements])

    def install(self):
        # Two Pods sharing a volume must not write the same .part or node tree.
        lock_path = self.workspace / '.nwtia-krea2-setup.lock'
        with lock_path.open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SetupError('Another setup is using this shared workspace. Do not start a second installer on the same volume.') from exc
            self._install()

    def _install(self):
        self.state('installing', 'Checking files and storage')
        missing = self.preflight()
        # Detect dependency problems before spending time on multi-GB downloads.
        for node in self.lock['nodes']:
            self.state('installing', 'Installing ' + node['name'])
            self.install_node(node)
        for model in missing:
            self.state('installing', 'Downloading ' + Path(model['path']).name, 'Downloads resume after an interruption. Do not open a second Pod.')
            self.download(model)
        workflows = self.comfy / 'user/default/workflows'
        workflows.mkdir(parents=True, exist_ok=True)
        destination = workflows / 'Krea2.json'
        # Keep an existing learner-edited preset. Supply the checked course graph separately.
        if not destination.exists():
            shutil.copy2(self.bundle / 'workflow.json', destination)
        first_image = workflows / 'NWTIA-Krea2-first-image.json'
        if not first_image.exists():
            shutil.copy2(self.bundle / 'workflow.json', first_image)

    def validate_runtime(self, endpoint='http://127.0.0.1:3001', timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(endpoint + '/object_info', timeout=5) as response:
                    info = json.load(response)
            except (OSError, ValueError, urllib.error.URLError):
                time.sleep(1)
                continue
            graph = json.loads((self.bundle / 'workflow.json').read_text())
            groups = graph.get('definitions', {}).get('subgraphs', [])
            group_ids = {g['id'] for g in groups}
            nodes = graph['nodes'] + [n for group in groups for n in group['nodes']]
            required = {n['type'] for n in nodes} - group_ids
            missing = sorted(required - set(info))
            if missing:
                raise SetupError('ComfyUI could not load these node types: ' + ', '.join(missing) + '. See comfyui.log for the import error.')
            for kind, field, model_path in [('UNETLoader', 'unet_name', 'diffusion_models'), ('CLIPLoader', 'clip_name', 'text_encoders'), ('VAELoader', 'vae_name', 'vae')]:
                names = info.get(kind, {}).get('input', {}).get('required', {}).get(field, [[]])[0]
                expected = [Path(m['path']).name for m in self.lock['models'] if Path(m['path']).parent.name == model_path]
                if not isinstance(names, list) or any(name not in names for name in expected):
                    raise SetupError(f'{kind} cannot see its required model. ComfyUI may be using a different model directory.')
            return
        raise SetupError('ComfyUI did not become ready. See /workspace/logs/comfyui.log. No ready marker was written.')


def status_server(setup, host='0.0.0.0', port=3001):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            status = setup.status
            title = 'Setup needs attention' if status['state'] == 'failed' else 'Preparing your NWTIA studio'
            refresh = '<meta http-equiv="refresh" content="5">' if status['state'] != 'failed' else ''
            body = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{refresh}'
                    '<style>body{background:#101010;color:#fff;font:17px/1.6 system-ui;margin:0;padding:8vw}main{max-width:720px;margin:auto}h1{font-size:clamp(32px,5vw,54px);line-height:1.1}strong{color:#ff8876}code{overflow-wrap:anywhere}p{color:#ccc}</style>'
                    f'<main><strong>NWTIA · KREA2</strong><h1>{title}</h1><h2>{html.escape(status["stage"])}</h2><p>{html.escape(status["message"])}</p>'
                    '<p>Logs: <code>/workspace/logs/nwtia-install.log</code> and <code>/workspace/logs/comfyui.log</code>.</p>'
                    + ('<p><strong>The GPU remains billable. Stop the Pod while asking support for help.</strong> Keep your output files before stopping it. Send the error and the latest log lines to contact@nowaythisisai.com; hide any keys or private connection links.</p>' if status['state'] == 'failed' else '<p>The first start downloads large model files. This page refreshes automatically. There is no need to install extensions yourself.</p>') + '</main>').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'")
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = http.server.ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def main():
    setup = Setup()
    setup.marker.unlink(missing_ok=True)
    server = status_server(setup)
    try:
        setup.install()
        setup.state('installing', 'Loading ComfyUI and checking the workflow')
        server.shutdown()
        server.server_close()
        server = None
        setup.run(['/start_comfyui.sh', *shlex.split(os.environ.get('EXTRA_ARGS', ''))])
        setup.validate_runtime()
        setup.state('ready', 'Ready', 'Open Workflows → NWTIA-Krea2-first-image. The model and required node types are available.')
        setup.marker.write_text(json.dumps({'version': setup.lock['version'], 'checked_at': time.time()}))
    except Exception as exc:
        setup.marker.unlink(missing_ok=True)
        setup.state('failed', 'Setup could not finish', str(exc) if isinstance(exc, SetupError) else 'Unexpected setup error. See nwtia-install.log.')
        if server is None:
            subprocess.run(['fuser', '-k', '3001/tcp'], check=False)
            server = status_server(setup)
        # Keep the diagnostic page available, never a broken ComfyUI canvas.
        # This does not stop RunPod billing or create/restart any Pod.
        threading.Event().wait()


if __name__ == '__main__':
    if sys.argv[1:] == ['--install-only']:
        try:
            setup = Setup()
            setup.install()
            setup.state('installed', 'Files verified', 'Restart ComfyUI to load the extensions. Runtime checks run on the next normal Pod boot.')
        except SetupError as exc:
            print('[NWTIA] SETUP FAILED: ' + str(exc), file=sys.stderr)
            sys.exit(1)
    else:
        main()
