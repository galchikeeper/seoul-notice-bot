"""결과 커밋 푸시 재시도(scripts/push_retry.sh) — 임시 저장소(원격 bare + 작업본 둘)로 시험(2026-12-01)."""
import json, os, pathlib, shutil, subprocess, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "push_retry.sh"
ATTR = (ROOT / ".gitattributes").read_text()


def git(cwd, *a, check=True):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    return subprocess.run(["git", *a], cwd=cwd, env=env, check=check, capture_output=True, text=True)


class PushRetry(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        self.remote = self.d / "remote.git"
        git(self.d, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.bot = self.d / "bot"        # 봇 작업본
        self.other = self.d / "other"    # 다른 사람의 수정 커밋
        git(self.d, "clone", "-q", str(self.remote), str(self.bot))
        (self.bot / ".gitattributes").write_text(ATTR)
        (self.bot / "state.json").write_text(json.dumps({"v": 0}))
        (self.bot / "failures.jsonl").write_text('{"k":"base"}\n')
        git(self.bot, "add", "-A"); git(self.bot, "commit", "-q", "-m", "init"); git(self.bot, "push", "-q", "origin", "main")
        git(self.d, "clone", "-q", str(self.remote), str(self.other))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def run_script(self, **env):
        e = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", **env}
        return subprocess.run(["bash", str(SCRIPT)], cwd=self.bot, env=e, capture_output=True, text=True)

    def bot_commit(self, state, fail_line):
        (self.bot / "state.json").write_text(json.dumps(state))
        with open(self.bot / "failures.jsonl", "a") as f:
            f.write(fail_line + "\n")
        git(self.bot, "add", "-A"); git(self.bot, "commit", "-q", "-m", "공고 확인")

    def other_commit(self, files, msg="수정"):
        for name, text, mode in files:
            with open(self.other / name, mode) as f:
                f.write(text)
        git(self.other, "add", "-A"); git(self.other, "commit", "-q", "-m", msg); git(self.other, "push", "-q", "origin", "main")

    def remote_show(self, name):
        return git(self.d, "--git-dir", str(self.remote), "show", f"main:{name}").stdout

    def test_plain_push(self):
        self.bot_commit({"v": 1}, '{"k":"bot"}')
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.remote_show("state.json")), {"v": 1})

    def test_rejected_then_rebase_keeps_both(self):
        self.bot_commit({"v": 1}, '{"k":"bot"}')                           # 봇이 먼저 커밋(아직 안 올림)
        self.other_commit([("failures.jsonl", '{"k":"fix"}\n', "a"), ("README.md", "x", "w")])   # 그 사이 원격에 다른 커밋
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = self.remote_show("failures.jsonl").splitlines()
        self.assertEqual(sorted(lines), sorted(['{"k":"base"}', '{"k":"bot"}', '{"k":"fix"}']))   # 양쪽 줄 모두 남음
        self.assertEqual(json.loads(self.remote_show("state.json")), {"v": 1})

    def test_state_conflict_keeps_bot(self):
        self.bot_commit({"v": "bot"}, '{"k":"bot"}')
        self.other_commit([("state.json", json.dumps({"v": "other"}), "w")])  # 원격도 state.json 을 바꿈 → 충돌
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.remote_show("state.json")), {"v": "bot"})   # 봇 쪽이 남는다
        self.assertFalse((self.bot / ".git" / "rebase-merge").exists())

    def test_unresolvable_conflict_fails_loudly(self):
        (self.bot / "README.md").write_text("bot\n"); git(self.bot, "add", "-A"); git(self.bot, "commit", "-q", "-m", "r")
        self.other_commit([("README.md", "other\n", "w")])
        r = self.run_script()
        self.assertEqual(r.returncode, 1)
        self.assertIn("발송 기록 저장 실패", r.stdout)
        self.assertFalse((self.bot / ".git" / "rebase-merge").exists())          # 중간 상태로 남기지 않음


if __name__ == "__main__":
    unittest.main()
