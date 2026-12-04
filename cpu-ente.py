import os
import socket
import subprocess
import time
from urllib.parse import parse_qs, unquote, urlparse

import modal

# ====================== 配置区（所有可调参数都在这里） ======================
APP_NAME = "ente"
SECRET_NAME = "enre-secret"

# 编译用的 Go 镜像（GOTOOLCHAIN=auto 会按项目要求自动下载匹配的 Go 版本）
GO_IMAGE = "golang:1.24-bookworm"

# 源码仓库与版本：想固定版本，把 ENTE_REF 改成具体 tag 或 commit
ENTE_REPO = "https://github.com/ente/ente.git"
ENTE_REF = "main"

MUSEUM_PORT = 8080
SRC_DIR = "/opt/ente"
SERVER_DIR = f"{SRC_DIR}/server"

# museum 有启动迁移和定时任务，保持单实例
MAX_CONTAINERS = 1
MAX_CONCURRENT_INPUTS = 32
TIMEOUT_SECONDS = 3600
SCALEDOWN_WINDOW_SECONDS = 300
WEB_STARTUP_TIMEOUT_SECONDS = 300   # 首次启动要跑数据库迁移，给足时间

CPU = 0.5
MEMORY_MB = 512

# ---------- 数据库（Neon） ----------
# Neon 的连接池地址（主机名含 -pooler）可能影响迁移，True = 自动改成直连地址
USE_DIRECT_NEON_HOST = True

# ---------- 对象存储（你的 S2） ----------
# 端点写法：museum 对带不带 https:// 的要求我没法确认，出问题就切换这个值
#   "keep"  -> 原样使用 Secret 里写的值
#   "https" -> 没有协议头时自动补 https://
#   "bare"  -> 去掉协议头（只保留 主机名）
S3_ENDPOINT_FORMAT = "keep"

# 是否把另外两个桶（第二份热存储、冷存储）也指向同一个 S2。
# True  = 与官方示例一致，每个文件在 S2 存 3 份（占 3 倍空间）
# False = 只配主桶，省空间，但我没验证只配一个桶时 museum 能否正常工作
FILL_SECONDARY_BUCKETS = True

# 默认值：Secret 里没写才生效
DEFAULT_ENV = {
    "ENTE_S3_ARE_LOCAL_BUCKETS": "false",      # 外部 HTTPS 存储必须为 false
    "ENTE_S3_USE_PATH_STYLE_URLS": "true",     # S2 / MinIO 类服务需要路径风格
    "ENTE_S3_B2_EU_CEN_REGION": "us-east-1",   # 与你 rclone 里验证过的区域一致
    "ENTE_S3_B2_EU_CEN_BUCKET": "b2-eu-cen",
    "TZ": "Asia/Shanghai",
}

# 另外两个桶：{桶名: 环境变量前缀}
SECONDARY_BUCKETS = {
    "wasabi-eu-central-2-v3": "ENTE_S3_WASABI_EU_CENTRAL_2_V3",
    "scw-eu-fr-v3": "ENTE_S3_SCW_EU_FR_V3",
}

# Secret 里必须存在的变量（缺了直接报错，方便排查）
REQUIRED_ENV = [
    "DATABASE_URL",
    "ENTE_KEY_ENCRYPTION",
    "ENTE_KEY_HASH",
    "ENTE_JWT_SECRET",
    "ENTE_S3_B2_EU_CEN_KEY",
    "ENTE_S3_B2_EU_CEN_SECRET",
    "ENTE_S3_B2_EU_CEN_ENDPOINT",
]
# ====================================================


# ====================================================
# 1. 镜像：Debian + Go，构建期从源码编译 museum
# ====================================================
# museum 依赖 libsodium（cgo）；编译结果写进镜像层，冷启动不用重新编译
image = (
    modal.Image.from_registry(GO_IMAGE, add_python="3.12")
    .env({"GOTOOLCHAIN": "auto", "CGO_ENABLED": "1"})
    .apt_install("git", "gcc", "pkg-config", "libsodium-dev", "ca-certificates")
    .run_commands(
        f"git clone {ENTE_REPO} {SRC_DIR}",
        f"cd {SRC_DIR} && git checkout {ENTE_REF}",
        f"cd {SERVER_DIR} && go build -o /usr/local/bin/museum cmd/museum/main.go",
    )
)

app = modal.App(
    name=APP_NAME,
    image=image,
)


# ====================================================
# 2. 辅助：拆分 DATABASE_URL、整理端点、合并环境变量
# ====================================================
def apply_database_url(env):
    """把 DATABASE_URL 拆成 museum 认识的 ENTE_DB_* 变量。"""
    parsed = urlparse(env["DATABASE_URL"].strip())
    if parsed.scheme not in ("postgres", "postgresql"):
        raise ValueError("DATABASE_URL 必须以 postgresql:// 或 postgres:// 开头")

    host = parsed.hostname or ""
    if USE_DIRECT_NEON_HOST and "-pooler" in host:
        host = host.replace("-pooler", "", 1)
        print("检测到 Neon 连接池地址，已自动改为直连地址", flush=True)

    user = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    dbname = (parsed.path or "").lstrip("/")
    if not (host and user and password and dbname):
        raise ValueError("DATABASE_URL 缺少主机、用户、密码或库名，请检查格式")

    query = parse_qs(parsed.query)
    sslmode = (query.get("sslmode") or ["require"])[0]

    env["ENTE_DB_HOST"] = host
    env["ENTE_DB_PORT"] = str(parsed.port or 5432)
    env["ENTE_DB_NAME"] = dbname
    env["ENTE_DB_USER"] = user
    env["ENTE_DB_PASSWORD"] = password
    env["ENTE_DB_SSLMODE"] = sslmode
    
    # Neon 的 SNI 兼容：lib/pq 不发送 SNI，需要手动传实例 ID
    if host.endswith(".neon.tech"):
        endpoint_id = host.split(".")[0].replace("-pooler", "")
        env.setdefault("ENTE_DB_EXTRA", f"options=endpoint={endpoint_id}")
        print(f"已为 Neon 添加实例参数：{endpoint_id}", flush=True)



def format_endpoint(endpoint):
    """按 S3_ENDPOINT_FORMAT 整理端点写法。"""
    endpoint = endpoint.strip().rstrip("/")
    has_scheme = endpoint.startswith(("http://", "https://"))
    if S3_ENDPOINT_FORMAT == "https" and not has_scheme:
        return "https://" + endpoint
    if S3_ENDPOINT_FORMAT == "bare" and has_scheme:
        return endpoint.split("://", 1)[1]
    return endpoint


def build_env():
    """合并 Secret 与默认值，检查必填项，并生成最终的环境变量。"""
    missing = [k for k in REQUIRED_ENV if not os.environ.get(k, "").strip()]
    if missing:
        raise ValueError("Modal Secret 缺少以下环境变量：" + ", ".join(missing))

    env = os.environ.copy()
    for key, value in DEFAULT_ENV.items():
        env.setdefault(key, value)

    apply_database_url(env)
    # museum 不需要这个变量，移除以免它出现在子进程里
    env.pop("DATABASE_URL", None)

    env["ENTE_S3_B2_EU_CEN_ENDPOINT"] = format_endpoint(env["ENTE_S3_B2_EU_CEN_ENDPOINT"])

    if FILL_SECONDARY_BUCKETS:
        for bucket_name, prefix in SECONDARY_BUCKETS.items():
            for field in ("KEY", "SECRET", "ENDPOINT", "REGION"):
                env.setdefault(f"{prefix}_{field}", env[f"ENTE_S3_B2_EU_CEN_{field}"])
            env.setdefault(f"{prefix}_BUCKET", bucket_name)
        env.setdefault("ENTE_S3_WASABI_EU_CENTRAL_2_V3_COMPLIANCE", "false")
    return env


# ====================================================
# 3. 启动 museum
# ====================================================
@app.function(
    max_containers=MAX_CONTAINERS,
    cpu=CPU,
    memory=MEMORY_MB,
    timeout=TIMEOUT_SECONDS,
    scaledown_window=SCALEDOWN_WINDOW_SECONDS,
    secrets=[
        modal.Secret.from_name(SECRET_NAME),
    ],
)
@modal.concurrent(
    max_inputs=MAX_CONCURRENT_INPUTS,
)
@modal.web_server(
    MUSEUM_PORT,
    startup_timeout=WEB_STARTUP_TIMEOUT_SECONDS,
)
def ui():
    """启动 Ente 服务端（museum）。"""
    print("======================================", flush=True)
    print("正在启动 Ente museum...", flush=True)
    print("======================================", flush=True)

    env = build_env()

    # 只打印非敏感信息
    print(f"数据库：{env['ENTE_DB_HOST']}:{env['ENTE_DB_PORT']} / {env['ENTE_DB_NAME']}"
          f"（用户 {env['ENTE_DB_USER']}，sslmode={env['ENTE_DB_SSLMODE']}）", flush=True)
    print(f"S3 端点：{env['ENTE_S3_B2_EU_CEN_ENDPOINT']}（区域 {env['ENTE_S3_B2_EU_CEN_REGION']}）", flush=True)
    print(f"主桶：{env['ENTE_S3_B2_EU_CEN_BUCKET']}，副桶自动补全：{FILL_SECONDARY_BUCKETS}", flush=True)
    print(f"对外端口：{MUSEUM_PORT}，CPU：{CPU}，内存：{MEMORY_MB} MB", flush=True)

    # 必须在源码的 server 目录运行，才能找到迁移文件、模板和默认配置
    process = subprocess.Popen(["museum"], env=env, cwd=SERVER_DIR)
    print(f"进程已启动，PID：{process.pid}", flush=True)

    start_time = time.monotonic()
    while time.monotonic() - start_time < WEB_STARTUP_TIMEOUT_SECONDS:
        return_code = process.poll()
        if return_code is not None:
            raise RuntimeError(f"museum 启动失败，退出代码：{return_code}，请查看上方日志")

        try:
            with socket.create_connection(("127.0.0.1", MUSEUM_PORT), timeout=1):
                print(f"museum 已就绪，监听端口：{MUSEUM_PORT}", flush=True)
                return
        except OSError:
            time.sleep(0.5)

    raise RuntimeError("museum 启动超时，请检查 Modal 容器日志")
