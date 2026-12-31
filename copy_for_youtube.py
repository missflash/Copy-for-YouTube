# -*- coding: utf-8 -*-
import os
import re
import struct
import sys
import sqlite3
import shutil
import socket

import datetime

# Discord Webhook 라이브러리 체크 및 설치
try:
    from discord_webhook import DiscordWebhook, DiscordEmbed
except ImportError:
    os.system("pip3 install discord_webhook")
    from discord_webhook import DiscordWebhook, DiscordEmbed

import json

# --- Config Load ---
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

if not os.path.exists(CONFIG_FILE):
    print(f"Error: Config file not found at {CONFIG_FILE}")
    sys.exit(1)

with open(CONFIG_FILE, "r", encoding="utf-8") as f:
    config = json.load(f)

SOURCE_DIR = config.get("source_dir")
FIRST_YEAR = config.get("first_year")
BACKUP_SUBDIR = config.get("backup_subdir")  # 예: iPhone_{year}. 있으면 연도별 백업 폴더를 자동 생성
UPLOAD_DIR = config.get("upload_dir")
COMPLETED_DIR = config.get("completed_dir")
DB_PATH = config.get("db_path")
MIN_SIZE_MB = config.get("min_size_mb", 100)
WEBHOOK_URL = config.get("webhook_url")
STALE_DAYS = config.get("stale_days", 0)  # 0이면 백업 멈춤 표시를 하지 않음
LARGE_MB = config.get("large_mb", 0)  # 이보다 큰 영상은 SJVA 대신 직접 이어 올림. 0이면 사용하지 않음
CREDENTIALS_DB = config.get("credentials_db")  # SJVA youtube_upload 플러그인의 DB
EXTENSIONS = tuple(config.get("extensions", (".mp4", ".mov", ".MP4", ".MOV")))

SVR_NAME = socket.gethostname().upper()

# Validation
if not all([SOURCE_DIR, UPLOAD_DIR, COMPLETED_DIR, DB_PATH]):
    print("Error: Missing required config values")
    sys.exit(1)

if LARGE_MB and not CREDENTIALS_DB:
    print("Error: 'large_mb' needs 'credentials_db'")
    sys.exit(1)
LARGE_DIR = os.path.join(UPLOAD_DIR, "Large")  # SJVA는 하위 폴더를 올리지 않음

# source_dir에 {year}가 있으면 올해와 작년 폴더를 함께 스캔 (연초에 늦게 동기화되는 작년 영상 대비)
# 12월에는 백업 위치를 미리 바꾸는 경우를 위해 내년 폴더도 포함
YEARLY_SOURCE = "{year}" in SOURCE_DIR
if YEARLY_SOURCE and type(FIRST_YEAR) is not int:
    # first_year가 없으면 DB에 없는 작년 영상이 모두 신규로 잡혀 대량 복사될 수 있음
    print("Error: 'first_year' (a number such as 2026) is required when source_dir contains {year}")
    sys.exit(1)


if BACKUP_SUBDIR and not YEARLY_SOURCE:
    print("Error: 'backup_subdir' needs a source_dir that contains {year}")
    sys.exit(1)


def year_dir(year):
    return SOURCE_DIR.replace("{year}", str(year))


def backup_dir(year):
    return os.path.join(year_dir(year), BACKUP_SUBDIR.replace("{year}", str(year)))


def get_source_dirs(now):
    if not YEARLY_SOURCE:
        return [SOURCE_DIR]
    years = [now.year, now.year - 1]
    if now.month == 12 and os.path.isdir(year_dir(now.year + 1)):
        years.insert(0, now.year + 1)
    return [year_dir(y) for y in years if y >= FIRST_YEAR]


def prepare_year_dirs(now):
    """올해(12월에는 내년도) 백업 폴더가 없으면 생성. 이미 있는 폴더는 건드리지 않음"""
    if not BACKUP_SUBDIR:
        return
    for year in [now.year] + ([now.year + 1] if now.month == 12 else []):
        try:
            for path in (year_dir(year), backup_dir(year)):
                if os.path.isdir(path):
                    continue
                os.mkdir(path)  # 상위 폴더가 없으면(볼륨 미연결) 실패하도록 한 단계씩 생성
                print(f"[INFO] Created {path}")
                # 권한(ACL)은 상위 폴더에서 상속되므로 소유자만 작년 폴더와 맞춤
                if os.geteuid() == 0 and os.path.isdir(year_dir(year - 1)):
                    owner = os.stat(year_dir(year - 1))
                    os.chown(path, owner.st_uid, owner.st_gid)
        except OSError as e:
            print(f"[WARN] Cannot prepare backup folder for {year}: {e}", file=sys.stderr)


# Ensure required directories exist (create them if necessary)
required_dirs = [("UPLOAD_DIR", UPLOAD_DIR), ("COMPLETED_DIR", COMPLETED_DIR)]
if LARGE_MB:
    required_dirs.append(("LARGE_DIR", LARGE_DIR))
if not YEARLY_SOURCE:
    required_dirs.insert(0, ("SOURCE_DIR", SOURCE_DIR))
for dir_label, dir_path in required_dirs:
    if not os.path.isdir(dir_path):
        try:
            os.makedirs(dir_path, exist_ok=True)
        except OSError as e:
            print(f"Error: Cannot create directory for {dir_label} ('{dir_path}'): {e}")
            sys.exit(1)
# --- DB 초기화 ---
def init_db():
    # DB 경로의 디렉토리가 없으면 생성
    db_dir = os.path.dirname(DB_PATH)
    if db_dir and not os.path.exists(db_dir):
        try:
            os.makedirs(db_dir, exist_ok=True)
        except OSError as e:
            print(f"Error: Cannot create database directory '{db_dir}': {e}")
            sys.exit(1)

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS files (
            filepath TEXT PRIMARY KEY,
            filename TEXT,
            status INTEGER DEFAULT 0,
            detected_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            history TEXT DEFAULT '',
            upload_name TEXT
        )
    """
    )

    # 기존 테이블에 없는 컬럼 추가
    for column in ("history TEXT DEFAULT ''", "upload_name TEXT"):
        try:
            cursor.execute(f"ALTER TABLE files ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass  # 이미 존재하면 패스

    conn.commit()
    return conn


# --- 촬영 시각 ---
def iter_atoms(f, start, end):
    """MP4/MOV atom을 (종류, 내용 시작, 끝)으로 순회"""
    while start + 8 <= end:
        f.seek(start)
        size, kind = struct.unpack(">I4s", f.read(8))
        header = 8
        if size == 1:
            size = struct.unpack(">Q", f.read(8))[0]
            header = 16
        elif size == 0:
            size = end - start
        if size < header:
            return
        yield kind, start + header, min(start + size, end)
        start += size


def get_capture_time(path):
    """촬영 시각: 아이폰 촬영 정보 -> 영상 생성 시각(UTC) -> 파일 수정 시각 순으로 사용"""
    created = None
    try:
        with open(path, "rb") as f:
            for kind, start, end in iter_atoms(f, 0, os.path.getsize(path)):
                if kind != b"moov":
                    continue
                for sub, sub_start, sub_end in iter_atoms(f, start, end):
                    f.seek(sub_start)
                    if sub == b"meta":
                        # com.apple.quicktime.creationdate: 촬영지 현지 시각
                        found = re.search(
                            rb"(20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d)[+-]\d\d:?\d\d",
                            f.read(min(sub_end - sub_start, 1024 * 1024)),
                        )
                        if found:
                            return datetime.datetime.strptime(
                                found.group(1).decode(), "%Y-%m-%dT%H:%M:%S"
                            )
                    elif sub == b"mvhd":
                        data = f.read(12)
                        seconds = struct.unpack(">Q", data[4:12])[0] if data[0] == 1 else struct.unpack(">I", data[4:8])[0]
                        created = seconds - 2082844800  # 1904년 기준 -> 1970년 기준
                break
        if created and created > 946684800:  # 2000년 이전 값은 비어 있거나 잘못된 값
            return datetime.datetime.fromtimestamp(created)
    except (OSError, struct.error, IndexError, ValueError, OverflowError) as e:
        print(f"[WARN] Cannot read capture time of '{path}': {e}", file=sys.stderr)
    return datetime.datetime.fromtimestamp(os.path.getmtime(path))


def make_upload_name(path, name):
    """'[261218] IMG_8825.MOV'처럼 촬영일을 앞에 붙인, 업로드/완료 폴더에 없는 이름"""
    stem, ext = os.path.splitext(name)
    prefix = get_capture_time(path).strftime("%y%m%d")
    # 업로더가 뒤에 시각(18자)을 붙여도 유튜브 제목 한도 100자를 넘지 않게 자름
    stem = f"[{prefix}] {stem}"[:82]
    candidate, number = stem + ext, 2
    while any(os.path.exists(os.path.join(d, candidate)) for d in (UPLOAD_DIR, COMPLETED_DIR, LARGE_DIR)):
        candidate = f"{stem}_{number}{ext}"
        number += 1
    return candidate


def copy_to_upload(path, upload_name):
    """업로더가 복사 중인 파일을 올리지 않도록 하위 폴더에 복사한 뒤 이름만 옮김"""
    incoming = os.path.join(UPLOAD_DIR, ".incoming")
    os.makedirs(incoming, exist_ok=True)
    partial = os.path.join(incoming, "partial" + os.path.splitext(upload_name)[1])
    try:
        shutil.copy2(path, partial)
        large = LARGE_MB and os.path.getsize(partial) > LARGE_MB * 1024 * 1024
        os.replace(partial, os.path.join(LARGE_DIR if large else UPLOAD_DIR, upload_name))
    finally:
        if os.path.exists(partial):
            os.remove(partial)


def get_last_backup_time(source_dirs):
    """소스 폴더에 마지막으로 파일이 들어온 시각 (사진 포함, 썸네일 폴더 제외)"""
    latest = None
    for source_dir in source_dirs:
        for root, dirs, files in os.walk(source_dir):
            dirs[:] = [d for d in dirs if d != "@eaDir"]
            for file in files:
                if file.startswith("."):
                    continue
                try:
                    arrived = os.stat(os.path.join(root, file)).st_ctime
                except OSError:
                    continue
                if latest is None or arrived > latest:
                    latest = arrived
    return datetime.datetime.fromtimestamp(latest) if latest else None


def get_backup_status(now):
    text = get_last_backup_text(get_source_dirs(now), now)
    # 새해 폴더가 비어 있으면 아이폰에서 백업 위치를 아직 바꾸지 않은 것
    if BACKUP_SUBDIR and get_last_backup_time([backup_dir(now.year)]) is None:
        target = os.path.relpath(backup_dir(now.year), os.path.dirname(year_dir(now.year)))
        text += f"\n📅 아이폰 Photos 앱의 백업 위치를 {target}(으)로 바꿔 주세요"
    return text


def get_last_backup_text(source_dirs, now):
    last = get_last_backup_time(source_dirs)
    if last is None:
        return "⚠️ 백업된 파일이 없습니다"
    days = (now - last).days
    text = f"마지막 백업: {last:%Y-%m-%d %H:%M} ({days}일 전)"
    if days >= STALE_DAYS:
        return f"⚠️ 백업이 멈춘 것 같습니다. 아이폰에서 Synology Photos를 열어 주세요\n{text}"
    return f"📱 {text}"


# --- 메인 로직 ---
def run_workflow(conn):
    cursor = conn.cursor()
    summary = {"new": 0, "copied": 0, "completed": 0}
    started_at = datetime.datetime.now()
    now = started_at.strftime("%Y-%m-%d %H:%M:%S")

    # 1. 신규 파일 스캔
    min_size_bytes = MIN_SIZE_MB * 1024 * 1024
    extensions = EXTENSIONS
    prepare_year_dirs(started_at)
    source_dirs = get_source_dirs(started_at)
    existing_dirs = [d for d in source_dirs if os.path.isdir(d)]
    for missing in sorted(set(source_dirs) - set(existing_dirs)):
        print(f"[WARN] Source directory not found, skipped: {missing}", file=sys.stderr)
    if not existing_dirs:
        print("Error: No source directory to scan", file=sys.stderr)
        sys.exit(1)

    for source_dir in existing_dirs:
        for root, dirs, files in os.walk(source_dir):
            dirs[:] = [d for d in dirs if d != "@eaDir"]  # 시놀로지가 만든 미리보기 영상 제외
            for file in files:
                if file.endswith(extensions):
                    full_path = os.path.join(root, file)
                    if os.path.getsize(full_path) >= min_size_bytes:
                        cursor.execute(
                            "INSERT OR IGNORE INTO files (filepath, filename, status, history) VALUES (?, ?, 0, ?)",
                            (full_path, file, ""),
                        )
                        if cursor.rowcount > 0:
                            summary["new"] += 1

    # 2. 복사 작업 (Status 0 -> 1)
    cursor.execute("SELECT filepath, filename, history FROM files WHERE status = 0")
    for path, name, history in cursor.fetchall():
        try:
            upload_name = make_upload_name(path, name)
            copy_to_upload(path, upload_name)
            new_history = (history or "") + f"{now} : 0 -> 1\n"
            cursor.execute(
                "UPDATE files SET status = 1, history = ?, upload_name = ? WHERE filepath = ?",
                (new_history, upload_name, path),
            )
            conn.commit()  # 중간에 멈춰도 같은 영상을 다시 복사하지 않게 바로 저장
            summary["copied"] += 1
        except (OSError, IOError) as e:
            print(f"[ERROR] Failed to copy '{path}' to '{UPLOAD_DIR}': {e}", file=sys.stderr)

    # 큰 영상은 여기서 직접 업로드
    if LARGE_MB:
        import large_upload

        state_path = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "large_upload.json")
        summary["large"] = large_upload.upload_folder(LARGE_DIR, COMPLETED_DIR, CREDENTIALS_DB, state_path)

    # 3. 완료 확인 (Status 1 -> 2)
    cursor.execute(
        "SELECT filepath, COALESCE(upload_name, filename), history FROM files WHERE status = 1"
    )
    for path, name, history in cursor.fetchall():
        if os.path.exists(os.path.join(COMPLETED_DIR, name)):
            new_history = (history or "") + f"{now} : 1 -> 2\n"
            cursor.execute(
                "UPDATE files SET status = 2, history = ? WHERE filepath = ?",
                (new_history, path),
            )
            summary["completed"] += 1

    conn.commit()
    return summary


# --- Discord 알림 전송 ---
def send_discord_summary(summary, conn):
    # Webhook URL이 없거나 유효하지 않으면 전송 생략
    if (
        not WEBHOOK_URL
        or WEBHOOK_URL == ""
        or "YOUR_DISCORD_WEBHOOK_URL" in WEBHOOK_URL
    ):
        print("Webhook URL is missing or invalid. Skipping Discord notification.")
        return

    webhook = DiscordWebhook(url=WEBHOOK_URL)
    embed = DiscordEmbed(
        title=f"[{SVR_NAME}] 영상 백업 워크플로우 일일 요약", color=242424
    )
    embed.set_author(name="NAS Workflow Manager")

    # 요약 정보 추가
    status_text = (
        f"🆕 새로 발견된 대용량 영상: {summary['new']}건\n"
        f"📤 Uploads 폴더 복사 완료: {summary['copied']}건\n"
        f"✅ 유튜브 업로드 및 완료 처리: {summary['completed']}건"
    )
    if summary.get("large", (0, 0))[1]:
        status_text += f"\n⏳ 이어 올리기 대기 중인 큰 영상: {summary['large'][1]}건"
    embed.add_embed_field(name="처리 현황 (24시간)", value=status_text, inline=False)

    # DB 통계 추가
    cursor = conn.cursor()
    cursor.execute("SELECT status, count(*) FROM files GROUP BY status")
    stats = dict(cursor.fetchall())
    total_stats = (
        f"대기: {stats.get(0, 0)} / 업로드중: {stats.get(1, 0)} / 완료: {stats.get(2, 0)}"
    )
    embed.add_embed_field(name="누적 DB 통계", value=total_stats, inline=False)

    # 아이폰 백업이 멈췄는지 표시
    if STALE_DAYS:
        now = datetime.datetime.now()
        embed.add_embed_field(
            name="아이폰 백업", value=get_backup_status(now), inline=False
        )

    embed.set_timestamp()
    webhook.add_embed(embed)
    webhook.execute()


if __name__ == "__main__":
    db_conn = init_db()
    res = run_workflow(db_conn)

    # 인자값에 'notify'가 포함되어 있을 때만 디스코드 전송 (하루 한 번용)
    if len(sys.argv) > 1 and sys.argv[1] == "notify":
        send_discord_summary(res, db_conn)

    db_conn.close()
