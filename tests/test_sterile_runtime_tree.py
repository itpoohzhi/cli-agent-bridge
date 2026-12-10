from __future__ import annotations

import errno
import os
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.sterile_runtime_tree import verify_qoder_runtime_plugins_tree

_DIRTY = (False, "zero_canon_dirty_home")


@contextmanager
def _runtime_tree(
    *, chain: bool = True, runtime_mode: int = 0o755
) -> Iterator[Path]:
    """Create a private home with an optional complete runtime chain."""
    with TemporaryDirectory() as temporary:
        qoder = Path(temporary) / ".qoder"
        qoder.mkdir(mode=0o700)
        qoder.chmod(0o700)
        if chain:
            current = qoder
            for name in ("plugins", "data", "security-scan"):
                current = current / name
                current.mkdir()
                current.chmod(runtime_mode)
        yield qoder


def _chain_nodes(qoder: Path) -> tuple[Path, Path, Path]:
    """Return each required runtime directory."""
    plugins = qoder / "plugins"
    data = plugins / "data"
    return plugins, data, data / "security-scan"


def _add_payload(directory: Path, kind: str) -> None:
    """Create one representative forbidden entry."""
    target = directory / kind
    if kind == "hooks":
        target.mkdir()
    elif kind == "fifo":
        os.mkfifo(target, 0o600)
    elif kind == "executable":
        target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        target.chmod(0o700)
    elif kind == "symlink":
        target.symlink_to(directory, target_is_directory=True)
    else:
        target.write_text("{}", encoding="utf-8")


class SterileRuntimeTreeTests(unittest.TestCase):
    def test_absent_plugins(self) -> None:
        with _runtime_tree(chain=False) as qoder:
            self.assertEqual(
                verify_qoder_runtime_plugins_tree(qoder), (True, "absent")
            )

    def test_valid_modes_and_open_bound(self) -> None:
        original_open = os.open
        for mode in (0o700, 0o755):
            for chain in (False, True):
                with self.subTest(mode=oct(mode), chain=chain):
                    calls: list[int] = []

                    def counted_open(
                        path: str | os.PathLike[str],
                        flags: int,
                        mode: int = 0o777,
                        *,
                        dir_fd: int | None = None,
                    ) -> int:
                        calls.append(flags)
                        return original_open(path, flags, mode, dir_fd=dir_fd)

                    with _runtime_tree(chain=chain, runtime_mode=mode) as qoder:
                        with patch.object(os, "open", new=counted_open):
                            result = verify_qoder_runtime_plugins_tree(qoder)
                    self.assertEqual(result, (True, "ok" if chain else "absent"))
                    self.assertEqual(len(calls), 4 if chain else 2)
                    self.assertLessEqual(len(calls), 4)
                    required = os.O_DIRECTORY | os.O_NOFOLLOW
                    for flags in calls:
                        self.assertEqual(flags, os.O_RDONLY | required)

    def test_symlinks_at_every_runtime_step(self) -> None:
        for index in range(3):
            with self.subTest(index=index), _runtime_tree() as qoder:
                node = _chain_nodes(qoder)[index]
                target = qoder.parent / "target"
                node.rename(target)
                node.symlink_to(target, target_is_directory=True)
                self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)

    def test_dangling_plugins_symlink_is_not_absent(self) -> None:
        with _runtime_tree(chain=False) as qoder:
            (qoder / "plugins").symlink_to(qoder.parent / "missing")
            self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)

    def test_nofollow_errno_variants_at_every_step(self) -> None:
        original_open = os.open
        for component in ("plugins", "data", "security-scan"):
            for error_number in (errno.ENOTDIR, errno.ELOOP):
                with self.subTest(component=component, errno=error_number):
                    seen: list[int] = []

                    def failing_open(
                        path: str | os.PathLike[str],
                        flags: int,
                        mode: int = 0o777,
                        *,
                        dir_fd: int | None = None,
                    ) -> int:
                        if os.fspath(path) == component:
                            seen.append(flags)
                            raise OSError(error_number, "blocked symlink")
                        return original_open(path, flags, mode, dir_fd=dir_fd)

                    with _runtime_tree() as qoder:
                        with patch.object(os, "open", new=failing_open):
                            result = verify_qoder_runtime_plugins_tree(qoder)
                    self.assertEqual(result, _DIRTY)
                    self.assertEqual(len(seen), 1)
                    self.assertTrue(seen[0] & os.O_NOFOLLOW)
                    self.assertTrue(seen[0] & os.O_DIRECTORY)

    def test_forbidden_entries_in_every_runtime_directory(self) -> None:
        for index in range(3):
            for kind in ("manifest.json", "hooks", "executable", "fifo", "symlink"):
                with self.subTest(index=index, kind=kind):
                    with _runtime_tree() as qoder:
                        _add_payload(_chain_nodes(qoder)[index], kind)
                        self.assertEqual(
                            verify_qoder_runtime_plugins_tree(qoder), _DIRTY
                        )

    def test_sibling_directories_in_plugins_and_data(self) -> None:
        for index in (0, 1):
            with self.subTest(index=index), _runtime_tree() as qoder:
                (_chain_nodes(qoder)[index] / "sibling").mkdir()
                self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)

    def test_missing_required_directories(self) -> None:
        for missing in ("data", "security-scan"):
            with self.subTest(missing=missing), _runtime_tree() as qoder:
                _, data, scan = _chain_nodes(qoder)
                scan.rmdir()
                if missing == "data":
                    data.rmdir()
                self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)

    def test_required_entries_must_be_directories(self) -> None:
        for index in range(3):
            with self.subTest(index=index), _runtime_tree() as qoder:
                nodes = _chain_nodes(qoder)
                for node in reversed(nodes[index:]):
                    node.rmdir()
                nodes[index].write_text("file", encoding="utf-8")
                self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)

    def test_qoder_requires_private_permissions(self) -> None:
        for mode in (0o755, 0o777, 0o750, 0o770):
            with self.subTest(mode=oct(mode)), _runtime_tree() as qoder:
                qoder.chmod(mode)
                self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)

    def test_runtime_directories_reject_writable_modes(self) -> None:
        for index in range(3):
            for mode in (0o775, 0o777, 0o702):
                with self.subTest(index=index, mode=oct(mode)):
                    with _runtime_tree() as qoder:
                        _chain_nodes(qoder)[index].chmod(mode)
                        self.assertEqual(
                            verify_qoder_runtime_plugins_tree(qoder), _DIRTY
                        )

    def test_qoder_symlink_is_rejected(self) -> None:
        with _runtime_tree() as qoder:
            link = qoder.parent / "linked-qoder"
            link.symlink_to(qoder, target_is_directory=True)
            self.assertEqual(verify_qoder_runtime_plugins_tree(link), _DIRTY)

    def test_missing_or_regular_file_qoder_is_rejected(self) -> None:
        with TemporaryDirectory() as temporary:
            qoder = Path(temporary) / ".qoder"
            self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)
            qoder.write_text("file", encoding="utf-8")
            qoder.chmod(0o600)
            self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)

    def test_explicit_owner(self) -> None:
        with _runtime_tree() as qoder:
            uid = os.getuid()
            self.assertEqual(
                verify_qoder_runtime_plugins_tree(qoder, expected_uid=uid),
                (True, "ok"),
            )
            self.assertEqual(
                verify_qoder_runtime_plugins_tree(qoder, expected_uid=uid + 1),
                _DIRTY,
            )

    def test_permission_error_fails_closed(self) -> None:
        def denied_open(
            path: str | os.PathLike[str],
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            del path, flags, mode, dir_fd
            raise PermissionError(errno.EACCES, "access denied")

        with _runtime_tree() as qoder:
            with patch.object(os, "open", new=denied_open):
                self.assertEqual(verify_qoder_runtime_plugins_tree(qoder), _DIRTY)


if __name__ == "__main__":
    unittest.main()
