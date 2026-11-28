"""主备一致性读的端到端集成测试（真实 PostgreSQL 流复制）。

覆盖验收口径：
1. 值班查验收批次优先读备用库；
2. 送验拿到编号后马上能查到（写后读）；
3. 查阅与签核并发时，验收结论和签核来自同一份库内状态；
4. 同一次查阅状态不倒退，备用库落后改读主库；
5. 主库中断时已同步批次继续可查，无法确认的提示稍后再查；
6. 主库恢复、备用库追平后自动接回查询，接口标出查询来源。

需要 PostgreSQL 服务端二进制（initdb/pg_ctl/postgres），用环境变量 PGBIN
指向其 bin 目录；缺省尝试 /tmp/pgbin/dist/bin。没有二进制或应用依赖时跳过。

运行方式（backend 目录下）：
    PGBIN=/path/to/pg/bin python -m unittest tests.test_read_path_integration -v
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

PGBIN = os.environ.get("PGBIN", "/tmp/pgbin/dist/bin")
BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEADLINE = 20.0

STATE = {}


def _have_binaries():
    return all(os.path.exists(os.path.join(PGBIN, name)) for name in ("initdb", "pg_ctl", "postgres"))


def _have_app_deps():
    try:
        import fastapi  # noqa: F401
        import psycopg  # noqa: F401
        import sqlalchemy  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError:
        return False
    return True


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _pg_ctl(data_dir, *args):
    subprocess.run(
        [os.path.join(PGBIN, "pg_ctl"), "-D", data_dir, "-w", "-t", "60",
         "-l", os.path.join(data_dir, "server.log"), *args],
        check=True, capture_output=True)


def _wait_unix(predicate, timeout=DEADLINE, interval=0.25, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {message}")


def _request(method, path, token=None, mark=None, data=None):
    url = f"http://127.0.0.1:{STATE['http_port']}{path}"
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if mark:
        headers["X-Min-Consistency"] = mark
    body = json.dumps(data).encode() if data is not None else None
    if body:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.headers, _maybe_json(response.read())
    except urllib.error.HTTPError as error:
        return error.code, error.headers, _maybe_json(error.read())


def _maybe_json(payload):
    try:
        return json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return payload


def _standby_sql(sql, args=()):
    import psycopg
    with psycopg.connect(host="127.0.0.1", port=STATE["standby_port"],
                         dbname="workbench", user="workbench") as conn:
        return conn.execute(sql, args).fetchone()


def _standby_replay_lsn():
    return _lsn(_standby_sql("SELECT pg_last_wal_replay_lsn()::text")[0])


def _drain_queue():
    code = (
        "from src.services.execution import JobFailure, fail, service_one\n"
        "while True:\n"
        "    try:\n"
        "        if not service_one():\n"
        "            break\n"
        "    except JobFailure as exc:\n"
        "        fail(exc)\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=STATE["app_env"], check=True)


def setUpModule():
    if not (_have_binaries() and _have_app_deps()):
        raise unittest.SkipTest("需要 PGBIN 指向 PostgreSQL 服务端二进制，且安装应用依赖")
    try:
        _bootstrap()
    except Exception:
        tearDownModule()
        raise


def _bootstrap():
    root = tempfile.mkdtemp(prefix="read-path-it-")
    primary_dir = os.path.join(root, "primary")
    standby_dir = os.path.join(root, "standby")
    STATE.update(root=root, primary_dir=primary_dir, standby_dir=standby_dir,
                 primary_port=_free_port(), standby_port=_free_port(), http_port=_free_port())
    subprocess.run([os.path.join(PGBIN, "initdb"), "-D", primary_dir, "-U", "workbench",
                    "--auth-local=trust", "--auth-host=trust", "--encoding=UTF8", "--locale=C"],
                   check=True, capture_output=True)
    with open(os.path.join(primary_dir, "pg_hba.conf"), "a", encoding="utf-8") as hba:
        hba.write("host replication all 127.0.0.1/32 trust\n")
    _pg_ctl(primary_dir, "start", "-o", f"-p {STATE['primary_port']}")

    import psycopg
    with psycopg.connect(host="127.0.0.1", port=STATE["primary_port"],
                         dbname="postgres", user="workbench", autocommit=True) as conn:
        conn.execute("CREATE DATABASE workbench")
        conn.execute("CREATE ROLE replicator LOGIN REPLICATION")
    _pg_ctl(primary_dir, "stop", "-m", "fast")
    shutil.copytree(primary_dir, standby_dir)
    open(os.path.join(standby_dir, "standby.signal"), "w").close()
    with open(os.path.join(standby_dir, "postgresql.auto.conf"), "a", encoding="utf-8") as conf:
        conf.write(f"primary_conninfo = 'host=127.0.0.1 port={STATE['primary_port']} "
                   "user=replicator application_name=read-path-it'\n")
    _pg_ctl(primary_dir, "start", "-o", f"-p {STATE['primary_port']}")
    _pg_ctl(standby_dir, "start", "-o", f"-p {STATE['standby_port']}")
    STATE["app_env"] = {
        **os.environ,
        "DATABASE_URL": f"postgresql+psycopg://workbench@127.0.0.1:{STATE['primary_port']}/workbench",
        "DATABASE_REPLICA_URL": f"postgresql+psycopg://workbench@127.0.0.1:{STATE['standby_port']}/workbench",
        "REDIS_URL": "redis://127.0.0.1:9/0",
        "JWT_SECRET": "read-path-it",
        "DEMO_PASSWORD": "read-path-it-pass",
        "SEED_DEMO": "true",
        "READ_PROBE_INTERVAL": "0.2",
    }
    STATE["server_log"] = open(os.path.join(root, "uvicorn.log"), "w")
    STATE["server"] = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1",
         "--port", str(STATE["http_port"])],
        cwd=BACKEND, env=STATE["app_env"], stdout=STATE["server_log"], stderr=subprocess.STDOUT)
    _wait_unix(lambda: _request("GET", "/workbench")[0] == 200, message="应用启动")
    _wait_unix(lambda: _standby_sql("SELECT pg_is_in_recovery()")[0], message="备用库进入恢复模式")


def tearDownModule():
    if "root" not in STATE:
        return
    if STATE.get("server"):
        STATE["server"].terminate()
        STATE["server"].wait(timeout=15)
    if STATE.get("server_log"):
        STATE["server_log"].close()
    for data_dir in (STATE["primary_dir"], STATE["standby_dir"]):
        if os.path.exists(os.path.join(data_dir, "postmaster.pid")):
            subprocess.run([os.path.join(PGBIN, "pg_ctl"), "-D", data_dir, "stop", "-m", "fast",
                            "-w", "-t", "30"], capture_output=True)
    if os.environ.get("KEEP_IT_ROOT"):
        print(f"integration artifacts kept at {STATE['root']}")
    else:
        shutil.rmtree(STATE["root"], ignore_errors=True)


class ReadPathTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tokens = {}
        for role in ("operator", "reviewer", "viewer"):
            status, _, body = _request("POST", "/auth/login",
                                       data={"username": role, "password": "read-path-it-pass"})
            assert status == 200, f"登录失败 {role}: {body}"
            cls.tokens[role] = body["token"]

    def test_01_seed_cases_visible(self):
        status, headers, body = _request("GET", "/cases", token=self.tokens["viewer"])
        self.assertEqual(status, 200)
        self.assertIn(headers["X-Read-Source"], ("primary", "standby"))
        fixture = next(item for item in body if item["code"] == "TY-1124-AC")
        type(self).case_id = fixture["id"]

    def test_02_enqueue_then_read_immediately(self):
        status, headers, run = _request("POST", f"/cases/{self.case_id}/runs",
                                        token=self.tokens["operator"], data={"parameter": 1000})
        self.assertEqual(status, 202)
        token = headers.get("X-Consistency-Token")
        self.assertTrue(token, "写响应必须带回一致性水位")
        type(self).run_id = run["id"]
        type(self).write_token = token
        # 拿到编号立刻查：凭水位必须查得到，不论落到哪一边。
        status, _, found = _request("GET", f"/runs/{self.run_id}",
                                    token=self.tokens["viewer"], mark=token)
        self.assertEqual(status, 200)
        self.assertEqual(found["id"], self.run_id)
        status, _, runs = _request("GET", "/runs", token=self.tokens["viewer"], mark=token)
        self.assertEqual(status, 200)
        self.assertIn(self.run_id, [item["id"] for item in runs])

    def test_03_reads_prefer_standby(self):
        def served_by_standby():
            status, headers, _ = _request("GET", f"/runs/{self.run_id}", token=self.tokens["viewer"])
            return status == 200 and headers.get("X-Read-Source") == "standby"
        self.assertTrue(_wait_unix(served_by_standby, message="查询落到备用库"))

    def test_04_session_mark_never_regresses(self):
        _, headers, _ = _request("GET", f"/runs/{self.run_id}", token=self.tokens["viewer"])
        first_token = headers["X-Consistency-Token"]
        status, headers, second = _request("POST", f"/cases/{self.case_id}/runs",
                                           token=self.tokens["operator"], data={"parameter": 1000})
        self.assertEqual(status, 202)
        newer_token = headers["X-Consistency-Token"]
        type(self).second_run_id = second["id"]
        # 带着新水位查旧批次：即使换边读库，状态也不能比见过的旧。
        status, headers, found = _request("GET", f"/runs/{self.run_id}",
                                          token=self.tokens["viewer"], mark=newer_token)
        self.assertEqual(status, 200)
        self.assertEqual(found["id"], self.run_id)
        self.assertGreaterEqual(_lsn(headers["X-Consistency-Token"]), _lsn(first_token))
        status, _, found = _request("GET", f"/runs/{self.second_run_id}",
                                    token=self.tokens["viewer"], mark=newer_token)
        self.assertEqual(status, 200)

    def test_05_conclusion_and_signoff_share_one_state(self):
        _drain_queue()
        status, headers, review = _request("POST", f"/runs/{self.run_id}/review",
                                           token=self.tokens["reviewer"],
                                           data={"note": "分站验收结论与证据一致"})
        self.assertEqual(status, 201)
        token = headers["X-Consistency-Token"]
        type(self).review_token = token
        status, headers, run = _request("GET", f"/runs/{self.run_id}/export",
                                        token=self.tokens["viewer"], mark=token)
        self.assertEqual(status, 200)
        self.assertIn(headers["X-Read-Source"], ("primary", "standby"))
        self.assertEqual(run["status"], "done")
        self.assertIsNotNone(run["review"], "签核必须与验收结论出自同一份库内状态")
        self.assertEqual(run["review"]["actor"], "reviewer")
        status, _, saved = _request("GET", f"/runs/{self.run_id}/review",
                                    token=self.tokens["viewer"], mark=token)
        self.assertEqual(status, 200)
        self.assertEqual(saved["note"], "分站验收结论与证据一致")

    def test_06_primary_outage_serves_synced_and_defers_unknown(self):
        _wait_unix(lambda: _standby_replay_lsn() >= _lsn(self.review_token),
                   message="备用库追平签核水位")
        _standby_sql("SELECT pg_wal_replay_pause()")
        status, headers, queued = _request("POST", f"/cases/{self.case_id}/runs",
                                           token=self.tokens["operator"], data={"parameter": 1000})
        self.assertEqual(status, 202)
        type(self).third_run_id = queued["id"]
        type(self).third_token = headers["X-Consistency-Token"]
        self.assertLess(_standby_replay_lsn(), _lsn(self.third_token), "暂停期间新批次不应同步到备用库")
        _pg_ctl(STATE["primary_dir"], "stop", "-m", "fast")
        # 已同步且够新的批次：继续可查，来自备用库。
        status, headers, run = _request("GET", f"/runs/{self.run_id}",
                                        token=self.tokens["viewer"], mark=self.review_token)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Read-Source"], "standby")
        self.assertEqual(run["status"], "done")
        status, headers, runs = _request("GET", "/runs", token=self.tokens["viewer"],
                                         mark=self.review_token)
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Read-Source"], "standby")
        # 无法确认的批次：提示稍后再查。
        for mark in (self.third_token, None):
            status, headers, error = _request("GET", f"/runs/{self.third_run_id}",
                                              token=self.tokens["viewer"], mark=mark)
            self.assertEqual(status, 503)
            self.assertIn("稍后再查", error["detail"])
            self.assertIn("Retry-After", headers)
        status, _, path = _request("GET", "/read-path", token=self.tokens["viewer"])
        self.assertEqual(status, 200)
        self.assertFalse(path["primary"]["up"])
        self.assertTrue(path["standby"]["up"])
        self.assertEqual(path["serving"], "standby")

    def test_07_recovery_failback_to_standby(self):
        _pg_ctl(STATE["primary_dir"], "start", "-o", f"-p {STATE['primary_port']}")
        _standby_sql("SELECT pg_wal_replay_resume()")

        def confirmable():
            status, _, _ = _request("GET", f"/runs/{self.third_run_id}",
                                    token=self.tokens["viewer"], mark=self.third_token)
            return status == 200
        self.assertTrue(_wait_unix(confirmable, message="主库恢复后批次可确认"))

        def back_on_standby():
            _, headers, _ = _request("GET", f"/runs/{self.third_run_id}",
                                     token=self.tokens["viewer"], mark=self.third_token)
            return headers.get("X-Read-Source") == "standby"
        self.assertTrue(_wait_unix(back_on_standby, message="备用库追平后自动接回查询"))

        def primary_reported_up():
            status, _, path = _request("GET", "/read-path", token=self.tokens["viewer"])
            return (status == 200 and path["primary"]["up"] and path["standby"]["up"]
                    and path["serving"] == "standby")
        self.assertTrue(_wait_unix(primary_reported_up, message="主库恢复被探测到"))
        # 主库恢复后写入照常，且凭新水位马上能查到。
        status, headers, fourth = _request("POST", f"/cases/{self.case_id}/runs",
                                           token=self.tokens["operator"], data={"parameter": 1000})
        self.assertEqual(status, 202)
        status, _, found = _request("GET", f"/runs/{fourth['id']}",
                                    token=self.tokens["viewer"], mark=headers["X-Consistency-Token"])
        self.assertEqual(status, 200)
        self.assertEqual(found["id"], fourth["id"])


def _lsn(text):
    high, _, low = text.partition("/")
    return (int(high, 16) << 32) | int(low, 16)


if __name__ == "__main__":
    unittest.main()
