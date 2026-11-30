import os
import re
import signal
import subprocess
import threading
import time
import socket
import modal

# =============================================================================
# SeaweedFS on Modal —— 服务端加密版（SSE-S3，主密钥来自 Modal Secret）mysse
#
# 目标：只拿到 Modal Volume 的人看不到文件内容；只有通过本服务（S3 接口，
#       且 Secret 里的主密钥正确）才能读出明文。
#
# 做法：
#   1. 主密钥放 Modal Secret，以环境变量 WEED_S3_SSE_KEY 注入，不写入 Volume。
#   2. 启动后给每个桶设置"默认加密 AES256"，客户端不带加密头也会被加密。
#   3. 启动后自检：上传不带加密头的测试对象，确认服务端标记为 AES256，否则拒绝服务。
#   4. 默认只暴露 S3 端口；filer / master 仅供临时查看（见 EXPOSE 说明）。
#   5. 写成类：enter 启动 weed，exit 先让 weed 正常退出，再提交 Volume。
#
# 【仍未验证的事项，文件末尾有对应测试步骤】
#   - Volume 里是否真的没有明文（T2，最关键）
#   - Modal 单个 HTTP 请求 150 秒上限对大文件的实际影响（T3）
#   - 缩容、重启后数据是否完整（T4）
#   - 不带凭据访问 S3 是否被拒绝（T6）
#   - CPU 0.25 / 内存 300MB 是否够用（看 Modal 面板的实际占用）
# =============================================================================

# ====================== 配置区（所有可调参数都在这里） ======================
APP_NAME = "seaweedfs"
VOLUME_NAME = "seaweedfs-data"

# ---------- 镜像：Debian + 官方预编译二进制 ----------
# （官方镜像在 Modal 构建时会在 skopeo 检查步骤失败，所以不使用）
BASE_IMAGE = "debian:bookworm-slim"

# 二进制下载用的 Release 标签：
#   "latest"：每次重新构建可能拿到新版本，SSE 行为可能随版本变化。
#   稳定后建议固定成具体标签。标签格式我不确定是 "4.55" 还是 "4.55.0"，
#   写错会 404，可先用 curl -sI 检查：
#   curl -sI https://github.com/seaweedfs/seaweedfs/releases/download/<标签>/linux_amd64.tar.gz
BINARY_TAG = "latest"

# ---------- 对外暴露哪个服务（Modal 一个函数只能暴露一个端口） ----------
#   "s3"     -> S3 API（日常使用，有凭据认证 + 默认加密）  【平时就用这个】
#   "filer"  -> Filer 网页/HTTP（浏览文件、检查数据）
#   "master" -> Master 网页（集群状态、volume 信息）
#
# filer / master 没有登录，知道地址的人都能访问。
# 已实测：通过 Filer 上传的文件不会被加密，所以 filer 模式只看、不要上传。
# 用完请改回 "s3" 并重新部署。
EXPOSE = "s3"
# EXPOSE = "filer"
# EXPOSE = "master"

# 选 filer / master 前，必须手动改成 True，防止误把无登录页面部署到公网,选S3用就False
ALLOW_UNAUTHENTICATED_UI = False

# SeaweedFS 各组件的默认端口
S3_PORT = 8333
FILER_PORT = 8888
MASTER_PORT = 9333

PORT_MAP = {"s3": S3_PORT, "filer": FILER_PORT, "master": MASTER_PORT}
if EXPOSE not in PORT_MAP:
    raise ValueError(f"EXPOSE 只能是 {list(PORT_MAP)}，当前为 {EXPOSE!r}")
if EXPOSE != "s3" and not ALLOW_UNAUTHENTICATED_UI:
    raise ValueError(
        f"EXPOSE={EXPOSE!r} 会把没有登录的页面暴露到公网。"
        "确认要开启，请先把 ALLOW_UNAUTHENTICATED_UI 改成 True；平时请用 EXPOSE = 's3'。"
    )
WEB_PORT = PORT_MAP[EXPOSE]

# ---------- 启动时自动创建的 bucket（逗号分隔） ----------
# 桶名规则：3-63 位，只能用小写字母、数字、连字符
SEAWEED_BUCKETS = "assets,upload"

# 数据目录（挂载 Volume）。weed 的数据与元数据都放在 -dir 下面
DATA_DIR = "/data"
WEED_DIR = f"{DATA_DIR}/seaweed"

# 单个 volume 文件的大小上限（MB）。这不是单个文件的上限：
# 大文件会被切成多个小块，分散存进多个 volume。
VOLUME_SIZE_LIMIT_MB = 128

# 启动后是否做"加密自检"。True：不通过就拒绝启动（更安全）；
# False：只打印警告（若 head_object 不返回加密头导致误判，可临时关闭）
STRICT_ENCRYPTION_CHECK = True

MAX_CONTAINERS = 1          # 本地文件存储，必须单实例，避免多实例写冲突
MAX_CONCURRENT_INPUTS = 32
TIMEOUT_SECONDS = 3600
SCALEDOWN_WINDOW_SECONDS = 180
STARTUP_TIMEOUT_SECONDS = 300       # 容器启动（含建桶、自检）的时间上限
WEB_STARTUP_TIMEOUT_SECONDS = 120   # 等待对外端口可用的时间上限

CPU = 0.25
MEMORY_MB = 300             # 估计值，请对照 Modal 面板的实际占用调整

# Volume 自动提交间隔（秒）
VOLUME_COMMIT_INTERVAL_SECONDS = 30

# 退出时等待 weed 正常停止的秒数（Modal 在 SIGTERM 后给 30 秒，要留出提交 Volume 的时间）
EXIT_GRACE_SECONDS = 20

# Modal Secret 名称，里面需要三项：
#   SEAWEED_ACCESS_KEY   S3 Access Key
#   SEAWEED_SECRET_KEY   S3 Secret Key
#   SEAWEED_SSE_KEY      服务端加密主密钥（至少 32 个字符，建议 openssl rand -hex 32）mysse
#                        丢了就无法解密已有数据，请另外安全备份；
#                        必须从第一次启动起就设置，不要先裸跑再补。
SECRET_NAME = "seaweedfs-secret"
# ====================================================


# ====================================================
# 1. 持久化数据卷
# ====================================================
vol = modal.Volume.from_name(
    VOLUME_NAME,
    create_if_missing=True,
)

# ====================================================
# 2. 镜像：下载官方预编译二进制 + boto3（建桶和自检用）
# ====================================================
if BINARY_TAG == "latest":
    DOWNLOAD_URL = "https://github.com/seaweedfs/seaweedfs/releases/latest/download/linux_amd64.tar.gz"
else:
    DOWNLOAD_URL = (
        f"https://github.com/seaweedfs/seaweedfs/releases/download/{BINARY_TAG}/linux_amd64.tar.gz"
    )

image = (
    modal.Image.from_registry(BASE_IMAGE, add_python="3.12")
    .apt_install("curl", "ca-certificates", "tzdata")
    .run_commands(
        f"curl -fsSL {DOWNLOAD_URL} -o /tmp/weed.tar.gz",
        "tar -xzf /tmp/weed.tar.gz -C /usr/local/bin",
        "chmod +x /usr/local/bin/weed",
        "rm /tmp/weed.tar.gz",
        "weed version",          # 构建日志里会打印实际版本
    )
    .pip_install("boto3")
)

app = modal.App(
    name=APP_NAME,
    image=image,
)


# ====================================================
# 3. 辅助函数
# ====================================================
def wait_port(port: int, process: subprocess.Popen, timeout: float) -> bool:
    """等待端口可连接；weed 进程提前退出则抛错。"""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"weed 进程异常退出，退出代码：{code}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def parse_buckets(raw: str) -> list:
    """解析并校验桶名。"""
    names = [b.strip() for b in raw.split(",") if b.strip()]
    if not names:
        raise ValueError("SEAWEED_BUCKETS 不能为空")
    for name in names:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", name):
            raise ValueError(f"桶名不合法：{name!r}（3-63 位，仅小写字母/数字/连字符）")
    return names


def weed_version() -> str:
    """读取实际安装的 weed 版本，用于日志。"""
    try:
        result = subprocess.run(["weed", "version"], capture_output=True, text=True, timeout=10)
        lines = (result.stdout or result.stderr).strip().splitlines()
        return lines[0] if lines else "未知"
    except Exception:
        return "未知"


def make_s3_client(access_key: str, secret_key: str):
    """连接容器内的 S3 网关（走 127.0.0.1，不经过公网）。"""
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=f"http://127.0.0.1:{S3_PORT}",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 1},
        ),
    )


def setup_buckets_with_default_encryption(s3, buckets: list, process: subprocess.Popen):
    """创建桶，并给每个桶设置"默认加密 AES256（SSE-S3）"。

    默认加密只对设置之后的新上传生效，不会回头加密旧文件，
    所以必须在对外服务、任何数据写入之前完成。
    """
    from botocore.exceptions import ClientError

    encryption_rule = {
        "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
    }

    for name in buckets:
        last_error = None
        for _ in range(30):   # S3 网关刚启动时可能还没就绪，重试
            if process.poll() is not None:
                raise RuntimeError("weed 进程在建桶期间退出")
            try:
                try:
                    s3.create_bucket(Bucket=name)
                    print(f"bucket 已创建：{name}", flush=True)
                except ClientError as error:
                    code = error.response.get("Error", {}).get("Code", "")
                    if code in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                        print(f"bucket 已存在：{name}", flush=True)
                    else:
                        raise
                # 每次启动都重新设置，幂等
                s3.put_bucket_encryption(
                    Bucket=name,
                    ServerSideEncryptionConfiguration=encryption_rule,
                )
                print(f"bucket 默认加密已设置（AES256）：{name}", flush=True)
                last_error = None
                break
            except Exception as error:
                last_error = error
                time.sleep(2)
        if last_error is not None:
            raise RuntimeError(f"bucket {name} 初始化失败：{last_error}")


def verify_encryption(s3, bucket: str) -> bool:
    """加密自检：上传不带加密头的对象，看服务端是否仍标记为 AES256。

    这只证明"默认加密被应用了"；Volume 里有没有明文要用 T2 实测。
    """
    key = ".encryption-selftest"
    s3.put_object(Bucket=bucket, Key=key, Body=b"SELFTEST-PLAINTEXT-MARKER-12345")
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
        return head.get("ServerSideEncryption") == "AES256"
    finally:
        try:
            s3.delete_object(Bucket=bucket, Key=key)
        except Exception as error:
            print(f"自检对象删除失败（可手动删除 {bucket}/{key}）：{error}", flush=True)


# ====================================================
# 4. 服务类：enter 启动 weed，web_server 暴露端口，exit 优雅退出
# ====================================================
@app.cls(
    max_containers=MAX_CONTAINERS,
    cpu=CPU,
    memory=MEMORY_MB,
    volumes={DATA_DIR: vol},
    timeout=TIMEOUT_SECONDS,
    startup_timeout=STARTUP_TIMEOUT_SECONDS,
    scaledown_window=SCALEDOWN_WINDOW_SECONDS,
    secrets=[
        modal.Secret.from_name(SECRET_NAME),
    ],
)
@modal.concurrent(
    max_inputs=MAX_CONCURRENT_INPUTS,
)
class SeaweedFS:

    @modal.enter()
    def start(self):
        """容器启动：检查 Secret -> 启动 weed -> 建桶并开启默认加密 -> 自检。"""
        print("======================================", flush=True)
        print(f"正在启动 SeaweedFS（SSE-S3 加密）：{weed_version()}", flush=True)
        print("======================================", flush=True)

        self.process = None
        self.stop_event = threading.Event()

        # ---------- 读取并检查 Secret ----------
        access_key = os.environ.get("SEAWEED_ACCESS_KEY", "").strip()
        secret_key = os.environ.get("SEAWEED_SECRET_KEY", "").strip()
        sse_key = os.environ.get("SEAWEED_SSE_KEY", "").strip()

        # 没有 S3 凭据，SeaweedFS 可能允许匿名访问，所以强制要求
        if not access_key or not secret_key:
            raise ValueError(
                "SEAWEED_ACCESS_KEY / SEAWEED_SECRET_KEY 未设置，请在 Modal Secret 中配置。"
            )
        # 没有主密钥就不能加密，宁可不启动，也不让数据明文落盘
        if len(sse_key) < 32:
            raise ValueError(
                "SEAWEED_SSE_KEY 未设置或少于 32 个字符。"
                "请用 `openssl rand -hex 32` 生成，写入 Modal Secret，并另外安全备份。"
            )

        buckets = parse_buckets(SEAWEED_BUCKETS)
        os.makedirs(WEED_DIR, exist_ok=True)

        # ---------- 配置 weed 进程的环境变量 ----------
        env = os.environ.copy()
        env["TZ"] = os.environ.get("TZ", "Asia/Shanghai")

        # S3 管理员凭据
        env["AWS_ACCESS_KEY_ID"] = access_key
        env["AWS_SECRET_ACCESS_KEY"] = secret_key

        # SSE-S3 主密钥：只设置 KEY，不要同时设置 KEK（两者同时存在网关会拒绝启动）。
        # 它只存在于环境变量里，不写入 Volume。
        env["WEED_S3_SSE_KEY"] = sse_key
        env.pop("WEED_S3_SSE_KEK", None)

        # 其余 SEAWEED_* 变量不传给 weed 进程
        for name in ("SEAWEED_ACCESS_KEY", "SEAWEED_SECRET_KEY", "SEAWEED_SSE_KEY"):
            env.pop(name, None)

        # 日志里只打印长度，绝不打印密钥内容
        print(f"Access Key 长度：{len(access_key)}，Secret Key 长度：{len(secret_key)}", flush=True)
        print(f"SSE 主密钥长度：{len(sse_key)}（来自 Secret，不落盘）", flush=True)
        print(f"BUCKETS：{buckets}", flush=True)
        print(f"数据目录：{WEED_DIR}", flush=True)
        print(f"对外暴露：{EXPOSE}（端口 {WEB_PORT}）", flush=True)
        if EXPOSE != "s3":
            print("警告：当前对外暴露的是无登录页面，只用来查看，用完请改回 EXPOSE = 's3'。", flush=True)
        print(f"CPU：{CPU} / 内存：{MEMORY_MB} MB", flush=True)

        # ---------- 启动 weed server ----------
        # 不开 -s3.encryptVolumeData：有 issue 显示它开启时桶默认加密不会生效，
        # 这里只用 SSE-S3。
        cmd = [
            "weed", "server",
            f"-dir={WEED_DIR}",
            "-ip.bind=0.0.0.0",
            f"-master.volumeSizeLimitMB={VOLUME_SIZE_LIMIT_MB}",
            "-volume.max=0",        # 0 = 按剩余磁盘自动决定槽位数
            "-filer",
            "-s3",
        ]
        self.process = subprocess.Popen(cmd, env=env, cwd=DATA_DIR)
        print(f"weed 进程已启动，PID：{self.process.pid}", flush=True)

        # ---------- 后台定期提交 Volume ----------
        threading.Thread(target=self._commit_loop, daemon=True).start()

        # ---------- 等待 S3 端口就绪 ----------
        if not wait_port(S3_PORT, self.process, STARTUP_TIMEOUT_SECONDS):
            self._stop_weed()
            raise RuntimeError(f"S3 启动超时（端口 {S3_PORT}），请检查 Modal 容器日志")
        print(f"S3 端口已就绪：{S3_PORT}", flush=True)

        # ---------- 建桶 + 默认加密 + 自检 ----------
        s3 = make_s3_client(access_key, secret_key)
        try:
            setup_buckets_with_default_encryption(s3, buckets, self.process)

            if verify_encryption(s3, buckets[0]):
                print("加密自检通过：未带加密头的上传被标记为 AES256", flush=True)
            else:
                message = (
                    "加密自检未通过：未带加密头的上传没有被标记为 AES256。"
                    "可能是 SSE 密钥未生效、版本差异，或 head_object 不返回该头。"
                )
                if STRICT_ENCRYPTION_CHECK:
                    raise RuntimeError(message + "已拒绝对外服务。")
                print("警告：" + message, flush=True)
        except Exception:
            self._stop_weed()
            raise

        print("SeaweedFS 初始化完成", flush=True)

    @modal.web_server(WEB_PORT, startup_timeout=WEB_STARTUP_TIMEOUT_SECONDS)
    def serve(self):
        """把容器内的端口暴露到公网。weed 已在 enter 里启动，这里什么都不用做。"""
        pass

    @modal.exit()
    def stop(self):
        """容器关闭：先让 weed 正常退出（刷新元数据），再提交 Volume。"""
        print("收到关闭信号，正在停止 weed...", flush=True)
        self._stop_weed()
        try:
            vol.commit()
            print("Volume 已提交", flush=True)
        except Exception as error:
            print(f"退出时 Volume 提交失败：{error}", flush=True)

    # ---------- 内部方法 ----------
    def _commit_loop(self):
        """后台线程：定期提交 Volume，直到收到停止事件。"""
        while not self.stop_event.wait(VOLUME_COMMIT_INTERVAL_SECONDS):
            try:
                vol.commit()
            except Exception as error:
                print(f"Volume 提交失败：{error}", flush=True)

    def _stop_weed(self):
        """给 weed 发 SIGTERM，等待它退出；超时才强杀。"""
        self.stop_event.set()
        process = getattr(self, "process", None)
        if process is None or process.poll() is not None:
            return
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=EXIT_GRACE_SECONDS)
            print("weed 已正常退出", flush=True)
        except subprocess.TimeoutExpired:
            print("weed 未在限定时间内退出，强制结束", flush=True)
            process.kill()
            process.wait()


# =============================================================================
