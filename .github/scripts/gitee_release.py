"""仅从 SC17 公开正式版复制 APK、SHA-256 和发布说明。默认只读核对 GitHub。

python -I gitee_release.py --tag latest [--sdk SDK目录] [--verify-only | --publish]
目标固定为 GITEE_OWNER/c17-statusbar。只有 --publish 使用 GITEE_TOKEN。
首次创建个人仓库需明确追加 --init-repo。不会同步 Git、覆盖附件或改变仓库权限。
"""
import argparse
from contextlib import contextmanager
from hashlib import sha256
from http.client import IncompleteRead, RemoteDisconnected
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


REPO = "c17-statusbar"
SOURCE = f"SANWU5/{REPO}"
GH = f"https://github.com/{SOURCE}/releases"
GH_API = f"https://api.github.com/repos/{SOURCE}/releases"
API = "https://gitee.com/api/v5"
PACKAGE = "dev.puitheme.iosstatusbar"
CERT = "fa5825bd1a0ed867432f71c57bf40ce2445d14f4c961a65edb7157ae040a9966"
TAG = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+")
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
BLOCK = 256 * 1024
PROGRESS = 4 * 1024 * 1024
IO_TIMEOUT = 90
# 实测 GitHub 托管运行器到 Gitee 可能每 10 分钟仅传 4 MiB。
# 只延长持续有数据写入的请求，停滞的单次读写仍由 IO_TIMEOUT 限制。
UPLOAD_LIMIT = 2 * 60 * 60


class Stop(Exception):
    """Only safe, fixed diagnostics may reach the workflow logs."""


class Transient(Stop):
    """A failed write may already have reached the destination."""


def require(condition, message):
    if not condition:
        raise Stop(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


HTTP = build_opener(NoRedirect)


class Upload:
    """一次定长 multipart 请求。逐块写入，不启用 HTTP chunked，也不拆成多个附件。"""
    def __init__(self, start, content, end):
        self.start, self.content, self.end = start, content, end
        self.length = len(start) + len(content) + len(end)
        self.deadline = time.monotonic() + UPLOAD_LIMIT

    def check(self, *_):
        if time.monotonic() >= self.deadline:
            raise Transient("Gitee 附件上传超出单次请求时限")

    def __iter__(self):
        self.check()
        yield self.start
        for offset in range(0, len(self.content), BLOCK):
            self.check()
            yield self.content[offset:offset + BLOCK]
            sent = min(offset + BLOCK, len(self.content))
            if sent % PROGRESS == 0:
                print(f"已发送 {sent // 1048576} MiB", flush=True)
        self.check()
        yield self.end
        if len(self.content) >= BLOCK:
            print("数据发送完毕，等待 Gitee 响应", flush=True)


@contextmanager
def request_budget(data):
    # Linux 运行器用进程计时器中断阻塞中的请求。Windows 在逐块写入和收到响应时核对总耗时。
    upload = isinstance(data, Upload)
    alarm = upload and hasattr(signal, "setitimer")
    if alarm:
        data.check()
        previous = signal.signal(signal.SIGALRM, data.check)
        signal.setitimer(signal.ITIMER_REAL, max(0.001, data.deadline - time.monotonic()))
    try:
        yield
        if upload:
            data.check()
    finally:
        if alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


def redirect_allowed(url, initial):
    if len(url) > 8192 or "\\" in url or any(ord(c) <= 32 for c in url):
        return False
    u, src = urlsplit(url), urlsplit(initial)
    if u.scheme != "https" or u.fragment or any(p in (".", "..") for p in u.path.split("/")):
        return False
    if src.netloc == "github.com":
        return (u.netloc in ("release-assets.githubusercontent.com", "objects.githubusercontent.com")
                and re.fullmatch(r"/github-production-release-asset(?:-[A-Za-z0-9-]+)?/[A-Za-z0-9._/-]+", u.path))
    if src.netloc == "gitee.com":
        repo, _, filename = src.path.partition("/releases/download/")
        if u.netloc == "gitee.com":
            return re.fullmatch(re.escape(repo) + r"/attach_files/[0-9]+/download/"
                                + re.escape(filename.rsplit("/", 1)[-1]), u.path)
        return u.netloc == "foruda.gitee.com" and re.fullmatch(r"/attach_file/[A-Za-z0-9._/-]+", u.path)
    return False


def request_once(url, limit, *, data=None, headers=None, missing=False, asset=False):
    """Never forward credentials, signed download URLs or external error text."""
    initial = url
    for _ in range(5):
        req = Request(url, data=data, headers={"User-Agent": "SC17-release-mirror",
                                             "Accept": "*/*" if asset else "application/json",
                                             **(headers or {})})
        try:
            with request_budget(data), HTTP.open(req, timeout=IO_TIMEOUT) as response:
                require(response.status in (200, 201), "服务器返回异常状态")
                result = response.read(limit + 1)
                require(len(result) <= limit, "响应超出预期大小")
                return result
        except HTTPError as exc:
            with exc:
                if missing and exc.code == 404:
                    return None
                if (asset and not headers and data is None and exc.code in (301, 302, 303, 307, 308)
                        and exc.headers.get("Location")):
                    url = urljoin(url, exc.headers["Location"])
                    require(redirect_allowed(url, initial), "拒绝非官方附件跳转")
                    continue
                error = Transient if exc.code in (408, 502, 503, 504) else Stop
                raise error(f"{urlsplit(initial).netloc} {req.get_method()} 失败，HTTP {exc.code}") from None
        except (URLError, TimeoutError, ConnectionError, IncompleteRead, RemoteDisconnected) as exc:
            reason = type(getattr(exc, "reason", exc)).__name__
            raise Transient(f"{urlsplit(initial).netloc} {req.get_method()} 网络中断（{reason}）") from None
    raise Stop("附件跳转次数超限")


def fetch(url, limit=1048576, **kwargs):
    # GET 可以重试。写操作必须先从公开发行版核对是否已经生效。
    try:
        return request_once(url, limit, **kwargs)
    except Transient:
        if kwargs.get("data") is not None:
            raise
        time.sleep(4)
        return request_once(url, limit, **kwargs)


def metadata(url, **kwargs):
    raw = fetch(url, **kwargs)
    obj = None if raw is None else json.loads(raw)
    if kwargs.get("missing") and obj is None:
        return None
    require(isinstance(obj, dict), "接口响应不是预期的对象")
    return obj


def github(tag):
    require(tag == "latest" or TAG.fullmatch(tag), "请使用正式版标签，例如 v2.2.6")
    r = metadata(f"{GH_API}/latest" if tag == "latest" else f"{GH_API}/tags/{tag}")
    actual = r["tag_name"]
    require(TAG.fullmatch(actual) and (tag == "latest" or actual == tag)
            and r["draft"] is False and r["prerelease"] is False and r["published_at"]
            and r["html_url"] == f"{GH}/tag/{actual}", "仅同步公开正式版")
    apk = f"{REPO}-{actual.removeprefix('v')}.apk"
    allowed = (apk, apk + ".sha256", "SHA256SUMS.txt")
    assets = {}
    for item in r["assets"]:
        name = item["name"]
        if name not in allowed:
            continue
        require(name not in assets and item["state"] == "uploaded"
                and item["browser_download_url"] == f"{GH}/download/{actual}/{name}"
                and re.fullmatch("sha256:[a-f0-9]{64}", item.get("digest") or "")
                and type(item["size"]) is int
                and (32768 <= item["size"] <= 80 * 1048576 if name == apk else 1 <= item["size"] <= 65536),
                "GitHub 附件尚未就绪，或大小、摘要、地址异常")
        assets[name] = item
    require(apk in assets, "GitHub 尚无对应的正式安装包，请等待补同步")
    return r, apk, assets


def read_source(item):
    data = fetch(item["browser_download_url"], item["size"], asset=True)
    require(len(data) == item["size"] and "sha256:" + sha256(data).hexdigest() == item["digest"],
            "GitHub 附件大小或 SHA-256 不一致")
    return data


def checksums(apk, assets):
    digest = assets[apk]["digest"][7:]
    line = f"{digest}  {apk}\n".encode("ascii")
    result = {}
    for name in (apk + ".sha256", "SHA256SUMS.txt"):
        if name in assets:
            data = read_source(assets[name])
            lines = [entry.split() for entry in data.decode("utf-8-sig").splitlines()]
            matches = [parts for parts in lines if parts and parts[-1].lstrip("*") == apk]
            require(matches in ([[digest, apk]], [[digest, "*" + apk]]), "GitHub 校验文件与 APK 不一致")
            # Never mirror lines referring to unrelated assets.
            result[name] = line
    return result or {"SHA256SUMS.txt": line}


def check_android(data, version, sdk):
    # 与正式 App 出包工具一致，避免 runner 的最新版改变 apksigner 输出格式。
    tools = Path(sdk) / "build-tools" / "36.0.0"
    require(tools.is_dir(), "请安装 Android SDK Build Tools 36.0.0 并设置 ANDROID_HOME 或 --sdk")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "release.apk"
        path.write_bytes(data)
        def run(*cmd):
            result = subprocess.run([*cmd, path], capture_output=True, timeout=60)
            require(result.returncode == 0, "Android 安装包或签名检查失败")
            return result.stdout.decode("utf-8", "replace")
        info = run(tools / ("aapt2.exe" if os.name == "nt" else "aapt2"), "dump", "badging")
        app = re.search(r"^package: name='([^']+)' versionCode='[0-9]+' versionName='([^']+)'", info, re.M)
        require(app and app.groups() == (PACKAGE, version), "包名或安装包版本与正式版不符")
        signed = run("java", "-jar", tools / "lib" / "apksigner.jar", "verify", "--verbose", "--print-certs")
        require(re.findall(r"^Signer #[0-9]+ certificate SHA-256 digest: ([0-9a-f]+)", signed, re.M) == [CERT],
                "安装包证书 SHA-256 与 SC17 正式证书不一致")
        require(re.search(r"^Verified using v2 scheme .*: true", signed, re.M), "正式版 v2 签名未通过")


class Gitee:
    def __init__(self, owner, token):
        require(OWNER.fullmatch(owner), "请设置有效的 GITEE_OWNER")
        self.owner, self.token = owner, token
        self.repo = f"{owner}/{REPO}"
        self.api = f"{API}/repos/{self.repo}"
        self.site = f"https://gitee.com/{self.repo}/releases/download"

    def post(self, url, **fields):
        return metadata(url, data=urlencode(dict(access_token=self.token, **fields)).encode("ascii"))

    def repository(self, initialize):
        pending = "请在 Gitee 完成仓库公开审核，确认访客可访问后重试。不会更改已有仓库的权限"
        if initialize:
            auth = {"Authorization": "Bearer " + self.token}
            require(metadata(API + "/user", headers=auth)["login"] == self.owner, "账号与 GITEE_OWNER 不一致")
            existing = metadata(self.api, headers=auth, missing=True)
            if existing is None:
                try:
                    self.post(API + "/user/repos", name=REPO, path=REPO, public=1, auto_init="true",
                              description="SC17 正式版下载", homepage="https://stutuc17.online/download")
                except Stop as exc:
                    raise Stop(f"{exc}。若个人账号不能直接创建公开仓库，请先在 Gitee 建立仓库并申请公开") from None
            else:
                require(existing.get("private") is False, pending)
        repo = metadata(self.api, missing=True)
        require(repo and repo.get("public") is True and repo.get("private") is False
                and repo.get("full_name") == self.repo and repo.get("default_branch"), pending)
        return repo["default_branch"]

    def upload(self, release_id, name, data):
        boundary = secrets.token_hex(24)
        form = (f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n'
                f'{self.token}\r\n--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"'
                '\r\nContent-Type: application/octet-stream\r\n\r\n').encode("ascii")
        upload = Upload(form, data, f"\r\n--{boundary}--\r\n".encode("ascii"))
        response = metadata(f"{self.api}/releases/{release_id}/attach_files",
                            headers={"Content-Type": "multipart/form-data; boundary=" + boundary,
                                     "Content-Length": str(upload.length)}, data=upload)
        require(response.get("name") == name, "上传附件名称异常，请检查 Gitee 发行版")

    def verify(self, tag, name, data):
        copy = fetch(f"{self.site}/{tag}/{name}", len(data), asset=True)
        require(copy == data, "Gitee 匿名下载内容与原件不一致，已停止，未覆盖任何附件")

    def publish_file(self, release, tag, name, data):
        for attempt in range(2):
            print(f"上传 {name}（{len(data)} 字节）", flush=True)
            try:
                self.upload(release["id"], name, data)
                break
            except Transient as exc:
                print(f"{exc}，重新核对已发布附件", flush=True)
                time.sleep(8)
                current = metadata(f"{self.api}/releases/tags/{tag}")
                require(all(current[k] == release[k] for k in ("id", "tag_name", "prerelease", "name", "body")),
                        "重试期间发行版发生变化，停止上传")
                count = sum(a["name"] == name for a in current["assets"])
                require(count <= 1, "同名附件冲突，不覆盖")
                if count:
                    break
                if attempt:
                    raise
        self.verify(tag, name, data)


def verify_source(args, tag, apk, assets):
    data = read_source(assets[apk])
    if args.sdk:
        check_android(data, tag.removeprefix("v"), args.sdk)
    else:
        require(not args.publish and not os.environ.get("GITHUB_ACTIONS"), "发布前须配置 Android SDK")
        print("未配置 Android SDK，本次仅读取并核对文件，未验证包名和证书")
    print(f"{tag} {apk} {len(data)} bytes SHA-256 {sha256(data).hexdigest()}")
    return data


def sync(args):
    token = os.environ.pop("GITEE_TOKEN", "")
    if args.publish:
        require(re.fullmatch("[A-Za-z0-9_.-]+", token), "请设置有效的 GITEE_TOKEN")
    require(not (args.init_repo or args.if_missing) or args.publish, "初始化或补同步需要 --publish")
    require(not (args.init_repo and args.if_missing), "首次初始化须完整核验")
    r, apk, assets = github(args.tag)
    tag = r["tag_name"]
    sha_files = checksums(apk, assets)
    data = None if args.if_missing else verify_source(args, tag, apk, assets)
    if not (args.publish or args.verify_only):
        return
    g = Gitee(os.environ.get("GITEE_OWNER", ""), token if args.publish else "")
    branch = g.repository(args.init_repo)
    title, body = r["name"] or tag, r["body"] or r["html_url"]
    remote = metadata(f"{g.api}/releases/tags/{tag}", missing=True)
    if remote is not None:
        require(remote.get("tag_name") == tag and remote.get("prerelease") is False
                and remote["name"] == title and remote["body"].replace("\r\n", "\n").strip()
                == body.replace("\r\n", "\n").strip(), "同标签发行版信息冲突，不覆盖")
        names = [a["name"] for a in remote["assets"]]
        require(len(names) == len(set(names)), "同名附件冲突，不覆盖")
        if args.if_missing and all(name in names for name in [apk, *sha_files]):
            for name, original in sha_files.items():
                g.verify(tag, name, original)
            print(f"{tag} 附件已齐，补同步仅核对校验文件")
            return
    else:
        require(args.publish, "Gitee 发行版不存在")
        names = []
    if data is None:
        data = verify_source(args, tag, apk, assets)
    files = {**sha_files, apk: data}
    for name, original in files.items():
        if name in names:
            g.verify(tag, name, original)
        else:
            require(args.publish, "Gitee 尚缺附件")
    if remote is None:
        remote = g.post(g.api + "/releases", tag_name=tag, name=title, body=body,
                        prerelease="false", target_commitish=branch)
    require(type(remote["id"]) is int and remote["id"] > 0 and remote["tag_name"] == tag,
            "Gitee 发行版编号或标签无效")
    for name, original in files.items():
        if name not in names:
            g.publish_file(remote, tag, name, original)
    print(f"匿名下载逐字节核对通过 {g.site}/{tag}/{apk}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="latest")
    parser.add_argument("--sdk", default=os.getenv("ANDROID_HOME") or os.getenv("ANDROID_SDK_ROOT"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-only", action="store_true", help="只读检查 Gitee 同步结果")
    mode.add_argument("--publish", action="store_true", help="创建缺少的发行版并补传附件")
    parser.add_argument("--if-missing", action="store_true", help="仅补传缺少的发行版或附件")
    parser.add_argument("--init-repo", action="store_true", help="首次创建 Gitee 个人公开仓库")
    try:
        sync(parser.parse_args())
    except Stop as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(f"核对或上传失败，请检查网络、Android SDK 和平台接口（{type(exc).__name__}）")


if __name__ == "__main__":
    main()
