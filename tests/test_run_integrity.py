"""A run records only what the job left behind once every process it started has stopped,
and its commit and dirty state describe the bytes that were copied."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from reprojob import run as run_mod
from tests._helpers import make_repo, toy_job
from tests.test_run import _pid_is_alive

SUBREAPER = run_mod._prctl_subreaper(None) is not None

# A writer in its own session, with no pipes back to the job: killpg cannot reach it and
# reprojob does not wait for it.
ESCAPING_WRITER = (
    "import subprocess, sys, time\n"
    "code = ('import time\\n'\n"
    '        \'f = open("out.bin", "wb")\\n\'\n'
    "        'for i in range(50):\\n'\n"
    "        '    f.write(b\"x\" * 10000); f.flush(); time.sleep(0.1)\\n')\n"
    "p = subprocess.Popen([sys.executable, '-c', code], start_new_session=True,\n"
    "                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
    "                     stderr=subprocess.DEVNULL)\n"
    "open('writer.pid', 'w').write(str(p.pid))\n"
    "time.sleep(1)\n"
)

# A helper in its own session that has finished before the job exits.
FINISHED_HELPER = (
    "import subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True,\n"
    "                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
    "                 stderr=subprocess.DEVNULL)\n"
    "time.sleep(1)\n"
)


# A helper in its own session that keeps the job's output open. It ends by itself after 20 seconds.
OUTPUT_HOLDER = (
    "import subprocess, sys\n"
    "print('before', flush=True)\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)\n"
    "open('holder.pid', 'w').write(str(p.pid))\n"
)


class _TmpCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()


@unittest.skipUnless(SUBREAPER, "needs the Linux child subreaper (prctl)")
class EscapedProcessTests(_TmpCase):
    def test_a_writer_in_its_own_session_is_stopped_and_the_run_fails(self) -> None:
        job = toy_job(command=["{python}", "-c", ESCAPING_WRITER])
        del job["expect_stdout"]
        root = make_repo(self.tmp, {"bg": job})
        out = self.tmp / "out"
        pid = 0
        try:
            with self.assertRaisesRegex(run_mod.JobError, "outside its process group"):
                run_mod.run("bg", root, out, keep_work=True)
            pid = int((out / "work/toy/sub/writer.pid").read_text())
            self.assertFalse(_pid_is_alive(pid), "the writer is still running")
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("1 process(es)", manifest["post_run_error"])
            size = (out / "work/toy/sub/out.bin").stat().st_size
            time.sleep(0.5)
            self.assertEqual((out / "work/toy/sub/out.bin").stat().st_size, size)
        finally:
            if pid:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)

    def test_a_helper_that_already_finished_is_not_an_error(self) -> None:
        job = toy_job(command=["{python}", "-c", FINISHED_HELPER])
        del job["expect_stdout"]
        root = make_repo(self.tmp, {"done": job})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("done", root, out), 0)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIsNone(manifest["post_run_error"])

    def test_an_existing_subreaper_flag_is_kept_and_still_used(self) -> None:
        job = toy_job(command=["{python}", "-c", ESCAPING_WRITER])
        del job["expect_stdout"]
        root = make_repo(self.tmp, {"bg": job})
        out = self.tmp / "out"
        pid = 0
        self.assertTrue(run_mod._prctl_subreaper(True))
        try:
            with self.assertRaisesRegex(run_mod.JobError, "outside its process group"):
                run_mod.run("bg", root, out, keep_work=True)
            self.assertIs(run_mod._prctl_subreaper(None), True)
            pid = int((out / "work/toy/sub/writer.pid").read_text())
            self.assertFalse(_pid_is_alive(pid), "the writer is still running")
        finally:
            run_mod._prctl_subreaper(False)
            if pid:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)

    def test_a_run_that_cannot_adopt_says_so(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        with (
            mock.patch.object(run_mod, "_prctl_subreaper", return_value=None),
            self.assertRaisesRegex(run_mod.JobError, "could not check for processes"),
        ):
            run_mod.run("toy", root, self.tmp / "out")

    def test_the_subreaper_flag_is_switched_off_again(self) -> None:
        job = toy_job()
        root = make_repo(self.tmp, {"toy": job})
        run_mod.run("toy", root, self.tmp / "out")
        self.assertIs(run_mod._prctl_subreaper(None), False)


class ChildListTests(_TmpCase):
    def test_reads_parent_group_and_state_from_stat(self) -> None:
        proc = self.tmp / "proc"
        for pid, stat in (
            ("10", "10 (a b) c) S 1 10 10"),
            ("11", "11 (x) Z 1 7 7"),
            ("12", "12 (y) S 2 12 12"),
            ("self", "ignored"),
        ):
            (proc / pid).mkdir(parents=True)
            (proc / pid / "stat").write_text(stat + " 0 0\n")
        (proc / "13").mkdir()
        self.assertEqual(run_mod._children(1, proc), {10: (10, False), 11: (7, True)})


class CommitCheckTests(_TmpCase):
    def test_a_change_during_the_copy_marks_the_inputs_dirty(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        real = run_mod.copy_inputs

        def changed_during_copy(src: Path, paths: list[str], work: Path) -> None:
            (src / "toy/sub/input.txt").write_text("changed after the git check\n")
            real(src, paths, work)

        with mock.patch.object(run_mod, "copy_inputs", changed_during_copy):
            run_mod.run("toy", root, self.tmp / "out")
        manifest = json.loads((self.tmp / "out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], True)

    def test_a_change_undone_after_the_copy_still_counts(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        real = run_mod.copy_inputs
        target = root / "toy/sub/input.txt"
        original = target.read_bytes()

        def changed_then_restored(src: Path, paths: list[str], work: Path) -> None:
            target.write_text("changed for a moment\n")
            real(src, paths, work)
            target.write_bytes(original)

        with mock.patch.object(run_mod, "copy_inputs", changed_then_restored):
            run_mod.run("toy", root, self.tmp / "out")
        manifest = json.loads((self.tmp / "out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], True)

    def test_index_flags_do_not_hide_a_change_during_the_copy(self) -> None:
        from tests._helpers import git

        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                tmp = self.tmp / flag.strip("-")
                tmp.mkdir()
                root = make_repo(tmp, {"toy": toy_job()})
                git(root, "update-index", flag, "toy/sub/input.txt")
                real = run_mod.copy_inputs
                target = root / "toy/sub/input.txt"
                original = target.read_bytes()

                def changed_then_restored(
                    src: Path,
                    paths: list[str],
                    work: Path,
                    target: Path = target,
                    original: bytes = original,
                    real=real,
                ) -> None:
                    target.write_text("changed for a moment\n")
                    real(src, paths, work)
                    target.write_bytes(original)

                with mock.patch.object(run_mod, "copy_inputs", changed_then_restored):
                    run_mod.run("toy", root, tmp / "out")
                manifest = json.loads((tmp / "out/manifest.json").read_text(encoding="utf-8"))
                self.assertIs(manifest["inputs_dirty"], True)

    def test_an_untouched_clean_checkout_stays_clean(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        (root / "toy/sub/__pycache__").mkdir()
        (root / "toy/sub/__pycache__/x.pyc").write_bytes(b"ignored")
        (root / ".gitignore").write_text("__pycache__/\n")
        from tests._helpers import git

        git(root, "add", ".gitignore")
        git(root, "commit", "-q", "-m", "ignore caches")
        run_mod.run("toy", root, self.tmp / "out")
        manifest = json.loads((self.tmp / "out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], False)

    def test_a_relative_output_folder_is_checked_against_the_commit(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            run_mod.run("toy", root, Path("relative-out"))
        finally:
            os.chdir(cwd)
        manifest = json.loads((self.tmp / "relative-out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], False)


@unittest.skipUnless(SUBREAPER, "needs the Linux child subreaper (prctl)")
class SubreaperResetTests(_TmpCase):
    def test_the_flag_is_switched_off_when_waiting_fails(self) -> None:
        out = self.tmp / "out"
        out.mkdir()
        with (
            mock.patch.object(run_mod.subprocess.Popen, "wait", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            run_mod._execute([sys.executable, "-c", "pass"], self.tmp, {}, out, 5, 1000)
        self.assertIs(run_mod._prctl_subreaper(None), False)


class ReviewRoundTwoTests(_TmpCase):
    def _subfolder_repo(self) -> Path:
        from tests._helpers import git

        outer = self.tmp / "outer"
        root = make_repo(outer, {"toy": toy_job()})
        shutil.rmtree(root / ".git")
        # A folder of the same name at the top must not be taken for the project's.
        (outer / "toy").mkdir()
        (outer / "toy" / "other.txt").write_text("not the project\n")
        git(outer, "init", "-q")
        git(outer, "add", "-A")
        git(outer, "commit", "-q", "-m", "project in a subfolder")
        return root

    def test_a_project_in_a_subfolder_is_compared_with_its_own_tree(self) -> None:
        root = self._subfolder_repo()
        run_mod.run("toy", root, self.tmp / "clean")
        clean = json.loads((self.tmp / "clean/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(clean["inputs_dirty"], False)

        real = run_mod.copy_inputs
        target = root / "toy/sub/input.txt"
        original = target.read_bytes()

        def changed_then_restored(src: Path, paths: list[str], work: Path) -> None:
            target.write_text("changed for a moment\n")
            real(src, paths, work)
            target.write_bytes(original)

        with mock.patch.object(run_mod, "copy_inputs", changed_then_restored):
            run_mod.run("toy", root, self.tmp / "raced")
        raced = json.loads((self.tmp / "raced/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(raced["inputs_dirty"], True)

    def test_line_ending_attributes_outside_paths_keep_a_clean_checkout_clean(self) -> None:
        from tests._helpers import git

        root = make_repo(self.tmp, {"toy": toy_job()})
        (root / ".gitattributes").write_text("*.csv text eol=crlf\n")
        (root / "toy/sub/table.csv").write_bytes(b"a,b\n1,2\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "csv with crlf on checkout")
        (root / "toy/sub/table.csv").unlink()
        git(root, "checkout", "--", "toy/sub/table.csv")
        self.assertIn(b"\r\n", (root / "toy/sub/table.csv").read_bytes())
        run_mod.run("toy", root, self.tmp / "out")
        manifest = json.loads((self.tmp / "out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], False)

    def test_tracked_files_in_skipped_folders_do_not_count(self) -> None:
        from tests._helpers import git

        root = make_repo(self.tmp, {"toy": toy_job()})
        (root / "toy/sub/__pycache__").mkdir()
        (root / "toy/sub/__pycache__/cached.pyc").write_bytes(b"tracked by mistake")
        git(root, "add", "-f", "toy/sub/__pycache__/cached.pyc")
        git(root, "commit", "-q", "-m", "a tracked cache file")
        run_mod.run("toy", root, self.tmp / "out")
        manifest = json.loads((self.tmp / "out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], False)

    @unittest.skipUnless(SUBREAPER, "needs the Linux child subreaper (prctl)")
    def test_two_runs_in_two_threads_leave_each_other_alone(self) -> None:
        import threading

        jobs = {
            "short": toy_job(command=["{python}", "-c", "import time; time.sleep(1)"]),
            "long": toy_job(command=["{python}", "-c", "import time; time.sleep(3)"]),
        }
        for job in jobs.values():
            del job["expect_stdout"]
        root = make_repo(self.tmp, jobs)
        results: dict[str, object] = {}

        def go(name: str) -> None:
            try:
                results[name] = run_mod.run(name, root, self.tmp / f"out-{name}")
            except run_mod.JobError as exc:
                results[name] = exc

        threads = [threading.Thread(target=go, args=(n,)) for n in ("long", "short")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(results, {"long": 0, "short": 0})
        self.assertIs(run_mod._prctl_subreaper(None), False)

    @unittest.skipUnless(SUBREAPER, "needs the Linux child subreaper (prctl)")
    def test_a_helper_that_ended_by_itself_is_not_reported_as_stopped(self) -> None:
        job = toy_job(command=["sh", "-c", "(sleep 0.1 &) ; sleep 1; echo done"])
        del job["expect_stdout"]
        root = make_repo(self.tmp, {"helper": job})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("helper", root, out), 0)
        self.assertNotIn("stopped processes", (out / "stderr.txt").read_text(encoding="utf-8"))

    def test_a_job_that_never_started_is_not_unchecked(self) -> None:
        out = self.tmp / "out"
        out.mkdir()
        report: dict[str, object] = {}
        with mock.patch.object(run_mod, "_prctl_subreaper", return_value=None):
            result = run_mod._execute([str(self.tmp / "no-such-program")], self.tmp, {}, out, 5, 100, report)
        self.assertIsNotNone(result[4])
        self.assertIs(report["unchecked"], False)


@unittest.skipUnless(os.name == "posix", "needs sessions")
class HeldOutputTests(_TmpCase):
    """Without the child subreaper (macOS), a process in its own session cannot be stopped."""

    def _run(
        self, code: str, *, still_there: bool = True, **overrides: Any
    ) -> tuple[float, dict[str, Any], Path]:
        job = toy_job(command=["{python}", "-c", code])
        del job["expect_stdout"]
        root = make_repo(self.tmp, {"holder": job})
        out = self.tmp / "out"
        started = time.monotonic()
        with (
            mock.patch.object(run_mod, "_prctl_subreaper", return_value=None),
            mock.patch.object(run_mod, "OUTPUT_DRAIN_SECONDS", 1.0),
            self.assertRaisesRegex(run_mod.JobError, "still had the job's output open 1 seconds after"),
        ):
            run_mod.run("holder", root, out, **overrides)
        took = time.monotonic() - started
        pid = int((out / "results/toy/sub/holder.pid").read_text())
        if still_there:
            self.assertTrue(_pid_is_alive(pid), "the holder ended before the run, so this shows nothing")
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        return took, json.loads((out / "manifest.json").read_text(encoding="utf-8")), out

    def test_a_run_does_not_wait_for_a_process_that_keeps_the_output_open(self) -> None:
        took, manifest, out = self._run(OUTPUT_HOLDER)
        self.assertLess(took, 15)
        self.assertEqual((manifest["exit_code"], manifest["timed_out"]), (0, False))
        self.assertIn("output open", manifest["post_run_error"])
        # What the job wrote before that is in the log, and the digest is of that log.
        self.assertEqual((out / "stdout.txt").read_bytes(), b"before\n")
        self.assertEqual(manifest["stdout_sha256"], hashlib.sha256(b"before\n").hexdigest())

    def test_a_timed_out_run_does_not_wait_for_it_either(self) -> None:
        took, manifest, _ = self._run(OUTPUT_HOLDER + "import time; time.sleep(20)\n", timeout_seconds=2)
        self.assertLess(took, 15)
        self.assertEqual((manifest["exit_code"], manifest["timed_out"]), (124, True))

    def test_a_process_that_never_stops_writing_does_not_hold_the_run(self) -> None:
        # It ends when the run closes the pipe, so it may be gone afterwards.
        writer = OUTPUT_HOLDER.replace(
            "import time; time.sleep(20)",
            "import os, time; t = time.time()\\nwhile time.time() < t + 20: os.write(1, b\\'y\\' * 4096)",
        )
        took, manifest, out = self._run(writer, still_there=False, max_log_bytes=1000)
        self.assertLess(took, 15)
        self.assertTrue(manifest["output_truncated"])
        self.assertEqual((out / "stdout.txt").stat().st_size, 1000)


class ResultDigestTests(_TmpCase):
    def test_the_digest_is_of_the_copied_bytes(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        out = self.tmp / "out"
        real = shutil.copy2

        def drifting_copy(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> object:
            result = real(src, dst)
            if Path(dst).name == "made.txt" and "results" in Path(dst).parts:
                Path(dst).write_text("changed while copying\n")
            return result

        with (
            mock.patch.object(run_mod.shutil, "copy2", drifting_copy),
            self.assertRaisesRegex(run_mod.JobError, "changed while it was being recorded"),
        ):
            run_mod.run("toy", root, out)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        made = next(r for r in manifest["results"] if r["path"].endswith("made.txt"))
        self.assertEqual(made["sha256"], hashlib.sha256(b"changed while copying\n").hexdigest())


class ReviewRoundThreeTests(_TmpCase):
    def test_a_submodule_inside_the_paths_keeps_a_clean_checkout_clean(self) -> None:
        from tests._helpers import git

        lib = self.tmp / "lib"
        lib.mkdir()
        git(lib, "init", "-q")
        (lib / "lib.txt").write_text("library\n")
        git(lib, "add", "-A")
        git(lib, "commit", "-q", "-m", "library")
        root = make_repo(self.tmp / "proj", {"toy": toy_job()})
        git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "toy/sub/lib")
        git(root, "commit", "-q", "-m", "a submodule inside the paths")
        self.assertTrue((root / "toy/sub/lib/.git").is_file())
        run_mod.run("toy", root, self.tmp / "out")
        manifest = json.loads((self.tmp / "out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], False)

    def _crlf_at_the_top(self) -> Path:
        from tests._helpers import git

        outer = self.tmp / "outer"
        root = make_repo(outer, {"toy": toy_job()})
        shutil.rmtree(root / ".git")
        git(outer, "init", "-q")
        (outer / ".gitattributes").write_text("*.txt text eol=crlf\n")
        git(outer, "add", "-A")
        git(outer, "commit", "-q", "-m", "project in proj/, attributes at the top")
        for path in (root / "toy").rglob("*.txt"):
            path.unlink()
        git(outer, "checkout", "--", ".")
        self.assertIn(b"\r\n", (root / "toy/sub/input.txt").read_bytes())
        return root

    def test_attributes_above_a_subfolder_project_keep_a_clean_checkout_clean(self) -> None:
        root = self._crlf_at_the_top()
        run_mod.run("toy", root, self.tmp / "out")
        manifest = json.loads((self.tmp / "out/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(manifest["inputs_dirty"], False)

    def test_a_change_is_still_seen_with_attributes_above_the_project(self) -> None:
        root = self._crlf_at_the_top()
        real = run_mod.copy_inputs
        target = root / "toy/sub/input.txt"
        original = target.read_bytes()

        def changed_then_restored(src: Path, paths: list[str], work: Path) -> None:
            target.write_bytes(b"changed for a moment\r\n")
            real(src, paths, work)
            target.write_bytes(original)

        with mock.patch.object(run_mod, "copy_inputs", changed_then_restored):
            run_mod.run("toy", root, self.tmp / "raced")
        raced = json.loads((self.tmp / "raced/manifest.json").read_text(encoding="utf-8"))
        self.assertIs(raced["inputs_dirty"], True)


if __name__ == "__main__":
    sys.exit(unittest.main())
