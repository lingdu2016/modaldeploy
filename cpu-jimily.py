# 修复 Jimily 在 Modal 中启动入口识别：优先使用 /app/server/index.mjs 启动 Nitro/Nuxt 服务端
import json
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

# ---------- Modal 资源配置 ----------
MAX_CONTAINERS = 1
MAX_CONCURRENT_INPUTS = 8

CPU = 0.25          # Jimily 比 Slash 稍重一点，建议至少 0.25
MEMORY_MB = 512     # 建议 512MB 起步

TIMEOUT_SECONDS = 3600
SCALEDOWN_WINDOW_SECONDS = 100
WEB_STARTUP_TIMEOUT_SECONDS = 120

# ---------- Jimily 配置 ----------
# 这些会从 Secret 里读取，这里只是注释说明
# DATABASE_URL
# NUXT_AUTH_SECRET
# NUXT_ENV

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

# 关键修复：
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


def resolve_startup_command(work_dir: str, port: int) -> list[str]:
    """根据 /app 目录实际结构（data、nitro.json、prisma、public、server）解析启动命令。"""
    entrypoint_path = os.path.join(work_dir, "entrypoint.sh")
    if os.path.isfile(entrypoint_path):
        return [entrypoint_path]

    # 当前容器 /app 下直接包含 server 目录，优先检查 /app/server/index.mjs
    server_entry = os.path.join(work_dir, "server", "index.mjs")
    if os.path.isfile(server_entry):
        return ["node", server_entry]

    # 兼容部分打包目录把输出放在 .output/server/index.mjs
    nuxt_output_entry = os.path.join(work_dir, ".output", "server", "index.mjs")
    if os.path.isfile(nuxt_output_entry):
        return ["node", nuxt_output_entry]

    # 兼容存在 package.json 且定义了 start 脚本的情况
    pkg_path = os.path.join(work_dir, "package.json")
    if os.path.isfile(pkg_path):
        try:
            with open(pkg_path, "r", encoding="utf-8") as f:
                pkg = json.load(f)
            scripts = pkg.get("scripts") or {}
            if "start" in scripts:
                return ["npm", "run", "start", "--", "--port", str(port)]
        except Exception as exc:
            print(f"读取 package.json 失败：{exc}")

    # 兜底打印 /app 及 /app/server 内容，便于进一步定位入口文件名
    try:
        print(f"{work_dir} 目录条目：{sorted(os.listdir(work_dir))}")
        server_dir = os.path.join(work_dir, "server")
        if os.path.isdir(server_dir):
            print(f"{server_dir} 目录条目：{sorted(os.listdir(server_dir))}")
    except OSError as exc:
        print(f"读取目录失败：{exc}")

    raise FileNotFoundError(
        f"未找到 {server_entry}，请根据上方打印的目录条目确认服务端入口文件名。"
    )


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
        modal.Secret.from_name("jimily-secret")   # 变量名保持原样：DATABASE_URL / NUXT_AUTH_SECRET / NUXT_ENV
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
    env.setdefault("HOST", "0.0.0.0")
    env.setdefault("NITRO_HOST", "0.0.0.0")
    env.setdefault("PORT", str(WEB_PORT))
    env.setdefault("NITRO_PORT", str(WEB_PORT))
    # DATABASE_URL、NUXT_AUTH_SECRET、NUXT_ENV 会自动从 Secret 注入到环境变量

    # ---------- 启动 Jimily ----------
    command = resolve_startup_command(WORK_DIR, WEB_PORT)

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
                print(
                    f"Jimily 已成功启动，监听端口：{WEB_PORT}"
                )
                break

        except OSError:
            time.sleep(0.5)

    else:
        raise RuntimeError(
            "Jimily 启动超时，请检查 Modal 容器日志"
        )

# ====================================================
