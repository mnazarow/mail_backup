# ruff: noqa: F401, F811
"""Защита действующих копий до перезаписи и разовое разрешение на удаление."""

import json

import pytest
from review_fixtures import cfg, services
from test_replica import _fill, _use_dir, _use_s3, s3
from test_replica_integrity import _rsync
from test_replica_review import archive, run

from mailarchiver.models import JobStatus, JobType
from mailarchiver.queue.jobs import JobContext, handle_replicate
from mailarchiver.replica import snapshots
from mailarchiver.replica.runner import ReplicaRunner


@pytest.mark.parametrize("kind", ["dir", "rsync"])
@pytest.mark.parametrize("verify", [False, True])
def test_orphan_must_not_overwrite_good_replica(archive, kind, verify):
    svc, dest, msg = archive
    if kind == "rsync":
        _rsync(svc, dest)
    svc.set_rt("replica", "db_snapshot_keep", 2)
    assert run(svc) == "success"
    remote = next((dest / "mailboxes").glob("**/cur/*"))
    before = remote.read_bytes()
    mid = svc.db.scalar("SELECT id FROM messages")
    assert svc.db.retire_message_indexes([mid]) == 1
    msg.write_bytes(b"x" * len(before))
    if verify:
        snapshots.make_snapshot(svc)
    outcome = run(svc, force_verify=verify)
    assert outcome != "success"
    assert remote.read_bytes() == before


def test_retry_does_not_extend_mass_delete(services):
    svc = services
    jid = svc.db.enqueue_job(JobType.REPLICATE, None, {"allow_mass_delete": True})
    svc.db.finish_job(jid, JobStatus.PARTIAL, {"status": "partial"})
    svc.queue.retry(jid)
    params = json.loads(svc.db.get_job(jid)["params"])
    runner = ReplicaRunner(svc, allow_mass_delete=bool(params.get("allow_mass_delete")))
    runner.max_delete_pct = 10
    paths = [f"mailboxes/account_1/INBOX/cur/{i}" for i in range(90)]
    runner._delete_counts["account_1"] = 100
    assert runner._deletion_plan(paths)["blocked"]
    assert "allow_mass_delete" not in params
    assert runner._blocked(paths)


def test_orphan_does_not_overwrite_s3(archive, s3):
    svc, _, msg = archive
    _use_s3(svc, s3)
    assert run(svc) == "success"
    key = next(k for k in s3.objects if "/cur/" in k)
    before = s3.objects[key]
    assert svc.db.retire_message_indexes([svc.db.scalar("SELECT id FROM messages")]) == 1
    msg.write_bytes(b"bad")
    svc.set_rt("replica", "include_db", False)
    assert run(svc) != "success"
    assert s3.objects[key] == before


def _blocked_plan(svc, tmp_path):
    dest = tmp_path / "copy"
    dest.mkdir()
    _use_dir(svc, str(dest), include_db=False, max_delete_percent=10)
    first, second = _fill(svc, 1, 2)
    assert run(svc) == "success"
    from pathlib import Path

    paths = [Path(svc.store.message_path(1, rel)) for rel in (first, second)]
    msg = paths[0].read_bytes()
    paths[0].unlink()
    blocked = ReplicaRunner(svc).run()
    assert blocked["deletions_blocked"] == 1
    return blocked["deletion_token"], paths, msg


def test_same_count_new_paths_requires_new_confirmation(services, tmp_path):
    from mailarchiver.errors import ReplicaError

    svc = services
    token, (first, second), msg = _blocked_plan(svc, tmp_path)
    first.write_bytes(msg)
    second.unlink()
    approved = ReplicaRunner(svc, allow_mass_delete=True, deletion_token=token).run()
    assert approved["plan_changed"] and not approved["files_deleted"]
    assert approved["deletion_token"] != token
    with pytest.raises(ReplicaError, match="устарело"):
        ReplicaRunner(svc, allow_mass_delete=True, deletion_token=token).run()
    allowed = ReplicaRunner(svc, allow_mass_delete=True, deletion_token=approved["deletion_token"]).run()
    assert allowed["files_deleted"] == 1


def test_one_job_consumes_approval_even_on_interruption(services, tmp_path, monkeypatch):
    from mailarchiver.errors import ReplicaError

    svc = services
    token, _, _ = _blocked_plan(svc, tmp_path)
    params = {"by": "admin", "allow_mass_delete": True, "deletion_token": token}
    jid = svc.db.enqueue_job(JobType.REPLICATE, None, params)
    ctx = JobContext(svc, jid, JobType.REPLICATE, None, params)

    def interrupt(*args):
        raise SystemExit()

    with monkeypatch.context() as temp:
        temp.setattr("mailarchiver.replica.runner.build_target", interrupt)
        with pytest.raises(SystemExit):
            handle_replicate(ctx)
    assert json.loads(svc.db.get_job(jid)["params"]) == {"by": "admin"}
    with pytest.raises(ReplicaError, match="устарело"):
        ReplicaRunner(svc, allow_mass_delete=True, deletion_token=token).run()


def test_api_only_accepts_current_approval(client, tmp_path, monkeypatch):
    from test_replica import _login

    _login(client)
    svc = client.app.state.services
    svc.queue.stop()
    monkeypatch.setattr(svc.queue, "is_shutting_down", lambda: False)
    token, _, _ = _blocked_plan(svc, tmp_path)
    assert client.get("/api/replica").json()["last_run"]["deletion_token"] == token
    body = {"allow_mass_delete": True}
    assert client.post("/api/replica/run", json=body).status_code == 400
    body["deletion_token"] = "f" * 64
    assert client.post("/api/replica/run", json=body).status_code == 400
    body["deletion_token"] = token
    job_id = client.post("/api/replica/run", json=body).json()["job_id"]
    params = json.loads(svc.db.get_job(job_id)["params"])
    result = handle_replicate(JobContext(svc, job_id, JobType.REPLICATE, None, params))
    assert result["files_deleted"] == 1
    assert json.loads(svc.db.get_job(job_id)["params"]) == {"by": "admin"}


def test_confirmation_controls_follow_server_decision():
    """Проверяем отрисовку и тело запроса без браузера и сетевых обращений."""
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("нет Node.js")
    js = Path(__file__).resolve().parents[1] / "mailarchiver" / "web" / "static" / "js"
    script = r"""
const fs = require("fs"), vm = require("vm"), assert = require("assert");
const boxes = [], requests = [];
let state, approved = false;
const ui = vm.createContext({
  api: async (url, req) => {
    if (url === '/replica') return state;
    requests.push([url, req]);
    return {job_id: 42};
  },
  fmtDate: String, UI_LOCALE: 'ru-RU', esc: String,
  toast: () => {}, toastErr(e) {throw e;},
  confirmDlg: async () => approved,
  h: () => ({
    buttons: {},
    querySelector(selector) {
      const name = selector.slice(1,-1);
      if (!this.innerHTML.includes(name)) return null;
      return this.buttons[name] || (this.buttons[name] = {});
    }
  })
});
for (const name of ['settings.js', 'analytics.js']) vm.runInContext(fs.readFileSync(name, 'utf8'), ui);
assert(vm.runInContext("NO_RETRY_JOBS.has('case_export')", ui));
async function render(last, active_job) {
  state = {last_run: {status:'partial', deletions_blocked:9, ...last}, active_job};
  await ui.replicaCard({appendChild: b => boxes.push(b)}, () => false);
  return boxes.pop().buttons['data-allow'];
}
(async () => {
  const plan = {deletion_token:'abc'};
  assert(!await render({}));
  assert(!await render(plan, 42));
  assert(!await render({...plan, assurance_held:1}));
  const allow = await render(plan);
  await allow.onclick();
  assert.equal(requests.length, 0);
  approved = true;
  await allow.onclick();
  assert.deepEqual(requests, [['/replica/run', {method:'POST',body:{allow_mass_delete:true,deletion_token:'abc'}}]]);
})().catch(err => {console.error(err);process.exitCode = 1;});
"""
    subprocess.run([node, "-e", script], cwd=js, check=True, timeout=15)
