"""Concurrency regression tests for SmartRouter's shared mutable state."""
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.router import SmartRouter


class _BlockingDict(dict):
    """Pause after reading an expired value to make the stale-cleanup race deterministic."""

    def __init__(self, *args, block_key, **kwargs):
        super().__init__(*args, **kwargs)
        self.block_key = block_key
        self.value_read = threading.Event()
        self.release_read = threading.Event()
        self._blocked_once = False

    def get(self, key, default=None):
        value = super().get(key, default)
        if key == self.block_key and not self._blocked_once:
            self._blocked_once = True
            self.value_read.set()
            if not self.release_read.wait(timeout=5):
                raise AssertionError("test did not release blocked dictionary read")
        return value


class RouterSharedStateLockTests(unittest.TestCase):
    def _assert_refresh_survives_expired_cleanup(self, mapping_name, key, reader, writer):
        router = SmartRouter()
        mapping = _BlockingDict({key: 99.0}, block_key=key)
        setattr(router, mapping_name, mapping)
        read_result = []
        thread_errors = []
        writer_attempting_lock = threading.Event()
        writer_done = threading.Event()

        class _ObservedLock:
            def __init__(self):
                self._lock = threading.Lock()

            def __enter__(self):
                if threading.current_thread().name == "state-writer":
                    writer_attempting_lock.set()
                self._lock.acquire()
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                self._lock.release()
                return False

        router._state_lock = _ObservedLock()

        def read():
            try:
                read_result.append(reader(router))
            except BaseException as exc:  # surface worker-thread failures in the test
                thread_errors.append(exc)

        def write():
            try:
                writer(router)
            except BaseException as exc:
                thread_errors.append(exc)
            finally:
                writer_done.set()

        with patch("core.router.time.time", return_value=100.0):
            read_thread = threading.Thread(target=read)
            read_thread.start()
            self.assertTrue(mapping.value_read.wait(timeout=2), "reader did not reach stale value")
            write_thread = threading.Thread(target=write, name="state-writer")
            write_thread.start()
            self.assertTrue(writer_attempting_lock.wait(timeout=2), "writer did not attempt the state lock")
            self.assertFalse(writer_done.wait(timeout=0.05), "writer was not blocked by the reader's lock")
            mapping.release_read.set()
            read_thread.join(timeout=2)
            write_thread.join(timeout=2)

        self.assertFalse(read_thread.is_alive(), "reader thread did not finish")
        self.assertFalse(write_thread.is_alive(), "writer thread did not finish")
        self.assertEqual(thread_errors, [])
        self.assertEqual(read_result, [False])
        self.assertGreater(mapping[key], 100.0)

    def test_expired_model_ban_cleanup_cannot_erase_concurrent_renewal(self):
        self._assert_refresh_survives_expired_cleanup(
            "blacklist",
            "*+model-a",
            lambda router: router._is_model_banned("model-a"),
            lambda router: router._ban("key-a", "model-a", 500, "model"),
        )

    def test_expired_key_ban_cleanup_cannot_erase_concurrent_renewal(self):
        self._assert_refresh_survives_expired_cleanup(
            "blacklist",
            "key-a+*",
            lambda router: router._is_key_banned("key-a", "model-a"),
            lambda router: router._ban("key-a", "model-a", 500, "key"),
        )

    def test_expired_key_model_ban_cleanup_cannot_erase_concurrent_renewal(self):
        self._assert_refresh_survives_expired_cleanup(
            "blacklist",
            "key-a+model-a",
            lambda router: router._is_key_banned("key-a", "model-a"),
            lambda router: router._ban("key-a", "model-a", 500, "combo"),
        )

    def test_expired_slow_model_cleanup_cannot_erase_concurrent_refresh(self):
        self._assert_refresh_survives_expired_cleanup(
            "_slow_models",
            "model-a",
            lambda router: router._is_slow("model-a"),
            lambda router: router._mark_slow("model-a"),
        )

    def test_shared_state_methods_support_router_without_init(self):
        router = SmartRouter.__new__(SmartRouter)
        router.blacklist = {}
        router._slow_models = {}

        router._ban("key-a", "model-a", 500, "model")
        self.assertTrue(router._is_model_banned("model-a"))
        router._ban("key-a", "model-b", 500, "key")
        self.assertTrue(router._is_key_banned("key-a", "model-b"))
        router._ban("key-a", "model-c", 500, "combo")
        self.assertTrue(router._is_key_banned("key-a", "model-c"))
        router._mark_slow("model-a")
        self.assertTrue(router._is_slow("model-a"))
        self.assertFalse(router.yakin_zamanda_asiri_yuk_var_mi())

    def test_parallel_shared_state_reads_and_writes_complete(self):
        router = SmartRouter()
        workers = 12
        barrier = threading.Barrier(workers)

        def exercise(index):
            barrier.wait(timeout=5)
            model = f"model-{index % 3}"
            mail = f"key-{index % 4}"
            for _ in range(100):
                router._ban(mail, model, 60, "combo")
                router._is_model_banned(model)
                router._is_key_banned(mail, model)
                router._mark_slow(model)
                router._is_slow(model)
                router.yakin_zamanda_asiri_yuk_var_mi()

        errors = []

        def guarded(index):
            try:
                exercise(index)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=guarded, args=(i,)) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
