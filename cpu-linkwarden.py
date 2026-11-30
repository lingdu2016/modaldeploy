# Linkwarden on Modal 单容器部署脚本，内嵌 PostgreSQL（可选 Meilisearch）并定期备份到 Modal Volume
import glob
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from urllib.parse import quote

import modal

# =============================================================================
# Linkwarden on Modal —— 单容器版（Linkwarden + 内嵌 Postgres，可选 Meilisearch）
#
# 为什么放进一个容器：你的 docker-compose 有三个服务，但 Modal 一个函数只有一个容器，
# 没有 compose 那样的内部网络。所以把进程放进同一个容器，用 127.0.0.1 互相连接，
# 只对外暴露 Linkwarden 的 3000 端口。
#
# 环境变量其实很少：
#   官方文档说明 .env.sample 里的变量几乎都是可选的（SSO、AI、SMTP、代理等都有默认值）。
#   本脚本里 Secret 只必须设置一个：NEXTAUTH_SECRET。
#   数据库连接串（DATABASE_URL）和 Postgres 密码由脚本自己生成，不用你管。
#
# 数据怎么保存：
#   - Postgres 数据目录放在容器本地磁盘，不放在 Modal Volume 上
#     （Volume 是定期提交的快照，数据库文件可能在提交时写到一半）。
#   - 改为定期用 pg_dump 导出完整备份到 Volume，启动时 pg_restore 恢复；
#     关闭时还会再做一次最终备份。
#   - 只有数据库有变化才会生成新备份；保留最近几份，外加每小时一份的历史。
#   - Linkwarden 的归档文件（截图、PDF、网页副本）存到 Volume，也可改存 S3。
#
# 【我没能核实、需要你部署后确认的事项】
#   A) 官方镜像是否基于 Debian（我要用 apt 安装 Postgres），应用目录是否在 /data。
#      官方 Dockerfile 我没能抓取到，/data 是从旧版日志推断的。
#   B) 迁移命令和启动命令（MIGRATE_CMD / START_CMD）已根据日志里的 package.json 调整为
#      ["yarn", "prisma:deploy"] 与 ["yarn", "concurrently:start"]，部署后请结合实际运行情况确认。
#   C) 官方镜像在 Modal 构建时可能和 SeaweedFS 那次一样在 skopeo 步骤失败，原因当时没查清。
#   D) Chromium（截图/PDF）在 Modal 的沙箱里能否运行，我没验证。
#   E) CPU / 内存是估计值。官方文档说空闲约 350MB，保存页面时会明显更高，要按峰值估算。
#   F) NEXT_PUBLIC_ 开头的变量能否在运行时生效，我没验证（关闭注册后请实际测试）。
# =============================================================================

# ====================== 配置区（所有可调参数都在这里） ======================
APP_NAME = "linkwarden"
VOLUME_NAME = "linkwarden-data"

# Linkwarden 官方镜像。稳定后建议固定成具体版本标签，不要一直用 latest。
LINKWARDEN_IMAGE = "ghcr.io/linkwarden/linkwarden:latest"

# Linkwarden 应用目录和命令（见 B 项）。
# 已按 package.json scripts 改用 prisma:deploy 与 concurrently:start。
# 如果不需要后台 worker 或报错，可改为 ["yarn", "web:start"]。
APP_DIR = "/data"
MIGRATE_CMD = ["yarn", "prisma:deploy"]
START_CMD = ["yarn", "concurrently:start"]

# ---------- 可选功能 ----------
# Meilisearch（全文搜索）。官方文档说它是可选的：不启用时，搜索退回到 Postgres，
# 只匹配标题、网址、描述和标签；会失去高级搜索语法和对已保存网页正文的全文搜索。
ENABLE_MEILI = False
MEILI_VERSION = "v1.13.3"           # 和你的 compose 一致。下载地址的资产名是我凭印象写的
MEILI_URL = (
    f"https://github.com/meilisearch/meilisearch/releases/download/{MEILI_VERSION}/meilisearch-linux-amd64"
)

# 是否禁用浏览器预览/归档（截图、PDF、网页副本、阅读视图、预览图）。
# True 时内存占用最低，但只剩书签、标签、集合、分享和基础搜索。
DISABLE_BROWSER = False

# 给 Linkwarden 的默认环境变量（Secret 里设置同名变量可以覆盖）。
# 这些是官方"精简部署"文档建议的低内存设置：
#   MALLOC_ARENA_MAX / NODE_OPTIONS  限制内存；400MB 堆上限是下限，出现内存不足就调大
#   ARCHIVE_TAKE_COUNT=1             一次只保存一个链接，峰值更低
#   BROWSER_TIMEOUT=3                单个保存任务最多 3 分钟
APP_ENV_DEFAULTS = {
    "MALLOC_ARENA_MAX": "2",
    "NODE_OPTIONS": "--max-old-space-size=400",
    "ARCHIVE_TAKE_COUNT": "1",
    "BROWSER_TIMEOUT": "3",
}

# 端口
APP_PORT = 3000              # 对外暴露
PG_PORT = 5432               # 仅容器内部
MEILI_PORT = 7700            # 仅容器内部

# Volume 挂载点和里面的目录
VOL_DIR = "/vol"
STORAGE_DIR = f"{VOL_DIR}/storage"          # Linkwarden 归档文件
BACKUP_DIR = f"{VOL_DIR}/pg-backups"        # Postgres 备份
MEILI_SNAPSHOT_DIR = f"{VOL_DIR}/meili-snapshots"

# 容器本地磁盘上的数据目录（容器回收后消失，靠备份恢复）
PG_DATA_DIR = "/var/lib/linkwarden-pg"

# ---------- 备份节奏 ----------
# 备份间隔必须明显短于休眠窗口，否则容器可能一次定期备份都没触发就休眠了。
# 只有数据库有变化才会真正生成备份文件，所以间隔短不会产生大量重复文件。
PG_DUMP_INTERVAL_SECONDS = 120
PG_DUMP_KEEP_RECENT = 5              # 保留最近几份
PG_DUMP_KEEP_HOURLY = 24             # 另外每小时保留一份，共保留最近这么多个小时
MEILI_SNAPSHOT_INTERVAL_SECONDS = 3600
VOLUME_COMMIT_INTERVAL_SECONDS = 30

# ---------- 资源和休眠（估计值，请对照 Modal 面板调整） ----------
CPU = 0.3
MEMORY_MB = 1200

MAX_CONTAINERS = 1           # 内嵌数据库，必须单实例
MAX_CONCURRENT_INPUTS = 32
TIMEOUT_SECONDS = 3600
# 休眠窗口要大于单个保存任务的时长（BROWSER_TIMEOUT 3 分钟），
# 否则用户保存链接后容器可能在后台归档完成之前就休眠了。
SCALEDOWN_WINDOW_SECONDS = 600
STARTUP_TIMEOUT_SECONDS = 600
WEB_STARTUP_TIMEOUT_SECONDS = 120

# 关闭时各步骤的等待秒数。Modal 在 SIGTERM 后只给 30 秒，总和必须小于它：
#   应用 8 + 最终备份 12 + Postgres 5 + Meilisearch 3 = 28 秒（再加上提交 Volume）
EXIT_APP_SECONDS = 8
EXIT_DUMP_SECONDS = 12
EXIT_PG_SECONDS = 5
EXIT_MEILI_SECONDS = 3

# Modal Secret 名称。
#   必需：
#     NEXTAUTH_SECRET     会话签名密钥，至少 32 个字符（openssl rand -hex 32）
#   首次部署后补充：
#     NEXTAUTH_URL        https://<你的modal地址>/api/v1/auth（部署后才知道地址）
#   创建好自己的账号后补充：
#     NEXT_PUBLIC_DISABLE_REGISTRATION=true     否则任何知道地址的人都能注册
#   仅在 ENABLE_MEILI = True 时必需：
#     MEILI_MASTER_KEY    至少 16 个字符
#   可选：归档文件改存 S3（比如你的 SeaweedFS）。官方文档说明只有这四项全部设置才会启用：
#     SPACES_ENDPOINT / SPACES_REGION / SPACES_KEY / SPACES_SECRET
#     另外设置 SPACES_BUCKET_NAME，SeaweedFS 还需要 SPACES_FORCE_PATH_STYLE=true
#   其余官方变量（AI 标签、SMTP、SSO、代理等）需要时再往 Secret 里加，会原样传给 Linkwarden。
#   不需要设置：DATABASE_URL、MEILI_HOST、STORAGE_FOLDER（脚本自己处理）。
SECRET_NAME = "linkwarden-secret"
# ====================================================


# ====================================================
# 1. 持久化数据卷
# ====================================================
vol = modal.Volume.from_name(
    VOLUME_NAME,
    create_if_missing=True,
)

# ====================================================
# 2. 镜像：官方 Linkwarden 镜像 + Postgres（+ 可选 Meilisearch 二进制）
# ====================================================
image = (
    modal.Image.from_registry(LINKWARDEN_IMAGE, add_python="3.12")
    .entrypoint([])              # 清掉官方入口，由下面的 Python 自己编排进程
    .apt_install("postgresql", "curl", "ca-certificates", "tzdata")
)
if ENABLE_MEILI:
    image = image.run_commands(
        f"curl -fsSL {MEILI_URL} -o /usr/local/bin/meilisearch",
        "chmod +x /usr/local/bin/meilisearch",
        "meilisearch --version",
    )

app = modal.App(
    name=APP_NAME,
    image=image,
)


# ====================================================
# 3. 辅助函数
# ====================================================
def wait_port(port: int, process: subprocess.Popen, timeout: float, name: str) -> None:
    """等待端口可连接；对应进程提前退出则抛错。"""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"{name} 进程异常退出，退出代码：{code}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError(f"{name} 启动超时（端口 {port}）")


def stop_process(process, sig, timeout: float, name: str) -> None:
    """向整个进程组发信号并等待退出；超时才强杀。"""
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=timeout)
        print(f"{name} 已退出", flush=True)
    except subprocess.TimeoutExpired:
        print(f"{name} 未在 {timeout} 秒内退出，强制结束", flush=True)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def find_pg_bin() -> str:
    """找到 apt 安装的 Postgres 二进制目录（取最高版本）。"""
    candidates = sorted(glob.glob("/usr/lib/postgresql/*/bin"))
    if not candidates:
        raise RuntimeError("找不到 Postgres 二进制，说明基础镜像可能不是 Debian/Ubuntu（见 A 项）")
    return candidates[-1]


def print_diagnostics() -> None:
    """打印应用目录和 package.json 里的脚本，方便核对 MIGRATE_CMD / START_CMD。"""
    try:
        print(f"应用目录 {APP_DIR} 内容：{sorted(os.listdir(APP_DIR))[:30]}", flush=True)
        with open(os.path.join(APP_DIR, "package.json"), encoding="utf-8") as f:
            scripts = json.load(f).get("scripts", {})
        print(f"package.json scripts：{json.dumps(scripts, ensure_ascii=False)}", flush=True)
    except Exception as error:
        print(f"读取应用目录信息失败（可能 APP_DIR 不对）：{error}", flush=True)


def s3_enabled() -> bool:
    """官方文档：SPACES_ENDPOINT / REGION / KEY / SECRET 四项都有才启用 S3。"""
    names = ("SPACES_ENDPOINT", "SPACES_REGION", "SPACES_KEY", "SPACES_SECRET")
    return all(os.environ.get(n, "").strip() for n in names)


# ====================================================
# 4. 服务类
# ====================================================
@app.cls(
    max_containers=MAX_CONTAINERS,
    cpu=CPU,
    memory=MEMORY_MB,
    volumes={VOL_DIR: vol},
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
class Linkwarden:

    # ---------------- 启动 ----------------
    @modal.enter()
    def start(self):
        print("======================================", flush=True)
        print("正在启动 Linkwarden...", flush=True)
        print("======================================", flush=True)

        self.pg = None
        self.meili = None
        self.app_proc = None
        self.pg_bin = None
        self.pg_password = ""
        self.db_ready = False        # 数据库恢复并迁移成功后才允许备份，防止空库覆盖好备份
        self.last_dump_fp = None     # 上次备份时的数据库指纹，用来判断有没有变化
        self.stop_event = threading.Event()
        self.dump_lock = threading.Lock()

        try:
            self._boot()
        except Exception:
            # 启动失败：不做最终备份（数据库可能不完整），只清理进程
            self.db_ready = False
            self._shutdown(final_dump=False)
            raise

        print("Linkwarden 初始化完成", flush=True)

    def _boot(self):
        # ---------- 读取并检查 Secret ----------
        nextauth_secret = os.environ.get("NEXTAUTH_SECRET", "").strip()
        meili_key = os.environ.get("MEILI_MASTER_KEY", "").strip()

        if len(nextauth_secret) < 32:
            raise ValueError("NEXTAUTH_SECRET 未设置或少于 32 个字符，请在 Modal Secret 中配置。")
        if ENABLE_MEILI and len(meili_key) < 16:
            raise ValueError("ENABLE_MEILI=True 时需要 MEILI_MASTER_KEY（至少 16 个字符）。")

        # 内嵌 Postgres 只监听容器内的 127.0.0.1，每次启动都会重新初始化，
        # 备份文件里不含密码，所以密码每次随机生成即可，不需要你管理。
        # 如果你的 Secret 里已有 POSTGRES_PASSWORD，则沿用它。
        self.pg_password = os.environ.get("POSTGRES_PASSWORD", "").strip() or secrets.token_hex(16)

        if not os.environ.get("NEXTAUTH_URL", "").strip():
            print(
                "警告：NEXTAUTH_URL 未设置。首次部署可以先这样启动以拿到 Modal 地址，"
                "然后把 NEXTAUTH_URL 补进 Secret 并重新部署，否则登录会失败。",
                flush=True,
            )

        use_s3 = s3_enabled()
        print(f"归档存储：{'S3（SPACES_*）' if use_s3 else 'Modal Volume'}", flush=True)
        print(f"Meilisearch：{'启用' if ENABLE_MEILI else '关闭（搜索退回到 Postgres）'}", flush=True)
        print(f"浏览器归档：{'关闭' if DISABLE_BROWSER else '开启'}", flush=True)
        print(f"CPU：{CPU} / 内存：{MEMORY_MB} MB", flush=True)
        print_diagnostics()

        # ---------- 准备 Volume 里的目录 ----------
        os.makedirs(BACKUP_DIR, exist_ok=True)
        if not use_s3:
            os.makedirs(STORAGE_DIR, exist_ok=True)
        if ENABLE_MEILI:
            os.makedirs(MEILI_SNAPSHOT_DIR, exist_ok=True)

        # ---------- 1) Postgres：本地磁盘初始化，再从备份恢复 ----------
        self._start_postgres()
        restored = self._restore_postgres_from_backup()
        if restored:
            # 刚恢复完，数据和备份一致，把此刻记作基准，避免没变化也重复备份
            self.last_dump_fp = self._db_fingerprint()

        # ---------- 2) Meilisearch（可选） ----------
        if ENABLE_MEILI:
            self._start_meilisearch(meili_key)

        # ---------- 3) 归档目录：指向 Volume（用 S3 时跳过） ----------
        if not use_s3:
            link = os.path.join(APP_DIR, "data")
            if os.path.islink(link):
                os.remove(link)
            elif os.path.isdir(link):
                shutil.rmtree(link)
            os.symlink(STORAGE_DIR, link)

        # ---------- 4) Linkwarden：迁移 + 启动 ----------
        env = self._app_env(meili_key)
        if MIGRATE_CMD:
            print(f"执行数据库迁移：{' '.join(MIGRATE_CMD)}", flush=True)
            subprocess.run(MIGRATE_CMD, cwd=APP_DIR, env=env, check=True)

        print(f"启动应用：{' '.join(START_CMD)}", flush=True)
        self.app_proc = subprocess.Popen(
            START_CMD, cwd=APP_DIR, env=env, start_new_session=True
        )
        wait_port(APP_PORT, self.app_proc, STARTUP_TIMEOUT_SECONDS, "Linkwarden")
        print(f"Linkwarden 已就绪：{APP_PORT}", flush=True)

        # ---------- 5) 启动后台任务：定期提交 Volume 和备份 ----------
        self.db_ready = True
        threading.Thread(target=self._commit_loop, daemon=True).start()
        threading.Thread(target=self._dump_loop, daemon=True).start()

    # ---------------- Postgres ----------------
    def _start_postgres(self):
        self.pg_bin = find_pg_bin()
        print(f"Postgres 二进制目录：{self.pg_bin}", flush=True)

        shutil.rmtree(PG_DATA_DIR, ignore_errors=True)
        os.makedirs(PG_DATA_DIR, exist_ok=True)
        shutil.chown(PG_DATA_DIR, user="postgres", group="postgres")
        os.chmod(PG_DATA_DIR, 0o700)

        # 密码文件只给 postgres 用户读，初始化后立刻删除
        pwfile = "/tmp/pg-pwfile"
        with open(pwfile, "w", encoding="utf-8") as f:
            f.write(self.pg_password)
        shutil.chown(pwfile, user="postgres", group="postgres")
        os.chmod(pwfile, 0o600)

        # 本机套接字免密（容器内部），TCP 需要密码。只监听 127.0.0.1。
        subprocess.run(
            [
                f"{self.pg_bin}/initdb", "-D", PG_DATA_DIR, "-U", "postgres", "-E", "UTF8",
                "--auth-local=trust", "--auth-host=scram-sha-256", f"--pwfile={pwfile}",
            ],
            user="postgres", check=True,
        )
        os.remove(pwfile)

        # 内存吃紧，所以把缓冲和连接数调小
        self.pg = subprocess.Popen(
            [
                f"{self.pg_bin}/postgres", "-D", PG_DATA_DIR,
                "-c", "listen_addresses=127.0.0.1",
                "-c", f"port={PG_PORT}",
                "-c", "unix_socket_directories=/tmp",
                "-c", "shared_buffers=64MB",
                "-c", "max_connections=40",
            ],
            user="postgres", start_new_session=True,
        )
        wait_port(PG_PORT, self.pg, 60, "Postgres")
        print("Postgres 已就绪", flush=True)

    def _pg_env(self):
        env = os.environ.copy()
        env["PGPASSWORD"] = self.pg_password
        return env

    def _db_fingerprint(self):
        """数据库指纹：当前 WAL 写入位置。任何写入都会让它前进，没有写入就不变。
        它可能因为后台维护而偶尔多变（多备份一次，无害），但不会漏掉真实改动。"""
        try:
            result = subprocess.run(
                [
                    f"{self.pg_bin}/psql", "-h", "127.0.0.1", "-p", str(PG_PORT),
                    "-U", "postgres", "-d", "postgres", "-Atc",
                    "SELECT pg_current_wal_insert_lsn()",
                ],
                env=self._pg_env(), capture_output=True, text=True, timeout=10,
            )
            return result.stdout.strip() if result.returncode == 0 else None
        except Exception:
            return None

    def _backups_newest_first(self):
        return sorted(glob.glob(f"{BACKUP_DIR}/linkwarden-*.dump"), reverse=True)

    def _restore_postgres_from_backup(self) -> bool:
        backups = self._backups_newest_first()
        if not backups:
            print("没有找到数据库备份，按全新数据库启动", flush=True)
            return False
        for path in backups:
            print(f"尝试恢复备份：{os.path.basename(path)}", flush=True)
            result = subprocess.run(
                [
                    f"{self.pg_bin}/pg_restore", "-h", "127.0.0.1", "-p", str(PG_PORT),
                    "-U", "postgres", "-d", "postgres",
                    "--clean", "--if-exists", "--no-owner", "--no-privileges", path,
                ],
                env=self._pg_env(), capture_output=True, text=True,
            )
            if result.returncode == 0:
                print("数据库恢复成功", flush=True)
                return True
            print(f"该备份恢复失败：{result.stderr.strip()[:300]}", flush=True)
        # 有备份却全部恢复失败：必须中止，否则空库会在之后覆盖掉好备份
        raise RuntimeError("存在数据库备份，但全部恢复失败。已中止启动，备份文件未被改动。")

    def _prune_backups(self):
        """保留最近 N 份，加上最近若干个小时里每小时最新的一份，其余删除。"""
        files = self._backups_newest_first()
        keep = set(files[:PG_DUMP_KEEP_RECENT])
        seen_hours = set()
        for path in files:
            # 文件名：linkwarden-YYYYMMDD-HHMMSS.dump，取到小时：YYYYMMDD-HH
            hour = os.path.basename(path)[len("linkwarden-"):len("linkwarden-") + 11]
            if hour not in seen_hours and len(seen_hours) < PG_DUMP_KEEP_HOURLY:
                seen_hours.add(hour)
                keep.add(path)
        for path in files:
            if path not in keep:
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _dump_postgres(self) -> bool:
        """有变化才导出一份一致的备份到 Volume；先写临时文件再改名，然后立即提交 Volume。"""
        if not self.db_ready:
            return False
        with self.dump_lock:
            fingerprint = self._db_fingerprint()
            if fingerprint is not None and fingerprint == self.last_dump_fp:
                return False            # 自上次备份以来没有变化

            stamp = time.strftime("%Y%m%d-%H%M%S")
            final_path = f"{BACKUP_DIR}/linkwarden-{stamp}.dump"
            tmp_path = final_path + ".tmp"
            result = subprocess.run(
                [
                    f"{self.pg_bin}/pg_dump", "-h", "127.0.0.1", "-p", str(PG_PORT),
                    "-U", "postgres", "-Fc", "-f", tmp_path, "postgres",
                ],
                env=self._pg_env(), capture_output=True, text=True,
            )
            if result.returncode != 0:
                print(f"数据库备份失败：{result.stderr.strip()[:300]}", flush=True)
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                return False
            os.replace(tmp_path, final_path)
            # 指纹取自备份之前：备份期间如果又有写入，下一轮会发现指纹不同而再备份
            self.last_dump_fp = fingerprint
            self._prune_backups()
            try:
                vol.commit()            # 立即提交，不等 30 秒的定时提交
            except Exception as error:
                print(f"备份后提交 Volume 失败：{error}", flush=True)
            print(f"数据库备份完成：{os.path.basename(final_path)}", flush=True)
            return True

    # ---------------- Meilisearch（可选） ----------------
    def _start_meilisearch(self, meili_key: str):
        env = os.environ.copy()
        env["MEILI_ENV"] = "production"
        env["MEILI_MASTER_KEY"] = meili_key
        env["MEILI_HTTP_ADDR"] = f"127.0.0.1:{MEILI_PORT}"
        env["MEILI_DB_PATH"] = "/var/lib/meili/data.ms"      # 本地磁盘，靠快照持久化
        env["MEILI_NO_ANALYTICS"] = "true"
        env["MEILI_SNAPSHOT_DIR"] = MEILI_SNAPSHOT_DIR
        env["MEILI_SCHEDULE_SNAPSHOT"] = str(MEILI_SNAPSHOT_INTERVAL_SECONDS)

        shutil.rmtree("/var/lib/meili", ignore_errors=True)
        os.makedirs("/var/lib/meili", exist_ok=True)

        snapshot = os.path.join(MEILI_SNAPSHOT_DIR, "data.ms.snapshot")
        if os.path.exists(snapshot):
            env["MEILI_IMPORT_SNAPSHOT"] = snapshot
            print("发现 Meilisearch 快照，启动时导入", flush=True)

        self.meili = subprocess.Popen(["meilisearch"], env=env, start_new_session=True)
        wait_port(MEILI_PORT, self.meili, 120, "Meilisearch")
        print("Meilisearch 已就绪", flush=True)

    # ---------------- 应用环境变量 ----------------
    def _app_env(self, meili_key: str):
        env = os.environ.copy()
        env["TZ"] = os.environ.get("TZ", "Asia/Shanghai")

        for name, value in APP_ENV_DEFAULTS.items():
            env.setdefault(name, value)      # Secret 里设置同名变量可覆盖

        db_url = (
            f"postgresql://postgres:{quote(self.pg_password, safe='')}@127.0.0.1:{PG_PORT}/postgres"
        )
        env["DATABASE_URL"] = db_url
        os.environ["DATABASE_URL"] = db_url
        env["HOSTNAME"] = "0.0.0.0"          # 避免 Next.js 只绑定到容器主机名

        if ENABLE_MEILI:
            env["MEILI_HOST"] = f"http://127.0.0.1:{MEILI_PORT}"
            env["MEILI_MASTER_KEY"] = meili_key
        else:
            # 官方文档：MEILI_MASTER_KEY 为空时 Linkwarden 不会初始化 Meilisearch
            env.pop("MEILI_MASTER_KEY", None)
            env.pop("MEILI_HOST", None)

        if DISABLE_BROWSER:
            env["DISABLE_BROWSER"] = "true"
        return env

    @modal.web_server(APP_PORT, startup_timeout=WEB_STARTUP_TIMEOUT_SECONDS)
    def serve(self):
        """把容器内的 Linkwarden 端口暴露到公网。进程已在 enter 里启动。"""
        pass

    # ---------------- 后台线程 ----------------
    def _commit_loop(self):
        while not self.stop_event.wait(VOLUME_COMMIT_INTERVAL_SECONDS):
            try:
                vol.commit()
            except Exception as error:
                print(f"Volume 提交失败：{error}", flush=True)

    def _dump_loop(self):
        while not self.stop_event.wait(PG_DUMP_INTERVAL_SECONDS):
            try:
                self._dump_postgres()
            except Exception as error:
                print(f"数据库备份异常：{error}", flush=True)

    # ---------------- 关闭 ----------------
    @modal.exit()
    def stop(self):
        print("收到关闭信号，开始有序关闭...", flush=True)
        self._shutdown(final_dump=True)

    def _shutdown(self, final_dump: bool):
        self.stop_event.set()

        # 1) 先停应用，不再有新写入
        stop_process(self.app_proc, signal.SIGTERM, EXIT_APP_SECONDS, "Linkwarden")

        # 2) 最终备份（有变化才会生成；超时则沿用之前的定期备份）
        if final_dump and self.db_ready and self.pg is not None and self.pg.poll() is None:
            done = threading.Event()

            def run():
                try:
                    self._dump_postgres()
                except Exception as error:
                    print(f"最终备份失败：{error}", flush=True)
                finally:
                    done.set()

            threading.Thread(target=run, daemon=True).start()
            if not done.wait(EXIT_DUMP_SECONDS):
                print("最终备份超时，沿用最近一次定期备份", flush=True)

        # 3) 停 Postgres：SIGINT 是"快速关闭"，SIGTERM 会等所有连接断开
        stop_process(self.pg, signal.SIGINT, EXIT_PG_SECONDS, "Postgres")
        stop_process(self.meili, signal.SIGTERM, EXIT_MEILI_SECONDS, "Meilisearch")

        # 4) 提交 Volume
        try:
            vol.commit()
            print("Volume 已提交", flush=True)
        except Exception as error:
            print(f"退出时 Volume 提交失败：{error}", flush=True)


# =============================================================================
# 部署
# =============================================================================
#   1) 创建 Secret（只需要一个必需变量，请另外备份它）：
#        modal secret create linkwarden-secret NEXTAUTH_SECRET=$(openssl rand -hex 32)
#
#   2) 第一次部署（此时还不知道地址，NEXTAUTH_URL 先不设）：
#        modal deploy linkwarden.py
#        modal app logs linkwarden
#      终端会打印 serve 的地址，形如 https://<工作区>--linkwarden-linkwarden-serve.modal.run
#
#   3) 把地址补进 Secret 并重新部署。--force 会整体替换 Secret，所以 NEXTAUTH_SECRET
#      必须带上，并且和第一次完全一致（变了所有人会被登出）：
#        modal secret create linkwarden-secret --force \
#            NEXTAUTH_SECRET=第一次的值 \
#            NEXTAUTH_URL=https://<你的地址>/api/v1/auth
#        modal deploy linkwarden.py
#
#   4) 打开地址，注册你自己的账号；然后把 NEXT_PUBLIC_DISABLE_REGISTRATION=true 也加进
#      Secret（同样用 --force，带上已有的全部变量）并重新部署。
#      之后用无痕窗口访问注册页，确认真的无法注册（F 项）。
#      Modal 这一层没有认证，只有 Linkwarden 自己的登录。
#
# =============================================================================
# 部署前，用 docker 核对 B 项（迁移命令、启动命令、应用目录）
# =============================================================================
#   docker pull ghcr.io/linkwarden/linkwarden:latest
#   docker inspect ghcr.io/linkwarden/linkwarden:latest \
#       --format 'Entrypoint={{.Config.Entrypoint}} Cmd={{.Config.Cmd}} WorkDir={{.Config.WorkingDir}}'
#   把结果对照配置区的 APP_DIR / MIGRATE_CMD / START_CMD 修改。
#
# =============================================================================
# 镜像拉取失败时（C 项）
# =============================================================================
#   如果构建仍报 "skopeo inspect returned non-zero status"，可以把镜像转存到自己的仓库：
#     docker pull ghcr.io/linkwarden/linkwarden:latest
#     docker tag  ghcr.io/linkwarden/linkwarden:latest <你的dockerhub用户名>/linkwarden:latest
#     docker push <你的dockerhub用户名>/linkwarden:latest
#   再把 LINKWARDEN_IMAGE 改成转存后的地址。这只是绕过办法，是否有效我没验证。
#
# =============================================================================
# 部署后的验证
# =============================================================================
#   V1 日志顺序：Postgres 已就绪 -> 没有找到数据库备份（首次）-> 执行数据库迁移 ->
#      Linkwarden 已就绪 -> Linkwarden 初始化完成。
#      同时核对日志里打印的 package.json scripts 是否和 MIGRATE_CMD / START_CMD 一致。
#   V2 注册账号，保存一个链接，等待归档完成，确认能看到截图或 PDF（看不到先查 D 项）。
#   V3 保存链接后 2 分钟内应出现"数据库备份完成"日志；
#      用 modal volume ls linkwarden-data /pg-backups 确认备份文件存在。
#   V4 数据保持：闲置超过 SCALEDOWN_WINDOW_SECONDS 秒让容器缩容，再打开页面，
#      账号和链接应该都在。日志里应有"数据库恢复成功"。
#   V5 没有变化时不产生新备份：保持闲置观察，/pg-backups 里的文件数不应持续增加
#      （Linkwarden 的后台任务偶尔会写库，多出少量备份属于正常）。
#
# 使用注意：
#   - 异常退出（内存不足、重新部署、平台迁移）最多丢最近 PG_DUMP_INTERVAL_SECONDS 秒内的改动。
#   - 内嵌数据库方案适合个人使用。需要更强保证的话，建议改用外部托管 Postgres
#     （把 DATABASE_URL 指向它，并删掉本脚本里的 Postgres 部分）。
#   - Volume 里的备份和归档文件目前都不是加密的，这和 SeaweedFS 的 SSE 方案是两回事。
# =============================================================================
