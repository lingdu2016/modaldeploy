import os
import shutil
import socket
import subprocess
import time

import modal

# ====================== 配置区（所有可调参数都在这里） ======================
APP_NAME = "ente-web"

# 官方预构建镜像（每周更新）。想固定版本，把 latest 换成具体标签
WEB_IMAGE = "ghcr.io/ente/web:latest"

# 你的 museum 地址（官方运行时变量 ENTE_API_ORIGIN，不带结尾斜杠）
ENTE_API_ORIGIN = "https://lingdu2016-19766--ente-ui.us-east.modal.run"

# Photos 在镜像内的端口（官方）
WEB_PORT = 3000

MAX_CONTAINERS = 1
MAX_CONCURRENT_INPUTS = 50
SCALEDOWN_WINDOW_SECONDS = 300
WEB_STARTUP_TIMEOUT_SECONDS = 120

CPU = 0.25
MEMORY_MB = 256
# ====================================================


image = (
    modal.Image.from_registry(WEB_IMAGE, add_python="3.12")
    .entrypoint([])
)

app = modal.App(
    name=APP_NAME,
    image=image,
)


@app.function(
    max_containers=MAX_CONTAINERS,
    cpu=CPU,
    memory=MEMORY_MB,
    scaledown_window=SCALEDOWN_WINDOW_SECONDS,
)
@modal.concurrent(
    max_inputs=MAX_CONCURRENT_INPUTS,
)
@modal.web_server(
    WEB_PORT,
    startup_timeout=WEB_STARTUP_TIMEOUT_SECONDS,
)
def ui():
    """启动 Ente Web（Photos）。"""
    origin = ENTE_API_ORIGIN.strip().rstrip("/")
    if not origin.startswith(("http://", "https://")):
        raise ValueError("ENTE_API_ORIGIN 必须以 http:// 或 https:// 开头")

    env = os.environ.copy()
    env["ENTE_API_ORIGIN"] = origin

    print(f"museum 地址：{origin}", flush=True)
    print(f"对外端口：{WEB_PORT}，CPU：{CPU}，内存：{MEMORY_MB} MB", flush=True)

    # 官方镜像基于 nginx：启动脚本会在 nginx 启动前注入 ENTE_API_ORIGIN
    if os.path.exists("/docker-entrypoint.sh"):
        cmd = ["/docker-entrypoint.sh", "nginx", "-g", "daemon off;"]
    elif shutil.which("nginx"):
        cmd = ["nginx", "-g", "daemon off;"]
    else:
        print("未找到 /docker-entrypoint.sh 或 nginx，镜像结构与预期不同：", flush=True)
        for path in ("/", "/docker-entrypoint.d", "/usr/share/nginx/html"):
            if os.path.isdir(path):
                print(f"{path}: {sorted(os.listdir(path))[:50]}", flush=True)
        raise RuntimeError("无法确定 web 镜像的启动方式，请把上方日志发出来")

    print(f"启动命令：{' '.join(cmd)}", flush=True)
    process = subprocess.Popen(cmd, env=env)
    print(f"进程已启动，PID：{process.pid}", flush=True)

    start_time = time.monotonic()
    while time.monotonic() - start_time < WEB_STARTUP_TIMEOUT_SECONDS:
        return_code = process.poll()
        if return_code is not None:
            raise RuntimeError(f"web 启动失败，退出代码：{return_code}")
        try:
            with socket.create_connection(("127.0.0.1", WEB_PORT), timeout=1):
                print(f"web 已就绪，监听端口：{WEB_PORT}", flush=True)
                return
        except OSError:
            time.sleep(0.5)

    raise RuntimeError("web 启动超时，请检查 Modal 容器日志")
