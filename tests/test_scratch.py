"""The hourly sweep of the Bots' own scratch, /workspace in their containers (scratch.py, TWHermesAgents #363)."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import zipfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if not sys.platform.startswith("linux"):
    raise unittest.SkipTest("the Bots' scratch is on the Oracle VM")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from thornswood_brokers import scratch, wire
from thornswood_guard.policy import Policy

DAY = 86400
OBJECT = b"\x7fELF\x02\x01\x01" + b"\0" * 9 + b"\x01\x00\x3e\x00" + b"\0" * 5000
PROGRAM = b"\x7fELF\x02\x01\x01" + b"\0" * 9 + b"\x03\x00\x3e\x00" + b"\0" * 5000


def blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class Scratch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.work, self.images, self.proc = t / "work", t / "images", t / "proc"
        self.images.mkdir()
        self.proc.mkdir()
        data = deepcopy(Policy.load().data)
        data["tier_a_disk"].update(work_root=str(self.work), images=str(self.images))
        self.policy = SimpleNamespace(data=data, bots=["wisp", "echo"])
        for bot in self.policy.bots:
            (self.work / bot).mkdir(parents=True)
        self.closed, self.running, self.github, self.asked, self.said = {4100, 4200}, set(), set(), [], []
        # A file's change time cannot be set back, so the tests look at it from four days on.
        self.now = time.time() + 4 * DAY
        self.recorded(0)

    def recorded(self, since: float) -> None:
        (self.images / "scratch.json").write_text(json.dumps({"reads_since": {b: since for b in self.policy.bots}}))

    def put(self, path: str, data: bytes = b"text\n", *, github: bool = False, bot: str = "wisp") -> Path:
        f = self.work / bot / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        if github:
            self.github.add(blob(data))
        return f

    def call(self, path, op, args, **_):
        self.asked.append(op)
        if op == "bot_turns":
            return {"bots": {b: {"running": b in self.running} for b in self.policy.bots}}
        if op == "closed_issues":
            return {"closed": [n for n in args["numbers"] if n in self.closed]}
        self.assertEqual(op, "published_objects")
        return {"published": [o for o in args["objects"] if o in self.github]}

    def sweep(self, **more) -> int:
        self.said, self.asked = [], []
        return scratch.sweep(self.policy, self.call, self.said.append, proc=self.proc, clock=lambda: self.now,
                             mounted=lambda p: True, **more)

    def names(self, bot: str = "wisp") -> list[str]:
        return sorted(os.listdir(self.work / bot))

    def git(self, *args: str, at: Path) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(at), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def clone(self, name: str) -> Path:
        """A git clone in Wisp's scratch whose one commit and files GitHub holds."""
        at = self.work / "wisp" / name
        at.mkdir()
        self.git("init", "-q", "-b", "main", at=at)
        self.put(f"{name}/a.txt", b"a\n")
        self.git("add", ".", at=at)
        self.git("commit", "-qm", "one", at=at)
        self.github |= set(self.git("rev-list", "--objects", "--no-object-names", "--all", at=at).split())
        return at

    # What goes

    def test_a_finished_folder_goes_when_github_holds_every_file(self):
        self.put("w4100/src/a.cpp", b"int a;\n", github=True)
        self.put("w4100/src/win.ps1", b"one\r\ntwo\r\n")
        self.github.add(blob(b"one\ntwo\n"))  # GitHub stores the line ends as LF
        self.put("w4100/build/a.o", OBJECT)
        self.put("w4100/src/__pycache__/b.cpython-313.pyc", b"\xf3\r\r\n" + b"\0" * 12)
        self.put("w4100/src/b.py", b"b = 1\n", github=True)
        (self.work / "wisp/w4100/link").symlink_to("src/a.cpp")
        self.github.add(blob(b"src/a.cpp"))
        self.assertEqual(self.sweep(), 0, self.said)
        self.assertEqual(self.names(), [])
        self.assertRegex(" ".join(self.said), r"cleared [\d.]+ MiB of wisp's scratch, its issues are closed and GitHub has it: w4100")

    def left(self, folder: str, bot: str = "wisp") -> list[str]:
        at = self.work / bot / folder
        return sorted(str(p.relative_to(at)) for p in at.rglob("*") if p.is_symlink() or not p.is_dir())

    def test_what_github_does_not_have_stays_where_it_is(self):
        self.put("w4100/src/bot.py", b"known\n", github=True)
        self.put("w4100/src/changed.py", b"changed, under a name GitHub knows\n")
        self.put("w4100/other/known.txt", b"known too\n", github=True)
        self.put("w4100/note.md", b"what I found\n")
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.left("w4100"), ["note.md", "src/changed.py"])
        self.assertFalse((self.work / "wisp/w4100/other").exists())
        said = " ".join(self.said)
        self.assertRegex(said, r"cleared [\d.]+ MiB of wisp's scratch, its issues are closed and GitHub has it: w4100")
        self.assertRegex(said, r"kept [\d.]+ MiB of wisp's scratch, GitHub does not have it: w4100")

    def test_a_link_out_of_the_folder_or_unknown_to_github_stays(self):
        for name, to in (("out", "/etc/passwd"), ("up", "../w8190/a"), ("new", "a.h"), ("known", "b.h")):
            f = self.work / "wisp/w4100" / name
            f.parent.mkdir(exist_ok=True)
            f.symlink_to(to)
            if name != "new":
                self.github.add(blob(to.encode()))
        os.mkfifo(self.work / "wisp/w4100/pipe")
        self.sweep()
        self.assertEqual(self.left("w4100"), ["new", "out", "pipe", "up"])

    def test_a_program_or_a_python_file_without_its_source_stays(self):
        self.put("w4100/setup/Setup.exe", b"MZ" + b"\0" * 5000)
        self.put("w4100/pip/native.so", PROGRAM)
        self.put("w4100/pip/__pycache__/gone.cpython-313.pyc", b"\xf3\r\r\n" + b"\0" * 12)
        self.sweep()
        self.assertEqual(self.left("w4100"), ["pip/__pycache__/gone.cpython-313.pyc", "pip/native.so", "setup/Setup.exe"])

    def test_what_came_compiled_in_a_download_stays(self):
        for name in ("w4100/lib/a.lib", "w8190/lib/b.o"):
            data = b"!<arch>\n" + b"\0" * 90 if name.endswith("lib") else OBJECT
            f = self.put(name, data)
            os.utime(f, (f.stat().st_atime, f.stat().st_mtime - 90 * DAY))
        self.put("w8190/lib/c.a", b"!<arch>\n" + b"\0" * 90)
        self.sweep()
        self.assertEqual((self.left("w4100"), self.left("w8190")), (["lib/a.lib"], ["lib/b.o", "lib/c.a"]))

    def archive(self, name: str, files: dict[str, bytes], link: str = "") -> None:
        f = self.work / "wisp" / name
        f.parent.mkdir(exist_ok=True)
        if name.endswith(".zip"):
            with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
                for n, data in files.items():
                    z.writestr(n, data)
            return
        with tarfile.open(f, "w:gz") as tar:
            for n, data in files.items():
                m = tarfile.TarInfo(n)
                m.size = len(data)
                tar.addfile(m, io.BytesIO(data))
            if link:
                m = tarfile.TarInfo("top/link")
                m.type, m.linkname = tarfile.SYMTYPE, link
                tar.addfile(m)

    def test_an_archive_goes_only_when_github_holds_all_that_is_in_it(self):
        self.github |= {blob(b"a\n"), blob(b"b\n"), blob(b"a.txt")}
        known = {"top/a.txt": b"a\n", "top/b.txt": b"b\r\n"}
        self.archive("w4100/main.tgz", known, link="a.txt")
        self.archive("w4100/main.zip", known)
        self.archive("w4100/head.tar.gz", known | {"top/c.txt": b"mine\n"})
        self.archive("w4100/head.zip", known | {"top/c.txt": b"mine\n"})
        self.archive("w4100/linked.tgz", known, link="elsewhere")
        self.archive("w4100/none.tgz", {})
        self.put("w4100/broken.tgz", b"\x1f\x8b not an archive")
        whole = (self.work / "wisp/w4100/main.tgz").read_bytes()
        self.put("w4100/cut.tgz", whole[:-20])
        self.put("w4100/broken.zip", b"PK not an archive")
        self.assertEqual(self.sweep(), 0, self.said)
        self.assertEqual(self.left("w4100"), ["broken.tgz", "broken.zip", "cut.tgz", "head.tar.gz", "head.zip",
                                              "linked.tgz", "none.tgz"])

    def test_an_archive_that_unpacks_to_too_much_stays(self):
        self.github.add(blob(b"a\n"))
        self.archive("w4100/main.tgz", {"a": b"a\n"})
        self.archive("w4100/main.zip", {"a": b"a\n"})
        with mock.patch.object(scratch, "ARCHIVE_MAX", 1):
            self.sweep()
        self.assertEqual(self.left("w4100"), ["main.tgz", "main.zip"])

    def test_a_file_that_cannot_be_read_stays_and_the_rest_goes(self):
        self.put("w4100/a.h", b"x\n", github=True)
        self.put("w4100/b.h", b"x\n")
        real = scratch.Box.blobs

        def blobs(box, path):
            if path.endswith("b.h"):
                raise OSError("Input/output error")
            return real(box, path)

        with mock.patch.object(scratch.Box, "blobs", blobs):
            self.sweep()
        self.assertEqual(self.left("w4100"), ["b.h"])

    def test_a_kept_folder_is_not_read_again_until_it_changes(self):
        note = self.put("w4100/note.md", b"what I found\n")
        self.sweep()
        self.assertIn("published_objects", self.asked)
        self.sweep()
        self.assertNotIn("published_objects", self.asked)
        note.unlink()
        self.put("w4100/other.md", b"known\n", github=True)
        self.sweep()
        self.assertEqual(self.names(), [])

    def test_an_open_issue_gives_up_its_compiled_objects_and_nothing_else(self):
        self.put("w8190/obj/a.cpp.o", OBJECT)
        self.put("w8190/obj/odd.o", b"a note with an odd name\n")
        self.put("w8190/tests", PROGRAM)
        self.put("w8190/a.cpp", b"int a;\n", github=True)
        self.assertEqual(self.sweep(), 0)
        left = sorted(str(p.relative_to(self.work / "wisp")) for p in (self.work / "wisp").rglob("*") if p.is_file())
        self.assertEqual(left, ["w8190/a.cpp", "w8190/obj/odd.o", "w8190/tests"])

    def test_a_folder_that_names_no_issue_or_an_open_one_stays(self):
        self.put("hdr/a.h", b"x\n", github=True)
        self.put("w4100-8190/a.h", b"x\n", github=True)
        self.put("ci-7024-51875031297/a.h", b"x\n", github=True)
        self.sweep()
        self.assertEqual(self.names(), ["ci-7024-51875031297", "hdr", "w4100-8190"])

    # What is in use

    def test_nothing_read_in_the_last_two_days_goes(self):
        self.put("w4100/a.h", b"x\n", github=True)
        read = self.put("w4200/a.h", b"x\n", github=True)
        old = self.now - 3 * DAY
        os.utime(read, (self.now - DAY, old))
        self.sweep()
        self.assertEqual(self.names(), ["w4200"])

    def test_a_bot_with_a_running_turn_is_left_alone(self):
        self.running = {"wisp"}
        self.put("w4100/a.h", b"x\n", github=True)
        self.put("w4100/a.h", b"x\n", github=True, bot="echo")
        self.sweep()
        self.assertEqual((self.names(), self.names("echo")), (["w4100"], []))

    def process(self, pid: int, cwd: Path, options: str = "rw,relatime") -> None:
        p = self.proc / str(pid)
        (p / "ns").mkdir(parents=True)
        (p / "fd").mkdir()
        (p / "ns" / "mnt").symlink_to(f"mnt:[{pid}]")
        (p / "cwd").symlink_to(cwd)
        (p / "maps").write_text("")
        dev = os.stat(self.work / "wisp").st_dev
        (p / "mountinfo").write_text(f"1 1 {os.major(dev)}:{os.minor(dev)} / /workspace {options} - ext4 /dev/loop0 rw\n")

    def test_a_folder_a_process_works_in_stays(self):
        self.policy.bots = ["wisp"]
        for name in ("w4100", "w4200"):
            self.put(f"{name}/a.h", b"x\n", github=True)
        self.process(7, self.work / "wisp" / "w4100")
        self.sweep()
        self.assertEqual(self.names(), ["w4100"])

    def test_a_path_that_cannot_be_named_keeps_everything_of_that_bot(self):
        self.policy.bots = ["wisp"]
        self.put("w4100/a.h", b"x\n", github=True)
        self.process(7, self.work)  # the same filesystem here, and no path inside the Bot's folder
        self.sweep()
        self.assertEqual(self.names(), ["w4100"])
        self.assertIn("that has no name", " ".join(self.said))

    def test_a_process_that_cannot_be_read_keeps_everything(self):
        with mock.patch.object(scratch.os, "readlink", side_effect=PermissionError):
            self.assertEqual(scratch.open_names({"wisp": SimpleNamespace(dev=1, root="/w")}), {"wisp": None})

    def test_objects_wait_until_reads_were_on_record_for_two_days(self):
        self.policy.bots = ["wisp"]
        (self.images / "scratch.json").unlink()
        self.put("w4100/a.h", b"x\n", github=True)
        self.put("w8190/a.o", OBJECT)
        self.sweep()
        self.assertIn("compiled objects wait: its reads are on record only since", " ".join(self.said))
        self.assertEqual(self.names(), ["w8190"])  # finished work does not wait
        # A container that started before the change still reads without a record: the two days start again.
        self.now += 3 * DAY
        self.process(7, self.work / "wisp", "rw,noatime")
        self.sweep()
        self.assertEqual(self.left("w8190"), ["a.o"])
        self.now += 3 * DAY
        (self.proc / "7" / "mountinfo").write_text("")
        self.sweep()
        self.assertEqual(self.left("w8190"), [])

    # Git clones

    def test_a_clone_goes_when_github_holds_its_files_and_commits(self):
        self.clone("w4100")
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.names(), [])

    def test_a_clone_with_a_commit_of_its_own_stays_whole(self):
        at = self.clone("w4100")
        self.git("commit", "-q", "--allow-empty", "-m", "mine", at=at)
        self.git("reset", "-q", "--hard", "HEAD~1", at=at)  # only the reflog names it now
        self.sweep()
        self.assertTrue((at / "a.txt").exists() and (at / ".git/HEAD").exists())
        self.assertIn("a commit or a staged change GitHub does not have", " ".join(self.said))

    def test_a_stash_or_a_changed_file_keeps_a_clone(self):
        at = self.clone("w4100")
        (at / "a.txt").write_text("changed\n")
        self.git("stash", "-q", at=at)
        self.git("pack-refs", "--all", at=at)
        other = self.clone("w4200")
        (other / "a.txt").write_text("changed\n")
        self.sweep()
        self.assertEqual(self.names(), ["w4100", "w4200"])

    def test_a_staged_change_keeps_a_clone(self):
        for version in ("2", "4"):
            with self.subTest(index=version):
                at = self.clone("w4100")
                self.git("update-index", "--index-version", version, at=at)
                self.assertEqual(scratch._staged((at / ".git/index").read_bytes()), {blob(b"a\n")})
                (at / "a.txt").write_text("staged\n")
                self.git("add", "a.txt", at=at)
                (at / "a.txt").write_text("a\n")
                self.sweep()
                self.assertTrue((at / "a.txt").exists())
                self.assertIn("staged change GitHub does not have", " ".join(self.said))
                shutil.rmtree(at)

    def test_a_clone_that_cannot_be_read_stays_whole(self):
        at = self.clone("w4100")
        (at / ".git/HEAD").unlink()
        other = self.clone("w4200")
        (other / ".git/index").write_bytes(b"DIRC\0\0\0\x09" + b"\0" * 40)
        self.sweep()
        self.assertTrue((at / "a.txt").exists() and (other / "a.txt").exists())

    def test_a_note_beside_a_clone_keeps_all_of_it(self):
        at = self.clone("w4100")
        (at / "note.md").write_text("mine\n")
        self.sweep()
        self.assertTrue((at / "a.txt").exists() and (at / ".git/HEAD").exists())
        self.assertIn("a clone with a file GitHub does not have", " ".join(self.said))

    def test_a_clone_another_folder_hangs_on_stays(self):
        at = self.clone("w4100")
        self.git("worktree", "add", "-q", "--detach", str(self.work / "wisp" / "w8190"), at=at)
        # In the container the paths begin with /workspace.
        gitdir = at / ".git/worktrees/w8190/gitdir"
        gitdir.write_text("/workspace/w8190/.git\n")
        base = self.clone("w4200")
        borrower = self.work / "wisp" / "hdr"
        self.git("clone", "-q", "--shared", str(base), str(borrower), at=self.work)
        (borrower / ".git/objects/info/alternates").write_text("/workspace/w4200/.git/objects\n")
        self.sweep()
        self.assertEqual(self.names(), ["hdr", "w4100", "w4200", "w8190"])

    # Faults

    def test_a_preview_changes_nothing(self):
        self.put("w4100/a.h", b"x\n", github=True)
        self.put("w8190/a.o", OBJECT)
        before = (self.images / "scratch.json").read_text()
        self.assertEqual(self.sweep(preview=True), 0)
        self.assertEqual(self.names(), ["w4100", "w8190"])
        self.assertEqual((self.images / "scratch.json").read_text(), before)
        said = " ".join(self.said)
        self.assertRegex(said, r"would clear [\d.]+ MiB of wisp's scratch, its issues are closed and GitHub has it: w4100")
        self.assertRegex(said, r"would clear [\d.]+ MiB of wisp's scratch, compiled there and not used since: w8190")

    def test_github_out_of_reach_clears_no_finished_folder(self):
        self.put("w4100/a.h", b"x\n", github=True)
        real = self.call

        def call(path, op, args, **more):
            if op == "published_objects":
                raise wire.Refused("GitHub is out of reach")
            return real(path, op, args, **more)

        self.call = call
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.names(), ["w4100"])

    def test_a_file_changed_after_it_was_read_stays(self):
        f = self.put("w4100/a.h", b"x\n", github=True)
        real = self.call

        def call(path, op, args, **more):
            if op == "published_objects":
                f.write_bytes(b"new work\n")
            return real(path, op, args, **more)

        self.call = call
        self.sweep()
        self.assertEqual(f.read_bytes(), b"new work\n")

    def test_a_link_in_the_path_is_never_followed(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "a.o").write_bytes(OBJECT)
        (self.work / "wisp" / "w4100").symlink_to(outside)
        self.sweep()
        self.assertEqual((outside / "a.o").read_bytes(), OBJECT)
        box = scratch.Box("wisp", self.work / "wisp")
        self.addCleanup(box.close)
        with self.assertRaises(OSError):
            box.text("w4100/a.o")


if __name__ == "__main__":
    unittest.main()
