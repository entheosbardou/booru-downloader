"""Durable collection checks for the application's single worker process."""
import json
import threading
import time


class DownloadCheckQueue:
    def __init__(self, directory, check, logger):
        self.directory = directory
        self.check = check
        self.logger = logger
        self.lock = threading.Lock()
        self.wake = threading.Event()

    def status(self, collection_id):
        with self.lock:
            return self._read(collection_id)

    def _read(self, collection_id):
        path = self.directory / f'{collection_id}.json'
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return dict(status='idle')

    def _save(self, collection_id, state):
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f'{collection_id}.json'
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(state), encoding='utf-8')
        temporary.replace(path)

    def enqueue(self, collection_id):
        with self.lock:
            state = self._read(collection_id)
            if state['status'] not in ('queued', 'running'):
                state = dict(status='queued', queued_at=time.time())
                self._save(collection_id, state)
        self.wake.set()
        return state

    def run_next(self):
        with self.lock:
            pending = []
            for path in self.directory.glob('*.json'):
                collection_id = int(path.stem)
                state = self._read(collection_id)
                # A running entry found here was interrupted by a process restart.
                if state['status'] in ('queued', 'running'):
                    pending.append((state['queued_at'], collection_id))
            if not pending:
                return False
            queued_at, collection_id = min(pending)
            self._save(collection_id, dict(status='running', queued_at=queued_at))

        try:
            result = self.check(collection_id)
            state = dict(status='failed' if 'error' in result else 'done', **result)
        except Exception:
            self.logger.exception('Download check failed for collection %s', collection_id)
            state = dict(status='failed', error='The download check failed. Please retry.')
        with self.lock:
            self._save(collection_id, state)
        return True

    def run(self):
        while True:
            self.wake.clear()
            try:
                if self.run_next():
                    continue
            except OSError:
                self.logger.exception('Could not access the download check queue')
                self.wake.wait(5)
                continue
            self.wake.wait()
