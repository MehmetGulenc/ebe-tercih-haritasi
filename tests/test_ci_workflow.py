"""EbeRadar GitHub Actions entegrasyon testleri.

- Workflow sözleşmesi: zamanlama, seri koşu, test kapısı, secret yalıtımı, gönderim öncesi kalıcılık.
- .github/scripts/persist_data.sh: geçici yerel git depolarıyla (ağ yok) commit/push/rebase.
- Çekirdek CLI'nın workflow'un kullandığı giriş yolu: geçici veri dizininde, ağ ve bildirim kapalı.

Hiçbir test dış bildirim göndermez veya dağıtım tetiklemez: bildirim ortam değişkenleri
alt süreçlerden silinir, push yalnız geçici bare depoya yapılır.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "eberadar.yml"
PERSIST = ROOT / ".github" / "scripts" / "persist_data.sh"
CORE = ROOT / "scraper" / "radar_scraper.py"
SECRET_ENV = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "NTFY_TOPIC")
PERSISTED = ["radar_feed.json", "official_archive.json", "source_status.json",
             "future_hospitals.json", "notification_state.json"]

try:
    import yaml  # type: ignore
except ImportError:  # CI çalışma bağımlılıklarında yok; metin kontrolleri yine çalışır.
    yaml = None


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    env.update(extra)
    return env


class WorkflowContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")

    def test_schedule_and_manual_input_preserved(self):
        self.assertIn("- cron: '*/30 * * * *'", self.text)
        self.assertIn("test_notify:", self.text)

    def test_scan_checks_out_branch_tip_and_ci_installs_yaml(self):
        scan_part = self.text.split("radar-scan:", 1)[1]
        self.assertRegex(scan_part, r"uses: actions/checkout@v\d+\s*\n\s+with:\s*\n\s+ref: \$\{\{ github\.ref \}\}")
        test_part = self.text.split("radar-scan:", 1)[0]
        self.assertRegex(test_part, r"pip install[^\n]*-r requirements\.txt[^\n]*pyyaml")

    def test_concurrency_serial_without_cancel(self):
        self.assertRegex(self.text, r"concurrency:\s*\n\s+group: eberadar-production\s*\n\s+cancel-in-progress: false")

    @unittest.skipIf(yaml is None, "PyYAML yok; yapısal kontroller atlandı")
    def test_structure(self):
        wf = yaml.safe_load(self.text)
        on = wf.get("on", wf.get(True))  # PyYAML 'on' anahtarını True olarak okur
        self.assertEqual(on["schedule"], [{"cron": "*/30 * * * *"}])
        self.assertEqual(on["workflow_dispatch"]["inputs"]["test_notify"]["default"], "false")
        self.assertEqual(wf["concurrency"], {"group": "eberadar-production", "cancel-in-progress": False})

        test_job = wf["jobs"]["test"]
        runs = [s.get("run", "") for s in test_job["steps"]]
        self.assertTrue(any("pip install" in r and "requirements.txt" in r for r in runs))
        self.assertTrue(any("unittest discover -s tests" in r for r in runs))
        self.assertTrue(any("hospital_evidence.py selftest" in r for r in runs))
        self.assertTrue(any("hospital_evidence.py validate" in r for r in runs))
        self.assertEqual(test_job["permissions"], {"contents": "read"})
        self.assertNotIn("secrets.", yaml.safe_dump(test_job), "test işi bildirim secret'ı görmemeli")

        scan = wf["jobs"]["radar-scan"]
        self.assertEqual(scan["needs"], "test", "tarama test kapısına bağlı olmalı")
        checkout = scan["steps"][0]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout.get("with", {}).get("ref"), "${{ github.ref }}",
                         "seri kuyruktaki koşu dalın güncel ucunu almalı, eski SHA'yı değil")
        steps = {s.get("id"): s for s in scan["steps"] if s.get("id")}
        order = [s.get("id") for s in scan["steps"]]

        self.assertIn("pip install", "".join(s.get("run", "") for s in scan["steps"]))
        self.assertIn("--data-dir data", steps["scan"]["run"])
        self.assertNotIn("--notify", steps["scan"]["run"])
        self.assertNotIn("env", steps["scan"], "tarama adımı secret görmemeli")

        self.assertLess(order.index("persist"), order.index("deliver"), "durum gönderimden önce kalıcı olmalı")
        self.assertIn("steps.validate.outcome == 'success'", steps["persist"]["if"])
        self.assertIn("persist_data.sh", steps["persist"]["run"])
        self.assertIn("--deliver-pending --notify", steps["deliver"]["run"])
        self.assertIn("steps.persist.outcome == 'success'", steps["deliver"]["if"])
        self.assertEqual(set(steps["deliver"]["env"]), set(SECRET_ENV))

        after = scan["steps"][order.index("deliver") + 1]
        self.assertIn("persist_data.sh", after["run"])
        self.assertIn("always()", after["if"])

        test_notify = scan["steps"][-1]
        self.assertIn("--notify --test-notify", test_notify["run"])
        self.assertIn("workflow_dispatch", test_notify["if"])
        self.assertIn("test_notify == 'true'", test_notify["if"])

        # Secret yalnız gönderim adımlarına verilir.
        with_secrets = [s.get("name") for s in scan["steps"] if "secrets." in json.dumps(s.get("env", {}))]
        self.assertEqual(len(with_secrets), 2, with_secrets)

    def test_persist_script_lists_contract_files(self):
        body = PERSIST.read_text(encoding="utf-8")
        for name in PERSISTED:
            self.assertIn(f'"$DATA_DIR/{name}"', body)
        self.assertIn("legacy_backup", body)
        self.assertTrue(os.access(PERSIST, os.X_OK) or "bash .github/scripts/persist_data.sh" in self.text)


@unittest.skipIf(shutil.which("git") is None or shutil.which("bash") is None, "git/bash yok")
class PersistScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="eberadar-persist-"))
        self.remote = self.tmp / "remote.git"
        self.git("init", "--bare", "-q", "-b", "main", str(self.remote), cwd=self.tmp)
        self.a = self.clone("a")
        (self.a / "data").mkdir()
        for name in PERSISTED[:4]:
            (self.a / "data" / name).write_text('{"v": 0}\n', encoding="utf-8")
        (self.a / "index.html").write_text("<html></html>\n", encoding="utf-8")
        self.git("add", "-A", cwd=self.a)
        self.git("commit", "-qm", "init", cwd=self.a)
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.a)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, env=clean_env(), check=True,
                              capture_output=True, text=True).stdout.strip()

    def clone(self, name):
        dest = self.tmp / name
        self.git("clone", "-q", str(self.remote), str(dest), cwd=self.tmp)
        self.git("checkout", "-q", "-B", "main", cwd=dest)
        return dest

    def persist(self, repo, msg="EbeRadar: test", **env):
        return subprocess.run(["bash", str(PERSIST), msg], cwd=repo, env=clean_env(PUSH_BRANCH="main", **env),
                              capture_output=True, text=True, timeout=60)

    def remote_log(self):
        return self.git("--git-dir", str(self.remote), "log", "--format=%s", "main", cwd=self.tmp).splitlines()

    def test_no_change_is_noop(self):
        r = self.persist(self.a)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("değişiklik yok", r.stdout)
        self.assertEqual(self.remote_log(), ["init"])

    def test_commits_only_contract_files_and_pushes(self):
        (self.a / "data" / "radar_feed.json").write_text('{"v": 1}\n', encoding="utf-8")
        (self.a / "data" / "notification_state.json").write_text('{"initialized": true, "events": {}, "deliveries": []}\n', encoding="utf-8")
        (self.a / "data" / "legacy_backup").mkdir()
        (self.a / "data" / "legacy_backup" / "radar_feed.v1.json").write_text("{}\n", encoding="utf-8")
        (self.a / "index.html").write_text("<html>değişti</html>\n", encoding="utf-8")
        (self.a / "data" / "scratch.txt").write_text("x", encoding="utf-8")
        r = self.persist(self.a, "EbeRadar: Otomatik kaynak güncellemesi")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.remote_log()[0], "EbeRadar: Otomatik kaynak güncellemesi")
        files = set(self.git("--git-dir", str(self.remote), "show", "--name-only", "--format=", "main", cwd=self.tmp).splitlines())
        self.assertEqual(files, {"data/radar_feed.json", "data/notification_state.json", "data/legacy_backup/radar_feed.v1.json"})
        # Yeniden çalıştırma idempotent.
        r2 = self.persist(self.a)
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(len(self.remote_log()), 2)

    def test_invalid_json_is_never_committed(self):
        (self.a / "data" / "source_status.json").write_text('{"yarım": ', encoding="utf-8")
        r = self.persist(self.a)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Geçersiz JSON", r.stdout)
        self.assertEqual(self.remote_log(), ["init"])
        self.assertEqual(self.git("diff", "--cached", "--name-only", cwd=self.a), "")

    def test_push_race_rebases_and_retries(self):
        b = self.clone("b")
        (b / "README.md").write_text("başka commit\n", encoding="utf-8")
        self.git("add", "README.md", cwd=b)
        self.git("commit", "-qm", "kullanıcı commit", cwd=b)
        self.git("push", "-q", "origin", "HEAD:main", cwd=b)
        (self.a / "data" / "notification_state.json").write_text('{"initialized": true}\n', encoding="utf-8")
        r = self.persist(self.a, "EbeRadar: Bildirim teslim durumu")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("rebase", r.stdout)
        self.assertEqual(self.remote_log()[:2], ["EbeRadar: Bildirim teslim durumu", "kullanıcı commit"])

    def test_conflicting_remote_change_fails_without_force(self):
        b = self.clone("b")
        (b / "data" / "radar_feed.json").write_text('{"v": "uzak"}\n', encoding="utf-8")
        self.git("commit", "-qam", "uzak veri", cwd=b)
        self.git("push", "-q", "origin", "HEAD:main", cwd=b)
        (self.a / "data" / "radar_feed.json").write_text('{"v": "yerel"}\n', encoding="utf-8")
        r = self.persist(self.a, PUSH_ATTEMPTS="2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Rebase çakışması", r.stdout)
        self.assertEqual(self.remote_log()[0], "uzak veri", "uzak veri ezilmemeli")


class CoreEntryPathTest(unittest.TestCase):
    """Workflow'un çağırdığı çekirdek giriş yolu: ağ (--no-discover) ve bildirim kapalı."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="eberadar-core-"))
        self.data = self.tmp / "data"
        shutil.copytree(ROOT / "data", self.data)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_core(self, *args):
        return subprocess.run([sys.executable, "-B", str(CORE), *args], cwd=self.tmp, env=clean_env(),
                              capture_output=True, text=True, timeout=300)

    def snapshot(self):
        return {p.name: p.read_bytes() for p in sorted(self.data.glob("*.json"))}

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.run_core("--data-dir", str(self.data), "--dry-run", "--notify").returncode, 2)
        self.assertEqual(self.run_core("--data-dir", str(self.data), "--test-notify").returncode, 2)
        self.assertEqual(self.run_core("--data-dir", str(self.data), "--deliver-pending").returncode, 2)

    def test_dry_run_reprocess_is_valid_and_idempotent(self):
        before_repo = {p.name: p.read_bytes() for p in (ROOT / "data").glob("*.json")}
        r1 = self.run_core("--data-dir", str(self.data), "--no-discover", "--dry-run")
        self.assertEqual(r1.returncode, 0, r1.stdout[-2000:] + r1.stderr[-2000:])
        for name in PERSISTED:
            path = self.data / name
            self.assertTrue(path.exists(), f"{name} yazılmadı")
            json.loads(path.read_text(encoding="utf-8"))
        first = self.snapshot()
        r2 = self.run_core("--data-dir", str(self.data), "--no-discover", "--dry-run")
        self.assertEqual(r2.returncode, 0, r2.stderr[-2000:])
        second = self.snapshot()
        state1 = json.loads(first["notification_state.json"])
        state2 = json.loads(second["notification_state.json"])
        self.assertEqual(state1.get("deliveries"), state2.get("deliveries"), "tekrar çalıştırma yeni teslim üretmemeli")
        self.assertEqual(sorted((state1.get("events") or {}).keys()) if isinstance(state1.get("events"), dict) else state1.get("events"),
                         sorted((state2.get("events") or {}).keys()) if isinstance(state2.get("events"), dict) else state2.get("events"))
        feed1, feed2 = json.loads(first["radar_feed.json"]), json.loads(second["radar_feed.json"])
        ids = lambda f: sorted(str(x.get("id")) for x in f.get("live_items", []))
        self.assertEqual(ids(feed1), ids(feed2))
        for f in (feed1,):
            for item in f.get("live_items", []):
                self.assertIn(item.get("priority"), ("P0", "P1"))
        arch = json.loads(first["official_archive.json"])
        for rec in arch.get("records", []):
            self.assertEqual(rec.get("priority"), "P2")
        # Üretim veri dizinine dokunulmadı.
        self.assertEqual(before_repo, {p.name: p.read_bytes() for p in (ROOT / "data").glob("*.json")})

    def test_deliver_pending_without_channel_keeps_pending(self):
        r0 = self.run_core("--data-dir", str(self.data), "--no-discover", "--dry-run")
        self.assertEqual(r0.returncode, 0, r0.stderr[-2000:])
        before = (self.data / "notification_state.json").read_bytes()
        r = self.run_core("--data-dir", str(self.data), "--deliver-pending", "--notify")
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        out = r.stdout + r.stderr
        for secret_word in ("bot_token", "chat_id=", "ntfy.sh/"):
            self.assertNotIn(secret_word, out.lower())
        try:
            report = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            report = None
        if isinstance(report, dict) and isinstance(report.get("delivery"), dict):
            self.assertEqual(report["delivery"].get("sent", 0), 0)
        after = json.loads((self.data / "notification_state.json").read_text(encoding="utf-8"))
        b = json.loads(before)
        self.assertEqual(b.get("deliveries"), after.get("deliveries"), "kanal yokken teslim kaydı değişmemeli")

    def test_test_notify_without_channel_fails(self):
        r = self.run_core("--data-dir", str(self.data), "--notify", "--test-notify")
        self.assertEqual(r.returncode, 1)


class StaticUiSafetyTest(unittest.TestCase):
    """index.html EbeRadar bölümünde uzak veri güvenli render kuralları."""

    @classmethod
    def setUpClass(cls):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        start = html.index("// EbeRadar v2")
        end = html.index('document.getElementById("jump-radar").onclick')
        cls.block = html[start:end]

    def test_no_html_string_sinks(self):
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "onclick=\"", "eval("):
            self.assertNotIn(sink, self.block, sink)

    def test_links_only_via_gov_tr_guard(self):
        self.assertEqual(len(re.findall(r"\.href\s*=", self.block)), 1)
        self.assertIn('x.protocol !== "https:"', self.block)
        self.assertIn('h.endsWith(".gov.tr")', self.block)

    def test_p3_and_rejected_never_read(self):
        self.assertNotIn("rejected_records", self.block)
        self.assertNotIn("migration_audit", self.block)
        self.assertIn('prioOf(r) === "P3"', self.block)


if __name__ == "__main__":
    unittest.main()
