# 🚀 Michael AWS Project — Auto Scaling + ALB + S3 Admin Panel + Stress Simulator

A full AWS mini-platform deployed with a single Python CLI script.  
It provisions an **Application Load Balancer**, **Auto Scaling Group**, **Target Group**, **EC2 instances (Amazon Linux)**, **IAM Role**, and an **S3 Bucket**, and runs a lightweight web app that includes:

✅ **Live Dashboard** (ASG + Target Group health in real-time)  
✅ **Stress Test UI** (spawn CPU workers to trigger scale-out)  
✅ **S3 Panel** (upload/list/download/delete objects — Admin-only)  
✅ **/health** endpoint for ALB Target Group health checks

---

## ✨ What this project demonstrates

- **Infrastructure automation** using `boto3` (no CloudFormation/Terraform)
- **ALB → Target Group → ASG** wiring end-to-end
- **Auto Scaling Target Tracking Policy** (CPU based)
- **Secure S3 bucket** (Block Public Access)
- **Instance bootstrapping** using `userdata.sh` + `systemd` service
- A clean **web UI** for observing scaling behavior

---

## 🧱 Architecture

```
Internet
  |
  v
[ Application Load Balancer ]
  |
  v
[ Target Group ]  <-- /health checks
  |
  v
[ Auto Scaling Group ]
  |
  v
[ EC2 Instances ]  --> Runs app.py via systemd
  |
  v
[ S3 Bucket ]  --> App + assets
```

---

## 🧰 Tech Stack

- Python 3
- boto3 / botocore
- AWS: EC2, ALB (ELBv2), ASG, IAM, S3
- systemd (Amazon Linux)
- Minimal HTTP server (no Flask needed)

---

## ✅ Prerequisites

- AWS account + credentials configured locally  
  (via `aws configure` or environment variables)
- Python 3.10+ recommended
- Permissions to create:
  - EC2 / Security Groups
  - Load Balancer / Target Group
  - Auto Scaling Group
  - IAM Role + Instance Profile
  - S3 Bucket

Install deps:

```bash
python -m venv venv
# Windows:
venv\Scripts\activate
# macOS/Linux:
source venv/bin/activate

pip install -r requirements.txt
```

---

## ⚙️ Configuration

Create `config.yaml` (DO NOT COMMIT IT):

```yaml
region: us-east-1
env: dev
instance_type: t3.micro

asg:
  min: 1
  desired: 2
  max: 4

admin_token: CHANGE_ME_SUPER_SECRET
```

### 🔐 Security note (important)
**Never commit secrets** like `admin_token` into GitHub.  
Use `.gitignore` (see below) and consider using environment variables for production.

---

## 🚀 Deploy

```bash
python deploy.py deploy --env dev
```

You should see output like:

- `DEPLOY COMPLETE`
- `ALB DNS: <your-alb>.elb.amazonaws.com`
- Try:
  - `http://<ALB_DNS>/`
  - `http://<ALB_DNS>/health`
  - `http://<ALB_DNS>/stress`
  - `http://<ALB_DNS>/s3`
  - `http://<ALB_DNS>/platform/status`

---

## 🖥️ Web UI

### 🏠 Home
- Entry point that links to:
  - **Load / Stress Simulator**
  - **S3 Admin Panel**
  - **Live Dashboard** (ASG + TG health and targets)

### 🧪 Stress Simulator
Use the slider to spawn worker processes (CPU load).  
This is designed to trigger ASG scale-out when CPU rises.

### 📦 S3 Admin Panel
Admin-only actions to:
- List objects
- Download
- Upload
- Delete

---

## 📡 Live Status API

### `GET /health`
Used by Target Group health checks.

### `GET /platform/status`
Returns a JSON with:
- ASG desired capacity & InService instances
- Target Group targets + health
- server hostname & region

### `GET /whoami`
Returns which instance responded (useful to verify load balancing).

---

## 🧨 Destroy (cleanup)

```bash
python deploy.py destroy --env dev
```

This deletes:
- ASG + instances
- Launch Template
- Listener
- ALB
- Target Group
- Security Groups
- IAM role/profile (if created by script)
- S3 bucket (empties first)

---

## 🧠 Troubleshooting

### ❌ 502 Bad Gateway
Usually means the Target Group targets are unhealthy.

Checklist:
- Open `http://<ALB_DNS>/health`
- Verify `platform-app.service` is running on EC2
- Check `/var/log/platform-app.log` and `/var/log/platform-userdata.log`
- Make sure instance SG allows inbound 80 from ALB SG

### ❌ Targets stuck in UNHEALTHY
- Confirm the health check path is `/health`
- Confirm app listens on port `80`
- Check the **Health Check Grace Period** in ASG
- Make sure userdata installs Python packages successfully

### ❌ S3 AccessDenied on upload/delete
Your EC2 Role needs:
- `s3:PutObject`
- `s3:DeleteObject`
- `s3:ListBucket`
- `s3:GetObject`

---

## 🧷 Recommended `.gitignore`

```gitignore
venv/
__pycache__/
*.pyc
state.json
config.yaml
.DS_Store
.env
```

---

## 🏁 Roadmap / Ideas

- Add CloudWatch dashboard view inside the UI
- Add per-instance CPU/RAM metrics display
- Add optional HTTPS listener
- Replace inline HTML with templates

---

## 📝 License

MIT — feel free to use, modify, and learn from it.

---

## 🙌 Author

**Michael**  
AWS Auto Scaling + ALB Project (Course / Lab)
