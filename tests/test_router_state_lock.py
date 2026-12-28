"""Concurrency regression tests for SmartRouter's shared mutable state."""
import threading
import unittest
from unittest.mock import patch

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
        writer_started = threading.Event()

        def read():
            try:
                read_result.append(reader(router))
            except BaseException as exc:  # surface worker-thread failures in the test
                thread_errors.append(exc)

        def write():
            try:
                writer_started.set()
                writer(router)
            except BaseException as exc:
                thread_errors.append(exc)

        with patch("core.router.time.time", return_value=100.0):
            read_thread = threading.Thread(target=read)
            read_thread.start()
            self.assertTrue(mapping.value_read.wait(timeout=2), "reader did not reach stale value")
            write_thread = threading.Thread(target=write)
            write_thread.start()
            self.assertTrue(writer_started.wait(timeout=2), "writer did not start")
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

    def test_expired_slow_model_cleanup_cannot_erase_concurrent_refresh(self):
        self._assert_refresh_survives_expired_cleanup(
            "_slow_models",
            "model-a",
            lambda router: router._is_slow("model-a"),
            lambda router: router._mark_slow("model-a"),
        )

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

        threads = [threading.Thread(target=exercise, args=(i,)) for i in range(workers)]
        errors = []

        def guarded(thread):
            try:
                thread()
            except BaseException as exc:
                errors.append(exc)

        # Run the same workload through independent threads while collecting errors.
        wrapped = []
        for thread in threads:
            target = thread.run
            thread.run = lambda target=target: guarded(target)
            wrapped.append(thread)
        for thread in wrapped:
            thread.start()
        for thread in wrapped:
            thread.join(timeout=5)

        self.assertTrue(all(not thread.is_alive() for thread in wrapped))
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
