# 在代码中直接指定 NUXT_ENV 为 production，固定 /app/server/index.mjs 启动 Jimily 并清理子进程
import os
import socket
import subprocess
import time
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
SERVER_ENTRY = "/app/server/index.mjs"

# ---------- Modal 资源配置 ----------
MAX_CONTAINERS = 1
MAX_CONCURRENT_INPUTS = 8

CPU = 0.25          # Jimily 比 Slash 稍重一点，建议至少 0.25
MEMORY_MB = 128     # 建议 512MB 起步

TIMEOUT_SECONDS = 3600
SCALEDOWN_WINDOW_SECONDS = 100
WEB_STARTUP_TIMEOUT_SECONDS = 150

# ---------- Jimily 配置 ----------
# 非敏感环境变量直接在代码中指定生产环境
NUXT_ENV = "production"

# 这些敏感变量从 jimily-secret 里读取：
# DATABASE_URL
# NUXT_AUTH_SECRET

TIMEZONE = "Asia/Shanghai"

# ====================================================


# ====================== 创建 Modal 资源 ======================

# 持久化 Volume（对应原来的 ./data）
vol = modal.Volume.from_name(
    VOLUME_NAME,
    create_if_missing=True
)

# 使用 Jimily 官方镜像，并安装 Python（供 Modal Function 使用）
image = modal.Image.from_registry(
    IMAGE,
    setup_dockerfile_commands=[
        "RUN apk add --no-cache python3 py3-pip || apt-get update && apt-get install -y python3 python3-pip || true",
        "RUN ln -sf /usr/bin/python3 /usr/bin/python || true",
        "RUN ln -sf /usr/bin/pip3 /usr/bin/pip || true",
    ],
)

# 覆盖镜像原来的 ENTRYPOINT，避免 Modal 传参导致入口脚本错误接收参数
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


def wait_for_port(host: str, port: int, timeout_seconds: int, process: subprocess.Popen) -> None:
    """等待服务端口就绪；若子进程提前退出则立即抛出异常。"""
    start_time = time.monotonic()

    while time.monotonic() - start_time < timeout_seconds:
        exit_code = process.poll()
        if exit_code is not None:
            raise RuntimeError(f"Jimily 启动失败，退出代码：{exit_code}")

        try:
            with socket.create_connection((host, port), timeout=1):
                print(f"Jimily 已成功启动，监听端口：{port}")
                return
        except OSError:
            time.sleep(0.5)

    raise RuntimeError("Jimily 启动超时，请检查 Modal 容器日志")


def stop_process(process: subprocess.Popen) -> None:
    """安全终止子进程，避免退出时残留进程。"""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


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
        modal.Secret.from_name("jimily-secret")   # 包含：DATABASE_URL、NUXT_AUTH_SECRET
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

    if not os.path.isfile(SERVER_ENTRY):
        raise FileNotFoundError(f"未找到服务端入口文件：{SERVER_ENTRY}")

    # ---------- 配置环境变量 ----------
    env = os.environ.copy()
    env["TZ"] = TIMEZONE
    env["NUXT_ENV"] = NUXT_ENV
    env.setdefault("HOST", "0.0.0.0")
    env.setdefault("NITRO_HOST", "0.0.0.0")
    env.setdefault("PORT", str(WEB_PORT))
    env.setdefault("NITRO_PORT", str(WEB_PORT))

    command = ["node", SERVER_ENTRY]

    print("正在启动 Jimily...")
    print(f"启动命令：{command}")
    print(f"启动目录：{WORK_DIR}")
    print(f"数据目录：{DATA_DIR}")
    print(f"监听端口：{WEB_PORT}")
    print(f"DATABASE_URL 是否存在: {'DATABASE_URL' in env}")
    print(f"NUXT_AUTH_SECRET 是否存在: {'NUXT_AUTH_SECRET' in env}")
    print(f"NUXT_ENV: {env.get('NUXT_ENV', '未设置')}")

    process = subprocess.Popen(
        command,
        cwd=WORK_DIR,
        env=env
    )
    print(f"Jimily 进程 PID: {process.pid}")

    try:
        wait_for_port("127.0.0.1", WEB_PORT, WEB_STARTUP_TIMEOUT_SECONDS, process)
    except Exception:
        stop_process(process)
        raise

# ====================================================
