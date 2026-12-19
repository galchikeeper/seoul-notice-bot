"""결과 스테이징(scripts/stage_results.sh) — docs/ 가 없어도 state.json 이 커밋되는지(2026-12-19 중복 발송 원인 재발 방지)."""
import json, os, pathlib, shutil, subprocess, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "stage_results.sh"
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, env=ENV, check=True, capture_output=True, text=True)


class StageResults(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        git(self.d, "init", "-q", "-b", "main")
        (self.d / "state.json").write_text(json.dumps({"v": 0}))
        (self.d / "failures.jsonl").write_text("")
        (self.d / "cards").mkdir()
        (self.d / "cards" / "a.png").write_bytes(b"x")
        git(self.d, "add", "-A"); git(self.d, "commit", "-q", "-m", "init")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def stage(self):
        return subprocess.run(["bash", str(SCRIPT)], cwd=self.d, env=ENV, capture_output=True, text=True)

    def staged(self):
        return set(git(self.d, "diff", "--staged", "--name-only").stdout.split())

    def test_no_docs_dir_still_stages_state(self):
        # 12/19 사고 재현: docs/ 없음 → 예전 'git add ... docs/' 는 통째로 실패했다
        (self.d / "state.json").write_text(json.dumps({"v": 1}))
        r = self.stage()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("state.json", self.staged())

    def test_old_line_fails_without_docs(self):
        # 예전 줄이 실제로 아무것도 스테이징하지 못했음을 확인(원인 증거)
        (self.d / "state.json").write_text(json.dumps({"v": 1}))
        r = subprocess.run(["git", "add", "-A", "state.json", "cards/", "failures.jsonl", "docs/"],
                           cwd=self.d, env=ENV, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.staged(), set())

    def test_docs_present_is_staged(self):
        (self.d / "docs").mkdir()
        (self.d / "docs" / "index.html").write_text("<p>x</p>")
        self.assertEqual(self.stage().returncode, 0)
        self.assertIn("docs/index.html", self.staged())

    def test_deleted_tracked_docs_removed(self):
        (self.d / "docs").mkdir()
        (self.d / "docs" / "index.html").write_text("<p>x</p>")
        git(self.d, "add", "-A"); git(self.d, "commit", "-q", "-m", "docs")
        shutil.rmtree(self.d / "docs")
        self.assertEqual(self.stage().returncode, 0)
        self.assertIn("docs/index.html", self.staged())

    def test_deleted_card_reflected(self):
        (self.d / "cards" / "a.png").unlink()
        self.assertEqual(self.stage().returncode, 0)
        self.assertIn("cards/a.png", self.staged())


if __name__ == "__main__":
    unittest.main()
