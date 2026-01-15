from http.server import BaseHTTPRequestHandler, HTTPServer
import socket
import json
import os
import time
import urllib.parse
import subprocess
import signal

import boto3
from botocore.config import Config

# --- env from systemd/userdata ---
ASG_NAME = os.environ.get("ASG_NAME", "")
TG_ARN = os.environ.get("TG_ARN", "")
REGION = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
DEFAULT_BUCKET = os.environ.get("ASSET_BUCKET", "")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
PORT = int(os.environ.get("APP_PORT", "80"))

HOSTNAME = socket.gethostname()

cfg = Config(retries={"max_attempts": 5, "mode": "standard"})
autoscaling = boto3.client("autoscaling", region_name=REGION, config=cfg)
elbv2 = boto3.client("elbv2", region_name=REGION, config=cfg)
s3 = boto3.client("s3", region_name=REGION, config=cfg)

# -------------------------
# helpers
# -------------------------
def require_admin(token: str) -> bool:
    token = (token or "").strip()
    return bool(ADMIN_TOKEN) and token == ADMIN_TOKEN

def platform_status():
    out = {
        "host": HOSTNAME,
        "region": REGION,
        "asg_name": ASG_NAME,
        "tg_arn": TG_ARN,
        "asg_desired": 0,
        "asg_inservice": 0,
        "asg_instances": [],       # [{instance_id, lifecycle_state}]
        "tg_total": 0,
        "tg_healthy": 0,
        "tg_targets": [],          # [{id, state, reason, description}]
        "ts": int(time.time()),
    }

    # ASG
    if ASG_NAME:
        try:
            resp = autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=[ASG_NAME])
            groups = resp.get("AutoScalingGroups", [])
            if groups:
                g = groups[0]
                out["asg_desired"] = g.get("DesiredCapacity", 0)
                instances = g.get("Instances", [])
                out["asg_instances"] = [
                    {"instance_id": i.get("InstanceId"), "lifecycle_state": i.get("LifecycleState")}
                    for i in instances
                ]
                out["asg_inservice"] = sum(1 for i in instances if i.get("LifecycleState") == "InService")
        except Exception as e:
            out["asg_error"] = str(e)

    # TG health
    if TG_ARN:
        try:
            th = elbv2.describe_target_health(TargetGroupArn=TG_ARN)
            desc = th.get("TargetHealthDescriptions", [])
            out["tg_total"] = len(desc)
            targets = []
            healthy = 0
            for d in desc:
                tid = d.get("Target", {}).get("Id")
                st = d.get("TargetHealth", {}).get("State")
                rs = d.get("TargetHealth", {}).get("Reason", "")
                de = d.get("TargetHealth", {}).get("Description", "")
                if st == "healthy":
                    healthy += 1
                targets.append({
                    "id": tid,
                    "state": st,
                    "reason": rs,
                    "description": de,
                })
            out["tg_targets"] = targets
            out["tg_healthy"] = healthy
        except Exception as e:
            out["tg_error"] = str(e)

    return out


# -------------------------
# Stress process manager (per-instance)
# -------------------------
stress_procs = {}  # pid -> {"popen": Popen, "name": str, "started": int}

def cleanup_dead():
    dead = []
    for pid, meta in stress_procs.items():
        if meta["popen"].poll() is not None:
            dead.append(pid)
    for pid in dead:
        stress_procs.pop(pid, None)

def spawn_one():
    name = "MichaelWebApp-CPUWorker"
    p = subprocess.Popen(
        ["python3", "-c", "x=0\nwhile True:\n  x=(x+1)%1000003\n"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stress_procs[p.pid] = {"popen": p, "name": name, "started": int(time.time())}

def list_procs():
    cleanup_dead()
    return [{
        "pid": pid,
        "name": stress_procs[pid]["name"],
        "started": stress_procs[pid]["started"],
        "host": HOSTNAME,
    } for pid in sorted(stress_procs.keys())]

def kill_pid(pid: int):
    cleanup_dead()
    meta = stress_procs.get(pid)
    if not meta:
        return False
    try:
        os.kill(pid, signal.SIGKILL)
    except Exception:
        pass
    stress_procs.pop(pid, None)
    return True

def kill_all():
    cleanup_dead()
    for pid in list(stress_procs.keys()):
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        stress_procs.pop(pid, None)

def apply_count(target: int):
    cleanup_dead()
    target = max(0, min(64, int(target)))
    cur = len(stress_procs)
    if target > cur:
        for _ in range(target - cur):
            spawn_one()
    elif target < cur:
        for pid in sorted(stress_procs.keys(), reverse=True)[: (cur - target)]:
            kill_pid(pid)
    cleanup_dead()
    return len(stress_procs)


# -------------------------
# HTML UI
# -------------------------
def html_bytes(s: str) -> bytes:
    return s.encode("utf-8")

def wrapper(title: str, body: str) -> str:
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8"/>
<title>{title}</title>
<style>
  body {{
    margin:0; font-family: Arial, sans-serif; color:#0b1020;
    background: radial-gradient(circle at 10% 10%, #fff1eb 0%, #ace0f9 35%, #d299c2 70%, #fef9d7 100%);
    min-height: 100vh;
  }}
  a {{ color: inherit; text-decoration: none; }}
  .top {{
    padding: 22px 16px;
    background: rgba(255,255,255,0.72);
    backdrop-filter: blur(8px);
    border-bottom: 1px solid rgba(0,0,0,0.07);
    position: sticky; top:0;
  }}
  .title {{
    text-align:center; font-size: 30px; font-weight: 900;
    letter-spacing: 0.3px;
  }}
  .container {{ max-width: 1050px; margin: 22px auto; padding: 0 16px; }}
  .cards {{
    display:flex; gap:18px; flex-wrap:wrap;
    justify-content:center; align-items:stretch;
    margin-top: 10px;
  }}
  .card {{
    width: 420px;
    background: rgba(255,255,255,0.88);
    border: 1px solid rgba(0,0,0,0.08);
    border-radius: 18px;
    box-shadow: 0 10px 30px rgba(0,0,0,0.12);
    padding: 18px;
  }}
  .card-wide {{
    width: 100%;
    background: rgba(255,255,255,0.88);
    border: 1px solid rgba(0,0,0,0.08);
    border-radius: 18px;
    box-shadow: 0 10px 30px rgba(0,0,0,0.12);
    padding: 18px;
    margin-top: 18px;
  }}
  .btn {{
    padding: 10px 14px; border-radius: 12px; border: 1px solid rgba(0,0,0,0.14);
    background: rgba(255,255,255,0.92); cursor:pointer; font-weight:900;
  }}
  .btn-primary {{ background:#2b6cff; color:white; border-color:#2b6cff; }}
  .btn-danger {{ background:#d7263d; color:white; border-color:#d7263d; }}
  .btn-ghost {{ background: rgba(255,255,255,0.65); }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }}
  .small {{ opacity: 0.85; font-size: 13px; }}
  .row {{ display:flex; align-items:center; gap:12px; flex-wrap:wrap; }}
  input {{ padding:10px; border-radius:12px; border:1px solid rgba(0,0,0,0.15); }}
  input[type="range"] {{ width: 340px; }}
  table {{ width:100%; border-collapse: collapse; margin-top: 12px; }}
  th, td {{ text-align:left; padding:10px; border-bottom:1px solid rgba(0,0,0,0.08); }}
  th {{ background: rgba(255,255,255,0.6); }}
  .back {{ display:inline-block; margin-bottom: 10px; font-weight: 900; }}
  .pill {{
    display:inline-block; padding:6px 10px; border-radius:999px; background: rgba(43,108,255,0.12);
    border: 1px solid rgba(43,108,255,0.25);
  }}
  .good {{ color: #0f7a2a; font-weight: 900; }}
  .bad {{ color: #b10a20; font-weight: 900; }}
</style>
</head>
<body>
  <div class="top">
    <div class="title"><a href="/">🚀 Michael AWS Project</a></div>
  </div>
  <div class="container">{body}</div>
</body>
</html>"""

INDEX = """
<div class="cards">
  <div class="card">
    <h2>🧪 Load & Auto-Scaling Simulator</h2>
    <p class="small">Generate controlled CPU load and watch the Auto Scaling Group scale out/in behind the ALB.</p>
    <button class="btn btn-primary" onclick="location.href='/stress'">Open Load Simulator</button>
  </div>

  <div class="card">
    <h2>📦 S3 Viewer + Admin Actions</h2>
    <p class="small">
      Everyone can <b>list & download</b> objects.<br/>
      Upload/Delete requires an <b>Admin Token</b>.
    </p>
    <button class="btn btn-primary" onclick="location.href='/s3'">Open S3 Panel</button>
  </div>
</div>

<div class="card-wide">
  <div class="row" style="justify-content:space-between;">
    <h2 style="margin:0;">📡 Live Load Balancing Dashboard</h2>
    <div class="row">
      <button class="btn btn-ghost" onclick="refreshDash()">Refresh now</button>
      <span class="small mono">Auto refresh: 3s</span>
    </div>
  </div>

  <div style="margin-top:12px;" class="small mono">
    <span class="pill">Host: <b id="host">loading...</b></span>
    <span class="pill">Region: <b id="region">...</b></span>
    <span class="pill">Bucket: <b id="bucket">...</b></span>
    <span class="pill">ASG: <b id="asg">...</b></span>
    <span class="pill">TG Healthy: <b id="tg">...</b></span>
  </div>

  <p class="small" style="margin-top:10px;">
    Tip: if TG Healthy shows <b>1</b>, there is nothing to “load balance” to.
    If it shows <b>2+</b> and stickiness is OFF, using incognito windows should show different hosts.
  </p>

  <h3 style="margin-top:14px;">🎯 Target Group Targets</h3>
  <table>
    <thead>
      <tr>
        <th style="width:220px;">Instance ID</th>
        <th style="width:120px;">State</th>
        <th style="width:180px;">Reason</th>
        <th>Description</th>
      </tr>
    </thead>
    <tbody id="tgtbody"></tbody>
  </table>

  <h3 style="margin-top:14px;">🧪 Quick Sticky Test (same browser)</h3>
  <p class="small">This calls <span class="mono">/whoami</span> multiple times quickly and shows what host responded.</p>
  <div class="row">
    <button class="btn btn-primary" onclick="runTest(10)">Run 10 hits</button>
    <button class="btn btn-primary" onclick="runTest(30)">Run 30 hits</button>
    <span class="small mono" id="testres"></span>
  </div>
</div>

<script>
async function refreshDash(){
  // whoami
  try{
    const r1 = await fetch('/whoami');
    const j1 = await r1.json();
    document.getElementById('host').innerText = j1.hostname;
    document.getElementById('bucket').innerText = j1.bucket || '(not set)';
  } catch(e){
    document.getElementById('host').innerText = 'error';
  }

  // platform status
  try{
    const r2 = await fetch('/platform/status');
    const j2 = await r2.json();

    document.getElementById('region').innerText = j2.region || 'n/a';
    document.getElementById('asg').innerText = `${j2.asg_inservice}/${j2.asg_desired}  (${j2.asg_name || 'no asg'})`;
    document.getElementById('tg').innerText = `${j2.tg_healthy}/${j2.tg_total}`;

    const tb = document.getElementById('tgtbody');
    tb.innerHTML = '';

    for(const t of (j2.tg_targets || [])){
      const tr = document.createElement('tr');

      const tdId = document.createElement('td'); tdId.className='mono'; tdId.innerText = t.id || '';
      const tdSt = document.createElement('td'); tdSt.className = (t.state==='healthy' ? 'good' : 'bad'); tdSt.innerText = t.state || '';
      const tdRe = document.createElement('td'); tdRe.className='mono'; tdRe.innerText = t.reason || '';
      const tdDe = document.createElement('td'); tdDe.innerText = t.description || '';

      tr.appendChild(tdId); tr.appendChild(tdSt); tr.appendChild(tdRe); tr.appendChild(tdDe);
      tb.appendChild(tr);
    }
  } catch(e){
    // ignore
  }
}

async function runTest(n){
  const hosts = {};
  for(let i=0;i<n;i++){
    try{
      const r = await fetch('/whoami', {cache:'no-store'});
      const j = await r.json();
      hosts[j.hostname] = (hosts[j.hostname] || 0) + 1;
    } catch(e){}
    await new Promise(res => setTimeout(res, 120));
  }
  const keys = Object.keys(hosts);
  let s = 'Hosts: ';
  for(const k of keys){
    s += `${k}=${hosts[k]}  `;
  }
  if(keys.length === 1) s += '(looks sticky or only 1 healthy target)';
  document.getElementById('testres').innerText = s;
}

refreshDash();
setInterval(refreshDash, 3000);
</script>
"""

STRESS = """
<a class="back" href="/">⬅ Back</a>
<div class="card-wide">
  <h2 style="margin-top:0;">🧪 Auto-Scaling Load Simulator</h2>
  <p class="small">
    Adjust worker processes on <span class="mono" id="host">...</span>, then click <b>APPLY</b>.
  </p>

  <div class="row">
    <label><b>Worker processes:</b></label>
    <input id="slider" type="range" min="0" max="32" value="0" oninput="sliderVal.innerText=this.value"/>
    <span class="mono"><b id="sliderVal">0</b></span>
    <button class="btn btn-primary" onclick="apply()">APPLY</button>
    <button class="btn btn-ghost" onclick="refresh()">REFRESH</button>
  </div>

  <div class="row" style="margin-top:12px;">
    <div class="small mono">Running on this host: <span id="running">0</span></div>
  </div>

  <h3 style="margin-top:18px;">Running Processes</h3>
  <table>
    <thead>
      <tr>
        <th style="width:140px;">Action</th>
        <th>PROCESS ID</th>
        <th>NAME</th>
        <th>STARTED</th>
        <th>HOST</th>
      </tr>
    </thead>
    <tbody id="tbody"></tbody>
  </table>

  <div style="margin-top:14px; display:flex; justify-content:flex-end;">
    <button class="btn btn-danger" onclick="killAll()">KILL ALL PROCCESS</button>
  </div>
</div>

<script>
const slider = document.getElementById('slider');
const sliderVal = document.getElementById('sliderVal');

function fmt(ts){
  const d = new Date(ts*1000);
  return d.toLocaleTimeString();
}

async function refresh(){
  const r = await fetch('/stress/list', {cache:'no-store'});
  const j = await r.json();

  document.getElementById('host').innerText = j.host;
  document.getElementById('running').innerText = j.processes.length;

  const tb = document.getElementById('tbody');
  tb.innerHTML = '';

  for(const p of j.processes){
    const tr = document.createElement('tr');

    const tdA = document.createElement('td');
    const btn = document.createElement('button');
    btn.className = 'btn';
    btn.innerText = 'KILL';
    btn.onclick = async () => {
      await fetch('/stress/kill?pid=' + encodeURIComponent(p.pid), {method:'POST'});
      refresh();
    };
    tdA.appendChild(btn);

    const tdPid = document.createElement('td'); tdPid.className='mono'; tdPid.innerText = p.pid;
    const tdName = document.createElement('td'); tdName.innerText = p.name;
    const tdStarted = document.createElement('td'); tdStarted.className='mono'; tdStarted.innerText = fmt(p.started);
    const tdHost = document.createElement('td'); tdHost.className='mono'; tdHost.innerText = p.host;

    tr.appendChild(tdA);
    tr.appendChild(tdPid);
    tr.appendChild(tdName);
    tr.appendChild(tdStarted);
    tr.appendChild(tdHost);
    tb.appendChild(tr);
  }
}

async function apply(){
  const count = slider.value;
  await fetch('/stress/apply?count=' + encodeURIComponent(count), {method:'POST'});
  await refresh();
}

async function killAll(){
  await fetch('/stress/kill_all', {method:'POST'});
  await refresh();
}

refresh();
setInterval(refresh, 2000);
</script>
"""

S3PAGE = """
<a class="back" href="/">⬅ Back</a>
<div class="card-wide">
  <h2 style="margin-top:0;">📦 S3 Panel (Read-Only for Everyone)</h2>
  <p class="small">Listing & downloading is available to everyone. Upload/Delete requires <b>Admin Token</b>.</p>

  <div class="row">
    <label><b>Region</b></label>
    <input id="region" placeholder="us-east-1" value="__REGION__"/>
    <label><b>Bucket</b></label>
    <input id="bucket" placeholder="bucket-name" value="__BUCKET__"/>
    <button class="btn btn-ghost" onclick="refreshList()">Refresh List</button>
  </div>

  <h3 style="margin-top:16px;">📂 Objects</h3>
  <table>
    <thead>
      <tr>
        <th>Key</th>
        <th style="width:110px;">Size</th>
        <th style="width:170px;">LastModified</th>
        <th style="width:220px;">Actions</th>
      </tr>
    </thead>
    <tbody id="objs"></tbody>
  </table>

  <p id="listerr" class="mono small"></p>

  <hr style="border:none; border-top:1px solid rgba(0,0,0,0.1); margin:14px 0;"/>

  <h3>⬆️ Admin Upload/Delete</h3>
  <div class="row">
    <label><b>Admin Token</b></label>
    <input id="token" placeholder="enter admin token"/>
  </div>

  <form id="upform" style="margin-top:10px;">
    <div class="row">
      <label><b>Key (optional)</b></label>
      <input id="key" placeholder="uploads/myfile.txt"/>
      <label><b>File</b></label>
      <input id="file" type="file" required/>
      <button class="btn btn-primary" type="submit">Upload</button>
    </div>
  </form>
  <p id="upres" class="mono small"></p>
</div>

<script>
function base(){
  return {
    region: document.getElementById('region').value,
    bucket: document.getElementById('bucket').value,
  };
}
function token(){ return document.getElementById('token').value; }

async function refreshList(){
  const r = await fetch('/s3/list', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(base())
  });
  const t = await r.text();
  if(!r.ok){ document.getElementById('listerr').innerText = r.status + " " + t; return; }
  document.getElementById('listerr').innerText = "";
  const j = JSON.parse(t);

  const tb = document.getElementById('objs');
  tb.innerHTML = "";

  for(const o of j.objects){
    const tr = document.createElement('tr');

    const tdK = document.createElement('td'); tdK.className='mono'; tdK.innerText = o.key;
    const tdS = document.createElement('td'); tdS.className='mono'; tdS.innerText = o.size;
    const tdM = document.createElement('td'); tdM.className='mono'; tdM.innerText = o.last_modified;

    const tdA = document.createElement('td');

    const dl = document.createElement('button'); dl.className='btn'; dl.innerText='DOWNLOAD';
    dl.onclick = async () => {
      const rr = await fetch('/s3/download', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({...base(), key: o.key})
      });
      if(!rr.ok){ alert("download failed"); return; }
      const blob = await rr.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = o.key.split('/').pop() || 'download';
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(url);
    };

    const del = document.createElement('button'); del.className='btn btn-danger'; del.style.marginLeft="8px"; del.innerText='DELETE';
    del.onclick = async () => {
      const rr = await fetch('/s3/delete', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({...base(), token: token(), key: o.key})
      });
      if(!rr.ok){ alert(await rr.text()); }
      await refreshList();
    };

    tdA.appendChild(dl);
    tdA.appendChild(del);

    tr.appendChild(tdK); tr.appendChild(tdS); tr.appendChild(tdM); tr.appendChild(tdA);
    tb.appendChild(tr);
  }
}

document.getElementById('upform').addEventListener('submit', async (e) => {
  e.preventDefault();
  const file = document.getElementById('file').files[0];
  const key = document.getElementById('key').value;

  const fd = new FormData();
  fd.append('region', base().region);
  fd.append('bucket', base().bucket);
  fd.append('token', token());
  if(key) fd.append('key', key);
  fd.append('file', file);

  const r = await fetch('/s3/upload', {method:'POST', body: fd});
  const t = await r.text();
  document.getElementById('upres').innerText = r.status + " " + t;
  await refreshList();
});

refreshList();
</script>
"""

# -------------------------
# HTTP Handler
# -------------------------
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body=b"", content_type="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, b"OK")

        if self.path == "/":
            return self._send(200, html_bytes(wrapper("Michael AWS Project", INDEX)), "text/html; charset=utf-8")

        if self.path == "/stress":
            return self._send(200, html_bytes(wrapper("Load Simulator", STRESS)), "text/html; charset=utf-8")

        if self.path == "/s3":
            body = S3PAGE.replace("__BUCKET__", DEFAULT_BUCKET or "").replace("__REGION__", REGION)
            return self._send(200, html_bytes(wrapper("S3 Panel", body)), "text/html; charset=utf-8")

        if self.path == "/whoami":
            return self._json({"hostname": HOSTNAME, "bucket": DEFAULT_BUCKET, "region": REGION})

        if self.path == "/platform/status":
            return self._json(platform_status())

        if self.path == "/stress/list":
            return self._json({"host": HOSTNAME, "processes": list_procs()})

        return self._send(404, b"Not Found")

    def do_POST(self):
        # Stress
        if self.path.startswith("/stress/apply"):
            q = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(q)
            count = int(params.get("count", ["0"])[0])
            new_count = apply_count(count)
            return self._json({"ok": True, "running": new_count, "host": HOSTNAME, "processes": list_procs()})

        if self.path.startswith("/stress/kill"):
            q = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(q)
            pid = int(params.get("pid", ["0"])[0])
            ok = kill_pid(pid)
            return self._json({"ok": ok, "host": HOSTNAME, "processes": list_procs()})

        if self.path == "/stress/kill_all":
            kill_all()
            return self._json({"ok": True, "host": HOSTNAME, "processes": list_procs()})

        # --- S3 list/download for everyone ---
        if self.path in ("/s3/list", "/s3/download"):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="ignore")
            try:
                data = json.loads(raw or "{}")
            except Exception:
                return self._send(400, b"bad json")

            region = (data.get("region") or "").strip() or REGION
            bucket = (data.get("bucket") or "").strip()
            key = (data.get("key") or "").strip()

            if not bucket:
                return self._send(400, b"bucket is required")

            try:
                s3r = boto3.client("s3", region_name=region, config=cfg)

                if self.path == "/s3/list":
                    resp = s3r.list_objects_v2(Bucket=bucket)
                    objs = []
                    for o in resp.get("Contents", []):
                        objs.append({
                            "key": o["Key"],
                            "size": o.get("Size", 0),
                            "last_modified": str(o.get("LastModified", "")),
                        })
                    return self._json({"region": region, "bucket": bucket, "objects": objs})

                if self.path == "/s3/download":
                    if not key:
                        return self._send(400, b"key required")
                    obj = s3r.get_object(Bucket=bucket, Key=key)
                    body = obj["Body"].read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", f'attachment; filename="{key.split("/")[-1] or "download"}"')
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

            except Exception as e:
                return self._send(500, f"s3 error: {e}".encode("utf-8"))

        # --- S3 delete requires admin token ---
        if self.path == "/s3/delete":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="ignore")
            try:
                data = json.loads(raw or "{}")
            except Exception:
                return self._send(400, b"bad json")

            token = (data.get("token") or "").strip()
            if not require_admin(token):
                return self._send(403, b"Forbidden: invalid admin token")

            region = (data.get("region") or "").strip() or REGION
            bucket = (data.get("bucket") or "").strip()
            key = (data.get("key") or "").strip()

            if not bucket or not key:
                return self._send(400, b"bucket and key required")

            try:
                s3r = boto3.client("s3", region_name=region, config=cfg)
                s3r.delete_object(Bucket=bucket, Key=key)
                return self._send(200, b"deleted")
            except Exception as e:
                return self._send(500, f"s3 error: {e}".encode("utf-8"))

        # --- S3 upload requires admin token ---
        if self.path == "/s3/upload":
            ctype = self.headers.get("Content-Type", "")
            if "multipart/form-data" not in ctype:
                return self._send(400, b"Expected multipart/form-data")

            boundary = ctype.split("boundary=")[-1].encode()
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)

            parts = raw.split(b"--" + boundary)
            fields = {}
            file_bytes = None
            filename = None

            for p in parts:
                if b"Content-Disposition" not in p:
                    continue
                head, _, body = p.partition(b"\r\n\r\n")
                body = body.rstrip(b"\r\n")
                disp = head.decode(errors="ignore")

                def setf(name):
                    fields[name] = body.decode(errors="ignore")

                if 'name="region"' in disp: setf("region")
                elif 'name="bucket"' in disp: setf("bucket")
                elif 'name="token"' in disp: setf("token")
                elif 'name="key"' in disp: setf("key")
                elif 'name="file"' in disp:
                    file_bytes = body
                    fn_idx = disp.find("filename=")
                    if fn_idx != -1:
                        try:
                            filename = disp[fn_idx:].split('"')[1]
                        except Exception:
                            filename = None

            token = (fields.get("token") or "").strip()
            if not require_admin(token):
                return self._send(403, b"Forbidden: invalid admin token")

            region = (fields.get("region") or "").strip() or REGION
            bucket = (fields.get("bucket") or "").strip()
            key = (fields.get("key") or "").strip()

            if not bucket:
                return self._send(400, b"bucket is required")
            if file_bytes is None:
                return self._send(400, b"file is required")
            if not key:
                key = f"uploads/{filename or ('file-' + str(int(time.time())))}"

            try:
                s3r = boto3.client("s3", region_name=region, config=cfg)
                s3r.put_object(Bucket=bucket, Key=key, Body=file_bytes)
                return self._send(200, f"uploaded to s3://{bucket}/{key} ({region})".encode("utf-8"))
            except Exception as e:
                return self._send(500, f"upload failed: {e}".encode("utf-8"))

        return self._send(404, b"Not Found")


HTTPServer(("", PORT), Handler).serve_forever()
