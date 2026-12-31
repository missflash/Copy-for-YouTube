# -*- coding: utf-8 -*-
"""큰 영상을 유튜브에 이어 올리기(resumable upload) 방식으로 올림.

영상 하나를 조금씩 이어서 보내고, 끊기면 유튜브가 받은 지점부터 계속한다. 유튜브에는 영상 1개로 등록된다.
SJVA youtube_upload 플러그인의 인증 정보와 공개 설정을 읽기만 하고 바꾸지 않는다.
"""
import datetime
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
CHUNK = 16 * 1024 * 1024  # 256KB의 배수여야 함
TIMEOUT = 120
MAX_FAILURES = 6  # 진전 없이 연달아 실패하면 다음 실행으로 미룸
WAIT = 5


class Stop(Exception):
    """이번 실행에서는 더 올릴 수 없음 (한도, 인증, 시간)"""


class Expired(Exception):
    """이어 올리기 주소가 만료됨. 처음부터 다시 시작해야 함"""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # 308은 이동이 아니라 '계속 보내라'는 뜻


opener = urllib.request.build_opener(NoRedirect)


def http(method, url, headers, body=b""):
    """(상태 코드, 헤더, 본문). 연결 오류는 OSError로 전달"""
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with opener.open(request, timeout=TIMEOUT) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read()


def reason_of(body):
    try:
        error = json.loads(body.decode("utf-8"))["error"]
        return error["errors"][0]["reason"] if isinstance(error, dict) else str(error)
    except (ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError):
        return ""


def read_settings(db_path):
    db = sqlite3.connect("file:" + urllib.parse.quote(db_path) + "?mode=ro", uri=True, timeout=10)
    try:
        return dict(db.execute("SELECT key, value FROM youtube_upload_setting"))
    finally:
        db.close()


def get_token(settings):
    body = urllib.parse.urlencode({
        "client_id": settings["client_id"], "client_secret": settings["client_secret"],
        "refresh_token": settings["refresh_token"], "grant_type": "refresh_token"}).encode()
    status, _, data = http("POST", TOKEN_URL, {"Content-Type": "application/x-www-form-urlencoded"}, body)
    if status != 200:
        raise Stop(f"구글 인증 실패 ({status} {reason_of(data)}). SJVA에서 다시 로그인해야 할 수 있음")
    return json.loads(data.decode("utf-8"))["access_token"]


class State:
    """올리는 중인 영상의 이어 올리기 주소. 주소만으로 업로드할 수 있어 소유자만 읽게 저장"""

    def __init__(self, path):
        self.path = path
        self.items = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.items = json.load(f)

    def save(self):
        fd = os.open(self.path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)  # 시놀로지는 새 파일에 폴더 ACL을 상속시켜 위 권한을 무시함
            json.dump(self.items, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(self.path + ".tmp", self.path)

    def set(self, name, item):
        self.items[name] = item
        self.save()

    def drop(self, name):
        if self.items.pop(name, None) is not None:
            self.save()


def check_error(status, body):
    reason = reason_of(body)
    if status in (401, 403) or reason in ("uploadLimitExceeded", "quotaExceeded", "rateLimitExceeded") or status == 429:
        raise Stop(f"유튜브가 업로드를 받지 않음 ({status} {reason})")
    raise ValueError(f"유튜브 응답 오류 ({status} {reason})")


def start(path, size, title, settings, token):
    meta = json.dumps({
        "snippet": {"title": title, "categoryId": str(settings.get("category_id") or "22"),
                    "description": "Description of uploaded video."},
        "status": {"privacyStatus": settings.get("privacy_status") or "private"}}).encode("utf-8")
    status, headers, body = http("POST", UPLOAD_URL, {
        "Authorization": "Bearer " + token, "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "application/octet-stream"}, meta)
    if status != 200 or not headers.get("Location"):
        check_error(status, body)
    return headers["Location"]


def answer(status, headers, body):
    """(다음에 보낼 위치, 완료된 영상 ID)"""
    if status in (200, 201):
        return None, json.loads(body.decode("utf-8"))["id"]
    if status == 308:
        received = headers.get("Range")  # 예: bytes=0-16777215, 없으면 아직 받은 것이 없음
        return (int(received.rsplit("-", 1)[1]) + 1 if received else 0), None
    if status in (404, 410):
        raise Expired()
    if status >= 500:
        raise OSError(f"유튜브 서버 오류 {status}")
    check_error(status, body)


def send(path, size, url, deadline):
    """끝까지 보내고 영상 ID를 돌려줌"""
    offset, best, failures = None, -1, 0  # None이면 어디까지 받았는지 먼저 물어봄
    with open(path, "rb") as f:
        while True:
            if time.monotonic() > deadline:
                raise Stop("정해진 시간이 지나 다음 실행에서 이어서 올림")
            try:
                if offset is None or offset >= size:
                    result = http("PUT", url, {"Content-Range": f"bytes */{size}"})
                else:
                    f.seek(offset)
                    data = f.read(CHUNK)
                    result = http("PUT", url, {"Content-Range": f"bytes {offset}-{offset + len(data) - 1}/{size}",
                                               "Content-Type": "application/octet-stream"}, data)
                offset, video_id = answer(*result)
                if video_id:
                    return video_id
                if offset > best:
                    best, failures = offset, 0
                    continue
                error = "진전 없음"
            except OSError as e:
                offset, error = None, e
            failures += 1
            if failures >= MAX_FAILURES:
                raise Stop(f"연결이 계속 끊겨 다음 실행에서 이어서 올림 ({error})")
            time.sleep(WAIT * failures)


def upload_one(path, state, settings, token, deadline):
    name, size = os.path.basename(path), os.path.getsize(path)
    item = state.items.get(name)
    if item and item["size"] != size:
        item = None
    if item and item.get("video_id"):
        return item["video_id"]  # 업로드는 끝났고 파일 이동만 남은 경우
    for _ in range(2):
        if not item:
            title = os.path.splitext(name)[0] + datetime.datetime.now().strftime("_%Y-%m-%d_%H%M%S")
            item = {"url": start(path, size, title, settings, token), "size": size, "title": title}
            state.set(name, item)
        try:
            video_id = send(path, size, item["url"], deadline)
        except Expired:
            state.drop(name)
            item = None
            continue
        state.set(name, dict(size=size, title=item["title"], video_id=video_id))  # 이동 전에 기록해 중복 업로드를 막음
        return video_id
    raise ValueError("이어 올리기 주소가 계속 만료됨")


def upload_folder(folder, completed_dir, credentials_db, state_path, max_minutes=25):
    """folder의 영상을 올리고 completed_dir로 옮김. (완료 수, 남은 수)"""
    names = sorted(n for n in os.listdir(folder) if not n.startswith(".") and os.path.isfile(os.path.join(folder, n)))
    done = 0
    if not names:
        return done, 0
    deadline = time.monotonic() + max_minutes * 60
    try:
        settings, state = read_settings(credentials_db), State(state_path)
        token = get_token(settings)
        for name in names:
            path = os.path.join(folder, name)
            try:
                video_id = upload_one(path, state, settings, token, deadline)
                os.replace(path, os.path.join(completed_dir, name))
                state.drop(name)
                done += 1
                print(f"[INFO] Uploaded '{name}' as {video_id}")
            except (OSError, ValueError, KeyError) as e:
                # 한 영상이 실패해도 다음 영상은 계속 올림
                print(f"[ERROR] Failed to upload '{name}': {e}", file=sys.stderr)
    except (Stop, OSError, ValueError, KeyError, sqlite3.Error) as e:
        print(f"[WARN] Large uploads stopped: {e}", file=sys.stderr)
    return done, len(names) - done
