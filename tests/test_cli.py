import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import support  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_cli(*args, timeout=60):
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "traegw", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class CliTests(unittest.TestCase):
    def test_version(self):
        proc = run_cli("--version")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("traegw 0.1.0", proc.stdout)

    def test_doctor_missing_config(self):
        proc = run_cli("doctor", "-c", "/nonexistent-traegw.toml")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("config", proc.stderr)

    def test_doctor_without_config_or_env(self):
        env = dict(os.environ)
        env.pop("TRAEGW_TOKEN", None)
        env["PYTHONPATH"] = ROOT
        proc = subprocess.run(
            [sys.executable, "-m", "traegw", "doctor"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 2)

    def test_doctor_ok_and_accounts_masked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gateway.toml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    '[server]\nhost = "127.0.0.1"\nport = 8790\napi_keys = ["sk-test"]\n'
                    'models = ["demo-model"]\n\n[[accounts]]\nname = "cn-main"\n'
                    'token = "cn-secret-token-value"\nrealm = "cn"\n'
                )
            proc = run_cli("doctor", "-c", path)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("doctor: config ok", proc.stdout)
            self.assertIn("cn-main", proc.stdout)
            self.assertNotIn("cn-secret-token-value", proc.stdout)
            proc = run_cli("accounts", "-c", path)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("cn-main", proc.stdout)
            self.assertNotIn("cn-secret-token-value", proc.stdout)

    def test_chat_models_bench_against_gateway(self):
        fake = support.start_fake()
        server, base = support.start_gateway([support.acct("ok", "cn-ok")], fake.url)
        host, port = server.server_address[:2]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "gateway.toml")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(
                        '[server]\nhost = "127.0.0.1"\nport = %d\napi_keys = ["sk-test"]\n'
                        'models = ["demo-model"]\n\n[[accounts]]\nname = "ok"\n'
                        'token = "cn-ok"\nrealm = "cn"\n' % port
                    )
                proc = run_cli("chat", "-c", path, "--model", "demo-model", "你好")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("你好，世界", proc.stdout)

                proc = run_cli("chat", "-c", path, "--model", "demo-model", "--stream", "你好")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("你好，世界", proc.stdout)

                proc = run_cli("models", "-c", path)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("demo-model", proc.stdout)

                proc = run_cli("bench", "-c", path, "--model", "demo-model", "-n", "4", "-j", "2")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("ok=4", proc.stdout)
                self.assertIn("req/s", proc.stdout)
        finally:
            server.shutdown()
            server.server_close()
            fake.shutdown()
            fake.server_close()

    def test_chat_reports_gateway_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gateway.toml")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(
                    '[server]\nhost = "127.0.0.1"\nport = 9\napi_keys = ["sk-test"]\n\n'
                    '[[accounts]]\nname = "ok"\ntoken = "cn-ok"\nrealm = "cn"\n'
                )
            proc = run_cli("chat", "-c", path, "--model", "demo-model", "你好", "--timeout", "3")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("cannot reach gateway", proc.stderr)


if __name__ == "__main__":
    unittest.main()
