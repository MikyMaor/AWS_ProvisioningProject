import boto3
import yaml
import sys
import time
import json
import random
import string
import base64
from botocore.exceptions import ClientError
from botocore.exceptions import WaiterError


STATE_FILE = "state.json"


def rand(k=6):
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=k))


def load_config():
    return yaml.safe_load(open("config.yaml", "r", encoding="utf-8"))


def save_state(data):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

# -- load state from previous deploy ---
def load_state():
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

# -- parse command line args ---
def parse_args(argv):
    if len(argv) < 2:
        raise SystemExit("Usage: python deploy.py deploy|status|destroy --env <name>")

    cmd = argv[1]
    env = None
    if "--env" in argv:
        i = argv.index("--env")
        if i + 1 < len(argv):
            env = argv[i + 1]

    if env is None:
        env = load_config().get("env", "dev")

    return cmd, env

# -- ensure S3 bucket exists ---
def ensure_bucket(s3, region, bucket_name):
    if region == "us-east-1":
        s3.create_bucket(Bucket=bucket_name)
    else:
        s3.create_bucket(
            Bucket=bucket_name,
            CreateBucketConfiguration={"LocationConstraint": region},
        )

    # Block Public Access (MVP requirement)
    s3.put_public_access_block(
        Bucket=bucket_name,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        },
    )

# -- render userdata script with placeholders ---
def render_userdata(bucket_name: str, admin_token: str, asg_name: str, tg_arn: str, region: str) -> str:
    with open("userdata.sh", "r", encoding="utf-8") as f:
        ud = f.read()

    required = ["__ASSET_BUCKET__", "__ADMIN_TOKEN__", "__ASG_NAME__", "__TG_ARN__", "__REGION__"]
    for ph in required:
        if ph not in ud:
            raise SystemExit(f"userdata.sh must contain {ph}")

    ud = ud.replace("__ASSET_BUCKET__", bucket_name)
    ud = ud.replace("__ADMIN_TOKEN__", admin_token)
    ud = ud.replace("__ASG_NAME__", asg_name)
    ud = ud.replace("__TG_ARN__", tg_arn)
    ud = ud.replace("__REGION__", region)

    return base64.b64encode(ud.encode("utf-8")).decode("utf-8")



# -- VPC + subnets ---
def get_default_vpc_and_subnets(ec2):
    vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
    if not vpcs:
        raise SystemExit("No default VPC found. Either create one or extend script to create VPC.")
    vpc_id = vpcs[0]["VpcId"]

    subnets = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}])["Subnets"]
    # Prefer subnets across different AZs
    subnet_ids = [s["SubnetId"] for s in subnets]
    if len(subnet_ids) < 2:
        raise SystemExit("Need at least 2 subnets in the VPC for ALB.")
    return vpc_id, subnet_ids

# -- Security Groups ---
def ensure_security_groups(ec2, vpc_id, prefix):
    # ALB SG: allow 80 from world
    alb_sg = ec2.create_security_group(
        GroupName=f"{prefix}-alb-sg-{rand()}",
        Description="ALB SG",
        VpcId=vpc_id,
    )["GroupId"]

    ec2.authorize_security_group_ingress(
        GroupId=alb_sg,
        IpProtocol="tcp",
        FromPort=80,
        ToPort=80,
        CidrIp="0.0.0.0/0",
    )

    # EC2 SG: allow 80 only from ALB SG
    ec2_sg = ec2.create_security_group(
        GroupName=f"{prefix}-ec2-sg-{rand()}",
        Description="EC2 SG",
        VpcId=vpc_id,
    )["GroupId"]

    ec2.authorize_security_group_ingress(
    GroupId=ec2_sg,
    IpPermissions=[
        {
            "IpProtocol": "tcp",
            "FromPort": 80,
            "ToPort": 80,
            "UserIdGroupPairs": [{"GroupId": alb_sg}],
        }
    ],
)

    return alb_sg, ec2_sg

# --- get latest Amazon Linux 2 AMI ---
def get_latest_amzn2_ami(ec2):
    # Amazon Linux 2 x86_64
    images = ec2.describe_images(
        Owners=["amazon"],
        Filters=[
            {"Name": "name", "Values": ["amzn2-ami-hvm-*-x86_64-gp2"]},
            {"Name": "state", "Values": ["available"]},
        ],
    )["Images"]
    if not images:
        raise SystemExit("Could not find Amazon Linux 2 AMI.")
    # sort by CreationDate desc
    images.sort(key=lambda x: x["CreationDate"], reverse=True)
    return images[0]["ImageId"]

#--- main deployment function ---
def deploy(env: str):
    config = load_config()
    region = config["region"]
    instance_type = config.get("instance_type", "t3.micro")
    asg_cfg = config.get("asg", {"min": 1, "desired": 2, "max": 3})

    ec2 = boto3.client("ec2", region_name=region)
    s3 = boto3.client("s3", region_name=region)
    elb = boto3.client("elbv2", region_name=region)
    autoscaling = boto3.client("autoscaling", region_name=region)
    iam = boto3.client("iam")

    prefix = f"michael-{env}"
    state = {"region": region, "env": env}
    
    asg_name = f"{prefix}-asg-{rand(4)}"
    state["asg_name"] = asg_name


    # --- S3 ---
    bucket = f"{prefix}-assets-{rand()}"
    ensure_bucket(s3, region, bucket)

    # assets (static files) upload to S3 for ALB to serve
    s3.put_object(
        Bucket=bucket,
        Key="assets/logo.txt",
        Body=b"Hello from S3",
        ContentType="text/plain; charset=utf-8",
    )
    # app (GUI) code upload to S3 for EC2 to download and run on startup
    with open("app.py", "rb") as f:
        s3.put_object(
            Bucket=bucket,
            Key="app/app.py",
            Body=f.read(),
            ContentType="text/x-python; charset=utf-8",
        )
    state["bucket"] = bucket



    # --- IAM ---
    role_name = f"{prefix}-ec2-role-{rand()}"
    profile_name = f"{role_name}-profile"

    assume_policy = {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "ec2.amazonaws.com"},
            "Action": "sts:AssumeRole"
        }]
    }

    iam.create_role(RoleName=role_name, AssumeRolePolicyDocument=json.dumps(assume_policy))
    iam.attach_role_policy(
        RoleName=role_name,
        PolicyArn="arn:aws:iam::aws:policy/AmazonS3ReadOnlyAccess"
    )
    put_policy = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "AllowUploadToUploadsPrefixOnly",
            "Effect": "Allow",
            "Action": ["s3:PutObject"],
            "Resource": [f"arn:aws:s3:::{bucket}/uploads/*"]
        }
    ]
}

    iam.put_role_policy(
    RoleName=role_name,
    PolicyName=f"{prefix}-put-uploads",
    PolicyDocument=json.dumps(put_policy)
)
    iam.attach_role_policy(
    RoleName=role_name,
    PolicyArn="arn:aws:iam::aws:policy/AutoScalingReadOnlyAccess"
    )

    iam.attach_role_policy(
    RoleName=role_name,
    PolicyArn="arn:aws:iam::aws:policy/ElasticLoadBalancingReadOnly"
    )
    
    bucket_arn = f"arn:aws:s3:::{bucket}"
    objects_arn = f"arn:aws:s3:::{bucket}/*"

    s3_inline_policy = {
         "Version": "2012-10-17",
         "Statement": [
            {
                 "Sid": "ListBucket",
                 "Effect": "Allow",
                  "Action": ["s3:ListBucket"],
                  "Resource": [bucket_arn],
         },
         {
                 "Sid": "ObjectRWDelete",
                  "Effect": "Allow",
                  "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                  "Resource": [objects_arn],
             },
        ],
    }

    iam.put_role_policy(
         RoleName=role_name,
         PolicyName=f"{prefix}-s3-inline",
         PolicyDocument=json.dumps(s3_inline_policy),
    )
    

    iam.create_instance_profile(InstanceProfileName=profile_name)

    # eventual consistency retry loop for adding role to instance profile (very common AWS gotcha) 
    for _ in range(12):
        try:
            iam.add_role_to_instance_profile(InstanceProfileName=profile_name, RoleName=role_name)
            break
        except ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchEntity",):
                time.sleep(5)
                continue
            raise

    state["role"] = role_name
    state["instance_profile"] = profile_name

    # --- VPC + subnets use default VPC and subnets ---
    vpc_id, subnet_ids = get_default_vpc_and_subnets(ec2)
    state["vpc_id"] = vpc_id
    state["subnet_ids"] = subnet_ids

    # --- Security Groups ---
    alb_sg, ec2_sg = ensure_security_groups(ec2, vpc_id, prefix)
    state["alb_sg"] = alb_sg
    state["ec2_sg"] = ec2_sg

    # --- Target Group ---
    resp = elb.create_target_group(
        Name=f"{prefix}-tg-{rand(4)}",
        Protocol="HTTP",
        Port=80,
        VpcId=vpc_id,
        HealthCheckProtocol="HTTP",
        HealthCheckPath="/health",
        HealthCheckIntervalSeconds=30,
        HealthCheckTimeoutSeconds=10,
        HealthyThresholdCount=2,
        UnhealthyThresholdCount=5,
        TargetType="instance",
    )

    # DEBUG: see what AWS returned (one-time)
    # print("create_target_group response:", json.dumps(resp, default=str, indent=2))

    tgs = resp.get("TargetGroups", [])
    if not tgs:
        raise SystemExit("create_target_group returned no TargetGroups")
    tg_arn = tgs[0].get("TargetGroupArn")
    if not tg_arn:
        raise SystemExit(f"TargetGroupArn missing in response: {tgs[0]}")
    state["tg_arn"] = tg_arn

    # Stickiness OFF (so refresh can hit different instances)
    elb.modify_target_group_attributes(
        TargetGroupArn=tg_arn,
        Attributes=[
            {"Key": "stickiness.enabled", "Value": "false"},
        ],
    )


    # --- ALB ---
    lb = elb.create_load_balancer(
        Name=f"{prefix}-alb-{rand(4)}",
        Subnets=subnet_ids[:2],
        SecurityGroups=[alb_sg],
        Scheme="internet-facing",
        Type="application",
        IpAddressType="ipv4",
    )["LoadBalancers"][0]
    alb_arn = lb["LoadBalancerArn"]
    alb_dns = lb["DNSName"]
    state["alb_arn"] = alb_arn
    state["alb_dns"] = alb_dns

    # --- Listener ---
    listener = elb.create_listener(
        LoadBalancerArn=alb_arn,
        Protocol="HTTP",
        Port=80,
        DefaultActions=[{"Type": "forward", "TargetGroupArn": tg_arn}],
    )["Listeners"][0]
    state["listener_arn"] = listener["ListenerArn"]

    # --- Launch Template ---
    ami_id = get_latest_amzn2_ami(ec2)
    state["ami_id"] = ami_id

    admin_token = config.get("admin_token", "CHANGE_ME")
    user_data_b64 = render_userdata(bucket, admin_token, asg_name, tg_arn, region)
    lt = ec2.create_launch_template(
        LaunchTemplateName=f"{prefix}-lt-{rand()}",
        LaunchTemplateData={
            "ImageId": ami_id,
            "InstanceType": instance_type,
            "KeyName": "michael-key",
            "UserData": user_data_b64,
            "SecurityGroupIds": [ec2_sg],
            "IamInstanceProfile": {"Name": profile_name},
        },
    )["LaunchTemplate"]
    lt_id = lt["LaunchTemplateId"]
    state["launch_template_id"] = lt_id

    # --- ASG ---
    autoscaling.create_auto_scaling_group(
        AutoScalingGroupName=asg_name,
        MinSize=int(asg_cfg["min"]),
        DesiredCapacity=int(asg_cfg["desired"]),
        MaxSize=int(asg_cfg["max"]),
        VPCZoneIdentifier=",".join(subnet_ids[:2]),
        LaunchTemplate={"LaunchTemplateId": lt_id, "Version": "$Latest"},
        TargetGroupARNs=[tg_arn],
        HealthCheckType="ELB",
        HealthCheckGracePeriod=300,
    )
    state["asg_name"] = asg_name

    # --- Scaling policy (CPU target tracking) ---
    autoscaling.put_scaling_policy(
        AutoScalingGroupName=asg_name,
        PolicyName=f"{prefix}-cpu-target-{rand(4)}",
        PolicyType="TargetTrackingScaling",
        TargetTrackingConfiguration={
            "PredefinedMetricSpecification": {"PredefinedMetricType": "ASGAverageCPUUtilization"},
            "TargetValue": 50.0,
        },
    )

    save_state(state)

    print("DEPLOY COMPLETE")
    print("ALB DNS:", alb_dns)
    print("Try: http://%s/health" % alb_dns)
    print("Try: http://%s/" % alb_dns)
    print("Try: http://%s/assets/logo.txt" % alb_dns)

# -- status function ---
def status(env: str):
    st = load_state()
    if st.get("env") != env:
        print(f"state.json env is '{st.get('env')}', you asked for '{env}'")

    region = st["region"]
    elb = boto3.client("elbv2", region_name=region)
    autoscaling = boto3.client("autoscaling", region_name=region)

    out = dict(st)

    # ASG size
    try:
        resp = autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=[st["asg_name"]])
        if resp["AutoScalingGroups"]:
            g = resp["AutoScalingGroups"][0]
            out["asg_current_desired"] = g["DesiredCapacity"]
            out["asg_instances"] = [i["InstanceId"] for i in g.get("Instances", [])]
    except Exception:
        pass

    # Target health
    try:
        th = elb.describe_target_health(TargetGroupArn=st["tg_arn"])
        out["target_health"] = [
            {"id": d["Target"]["Id"], "state": d["TargetHealth"]["State"]}
            for d in th["TargetHealthDescriptions"]
        ]
    except Exception:
        pass

    print(json.dumps(out, indent=2))

# -- destroy function ---
def destroy(env: str):
    st = load_state()
    region = st["region"]

    ec2 = boto3.client("ec2", region_name=region)
    s3 = boto3.client("s3", region_name=region)
    elb = boto3.client("elbv2", region_name=region)
    autoscaling = boto3.client("autoscaling", region_name=region)
    iam = boto3.client("iam")

    print("Starting DESTROY...")

    # --- ASG ---
    asg_name = st.get("asg_name")
    if asg_name:
        try:
            # scale down
            autoscaling.update_auto_scaling_group(
                AutoScalingGroupName=asg_name, MinSize=0, DesiredCapacity=0
            )

            # best-effort: terminate instances explicitly (faster cleanup of ENIs/SG deps)
            try:
                g = autoscaling.describe_auto_scaling_groups(
                    AutoScalingGroupNames=[asg_name]
                )["AutoScalingGroups"]
                if g:
                    inst_ids = [i["InstanceId"] for i in g[0].get("Instances", [])]
                    if inst_ids:
                        ec2.terminate_instances(InstanceIds=inst_ids)
            except ClientError:
                pass

            autoscaling.delete_auto_scaling_group(
                AutoScalingGroupName=asg_name, ForceDelete=True
            )

            # wait until ASG is really gone
            for _ in range(30):
                resp = autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name])
                if not resp.get("AutoScalingGroups"):
                    break
                time.sleep(5)

        except ClientError:
            pass


    time.sleep(20)  # let instances terminate fully

    # ---------- Launch Template ----------
    lt_id = st.get("launch_template_id")
    if lt_id:
        print("Deleting Launch Template:", lt_id)
        try:
            ec2.delete_launch_template(LaunchTemplateId=lt_id)
        except ClientError as e:
            print("LT delete error:", e)

    # ---------- Listener ----------
    listener_arn = st.get("listener_arn")
    if listener_arn:
        print("Deleting Listener")
        try:
            elb.delete_listener(ListenerArn=listener_arn)
        except ClientError as e:
            print("Listener delete error:", e)

    # ---------- ALB ----------
    alb_arn = st.get("alb_arn")
    if alb_arn:
        try:
            elb.delete_load_balancer(LoadBalancerArn=alb_arn)

            # wait until ALB is really deleted (releases ENIs that block SG deletion)
            try:
                waiter = elb.get_waiter("load_balancers_deleted")
                waiter.wait(LoadBalancerArns=[alb_arn])
            except (WaiterError, Exception):
                # fallback: short sleep if waiter isn't happy
                time.sleep(30)

            # extra buffer for ENI release
            time.sleep(20)

        except ClientError:
            pass

    # ---------- Target Group ----------
    tg_arn = st.get("tg_arn")
    if tg_arn:
        print("Deleting Target Group")
        try:
            elb.delete_target_group(TargetGroupArn=tg_arn)
        except ClientError as e:
            print("TG delete error:", e)

    time.sleep(10)

    # --- Security Groups (retry because ENIs can linger) ---
    for sg_key in ("ec2_sg", "alb_sg"):
        sg_id = st.get(sg_key)
        if not sg_id:
            continue

        for attempt in range(1, 25):  # up to ~2 minutes
            try:
                ec2.delete_security_group(GroupId=sg_id)
                break
            except ClientError as e:
                code = e.response["Error"].get("Code", "")
                if code == "DependencyViolation":
                    time.sleep(5)
                    continue
                # other error -> don't spin forever
                break


    # ---------- IAM ----------
    role_name = st.get("role")
    profile_name = st.get("instance_profile")

    if profile_name and role_name:
        try:
            iam.remove_role_from_instance_profile(
                InstanceProfileName=profile_name,
                RoleName=role_name
            )
        except ClientError:
            pass

    if profile_name:
        try:
            iam.delete_instance_profile(InstanceProfileName=profile_name)
        except ClientError:
            pass

    if role_name:
        try:
            attached = iam.list_attached_role_policies(RoleName=role_name).get("AttachedPolicies", [])
            for p in attached:
                iam.detach_role_policy(RoleName=role_name, PolicyArn=p["PolicyArn"])
        except ClientError:
            pass

        try:
            inline = iam.list_role_policies(RoleName=role_name).get("PolicyNames", [])
            for name in inline:
                iam.delete_role_policy(RoleName=role_name, PolicyName=name)
        except ClientError:
            pass

        try:
            iam.delete_role(RoleName=role_name)
        except ClientError:
            pass

    # ---------- S3 ----------
    bucket = st.get("bucket")
    if bucket:
        print("Emptying S3 bucket:", bucket)
        try:
            paginator = s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket):
                objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if objs:
                    s3.delete_objects(
                        Bucket=bucket,
                        Delete={"Objects": objs}
                    )

            print("Deleting S3 bucket")
            s3.delete_bucket(Bucket=bucket)
        except ClientError as e:
            print("S3 delete error:", e)

    print("DESTROY COMPLETE")



if __name__ == "__main__":
    cmd, env = parse_args(sys.argv)

    if cmd == "deploy":
        deploy(env)
    elif cmd == "status":
        status(env)
    elif cmd == "destroy":
        destroy(env)
    else:
        raise SystemExit("Unknown command. Use deploy|status|destroy")
