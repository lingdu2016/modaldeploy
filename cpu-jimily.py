import os
import time
import socket
import subprocess
import modal

# ====================== 配置区（所有可调参数都在这里） ======================

APP_NAME = "jimily"
VOLUME_NAME = "jimily-data"

# Jimily 官方镜像
IMAGE = "dingdangdog/jimily:5.1.6"

# ---------- 服务配置 ----------
WEB_PORT = 9090
DATA_DIR = "/app/data"
WORK_DIR = "/app"

# ---------- Modal 资源配置 ----------
MAX_CONTAINERS = 1
MAX_CONCURRENT_INPUTS = 8

CPU = 0.25
MEMORY_MB = 512

TIMEOUT_SECONDS = 3600
SCALEDOWN_WINDOW_SECONDS = 100
WEB_STARTUP_TIMEOUT_SECONDS = 120

# ---------- Jimily 配置 ----------
# 非敏感配置直接写在代码里
NUXT_ENV = "production"          # 正式环境用 production，测试可改成 development
TIMEZONE = "Asia/Shanghai"

# ====================================================


# ====================== 创建 Modal 资源 ======================

# 持久化 Volume（对应原来的 ./data → /app/data）
# 主要存上传文件、缓存、应用本地状态等（业务数据在外部数据库）
vol = modal.Volume.from_name(
    VOLUME_NAME,
    create_if_missing=True
)

# 使用 Jimily 官方镜像，并安装 Python（供 Modal Function 使用）
image = modal.Image.from_registry(
    IMAGE,
    setup_dockerfile_commands=[
        "RUN apk add --no-cache python3 py3-pip || (apt-get update && apt-get install -y python3 python3-pip) || true",
        "RUN ln -sf /usr/bin/python3 /usr/bin/python || true",
        "RUN ln -sf /usr/bin/pip3 /usr/bin/pip || true",
    ],
)

# 关键修复：覆盖镜像原来的 ENTRYPOINT
# 避免 Modal 传参导致启动脚本报错
image = image.entrypoint([
    "/bin/sh",
    "-c",
    'exec "$@"',
    "--",
])

# 创建 Modal App
app = modal.App(
    name=APP_NAME,
    image=image
)

# ====================================================


# ====================== 启动 Jimily 服务 ======================

@app.function(
    cpu=CPU,
    memory=MEMORY_MB,
    timeout=TIMEOUT_SECONDS,
    scaledown_window=SCALEDOWN_WINDOW_SECONDS,
    max_containers=MAX_CONTAINERS,
    volumes={
        DATA_DIR: vol
    },
    secrets=[
        # 只放敏感变量，变量名保持不变
        modal.Secret.from_name("jimily-secret")   # 需要包含：DATABASE_URL、NUXT_AUTH_SECRET
    ]
)
@modal.concurrent(
    max_inputs=MAX_CONCURRENT_INPUTS
)
@modal.web_server(
    WEB_PORT,
    startup_timeout=WEB_STARTUP_TIMEOUT_SECONDS
)
def ui():

    # ---------- 准备数据目录 ----------
    os.makedirs(DATA_DIR, exist_ok=True)

    # ---------- 配置环境变量 ----------
    env = os.environ.copy()
    env["TZ"] = TIMEZONE
    env["NUXT_ENV"] = NUXT_ENV          # 从代码读取，不放 Secret

    # DATABASE_URL 和 NUXT_AUTH_SECRET 会自动从 Secret 注入

    # ---------- 启动 Jimily ----------
    # 官方镜像入口脚本
    command = [
        "/app/entrypoint.sh"
    ]

    print("正在启动 Jimily...")
    print(f"启动目录：{WORK_DIR}")
    print(f"数据目录：{DATA_DIR}")
    print(f"监听端口：{WEB_PORT}")
    print(f"NUXT_ENV: {env.get('NUXT_ENV')}")
    print(f"DATABASE_URL 是否存在: {'DATABASE_URL' in env}")
    print(f"NUXT_AUTH_SECRET 是否存在: {'NUXT_AUTH_SECRET' in env}")

    process = subprocess.Popen(
        command,
        cwd=WORK_DIR,
        env=env
    )

    print(f"Jimily 进程 PID: {process.pid}")

    # ---------- 等待服务端口启动 ----------
    start_time = time.monotonic()

    while time.monotonic() - start_time < WEB_STARTUP_TIMEOUT_SECONDS:

        # 检查进程是否意外退出
        exit_code = process.poll()
        if exit_code is not None:
            raise RuntimeError(
                f"Jimily 启动失败，退出代码：{exit_code}"
            )

        # 检查服务端口是否开始监听
        try:
            with socket.create_connection(
                ("127.0.0.1", WEB_PORT),
                timeout=1
            ):
                print(f"Jimily 已成功启动，监听端口：{WEB_PORT}")
                break
        except OSError:
            time.sleep(0.5)

    else:
        raise RuntimeError(
            "Jimily 启动超时，请检查 Modal 容器日志"
        )

# ====================================================
