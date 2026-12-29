"""离线自检（python -m pan115 selftest）。

运行方式（不需要凭据与网络）：
    python -m pan115 selftest
    python tests/test_offline.py
    pytest tests/test_offline.py   (如安装了 pytest)

覆盖：PKCE 算法(RFC 7636 向量)、令牌桶、授权错误码识别、
响应规范化解析(文件列表/回收站/目录详情数组形状/上传回调归一)、
OSS 签名结构与确定性、上传流程(秒传/二次校验)用 FakeClient 模拟、
配置读写、CLI 解析器构建。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

from .api.fs import FsAPI
from .api.recycle import RecycleAPI
from .api.upload import UploadAPI, normalize_callback
from .auth import pkce_challenge
from .client import is_auth_code
from .config import Config
from .exceptions import ObjectNotFoundError, UploadError
from .oss import OssUploader, oss_signature
from .ratelimit import TokenBucket

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
# 打包分发时回退到包内 fixtures
if not FIXTURES.exists():
    FIXTURES = Path(__file__).resolve().parent / "_fixtures"

_results: list = []


def check(name: str, fn):
    try:
        fn()
        _results.append((name, True, ""))
        print(f"  [PASS] {name}")
    except Exception as e:  # noqa
        _results.append((name, False, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name}: {type(e).__name__}: {e}")


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeClient:
    """无网络 Fake 客户端：按 (method, path) 返回夹具数据，并记录调用。"""

    def __init__(self):
        self.calls = []
        self.config = Config()
        self.config.upload_part_size = 1024  # 强制走分片路径便于测试

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return load_fixture(kwargs.pop("fixture")) if kwargs.get("fixture") else self._route(method, path)

    def _route(self, method, path):
        if path == "/open/upload/init":
            return self._init_response
        if path == "/open/upload/get_token":
            return {"data": {
                "endpoint": "oss-cn-shenzhen.aliyuncs.com",
                "AccessKeyId": "STS.test-ak",
                "AccessKeySecret": "test-sk",
                "SecurityToken": "test-sts-token",
                "expiration": "2099-01-01T00:00:00Z",
            }}
        return {"state": 1, "data": {}}

    # 会被测试用例动态设置
    _init_response = {"state": 1, "data": {}}


# ======================================================================
# 用例
# ======================================================================
def test_pkce():
    # RFC 7636 Appendix B 向量的 SHA1->base64url 期望为 E9Melhoa...-cM；
    # 115 官方文档要求 base64_encode(sha256(verifier))，即标准 base64（含 +/ 与 padding），
    # 与 Go SDK (base64.StdEncoding) 一致，故期望值做 base64url -> 标准 base64 转换。
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    expected = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw+cM="  # 标准base64
    assert pkce_challenge(verifier) == expected
    # 与 base64url 变体不同（避免误实现）
    assert "-" not in expected and pkce_challenge(verifier).endswith("=")


def test_token_bucket():
    tb = TokenBucket(rate=1000, capacity=2)
    assert tb.try_acquire() and tb.try_acquire()
    assert not tb.try_acquire()          # 空了
    tb.acquire(timeout=1.0)              # 速率 1000/s，短等即可
    try:
        TokenBucket(rate=0)
        raise AssertionError("rate=0 应抛 ValueError")
    except ValueError:
        pass


def test_auth_code_detection():
    assert is_auth_code(40140123) and is_auth_code(401000)
    assert is_auth_code("40140126")
    assert not is_auth_code(40400123)
    assert not is_auth_code(0) and not is_auth_code(None)


def test_fs_list_parsing():
    fixture = load_fixture("files_list.json")
    assert fixture["state"] == 1
    rows = fixture["data"]
    assert len(rows) == 2
    assert rows[0]["fc"] == "0" and rows[1]["fc"] == "1"
    assert rows[1]["pc"] == "ab12cd34"


def test_folder_info_array_shape():
    fixture = load_fixture("folder_info_array.json")
    normalized = FsAPI._normalize_folder_info(fixture, "311003")
    assert normalized["file_id"] == "311003"
    try:
        FsAPI._normalize_folder_info({"data": []}, "x")
        raise AssertionError("空数组应抛 ObjectNotFoundError")
    except ObjectNotFoundError:
        pass


def test_rb_list_parsing():
    api = RecycleAPI(None)
    body = load_fixture("rb_list.json")

    def fake_request(method, path, query=None, **kw):
        assert method == "GET" and path == "/open/rb/list"
        return body

    api.client = type("C", (), {"request": staticmethod(fake_request)})()
    result = api.list()
    assert result["count"] == 2
    assert {f["id"] for f in result["files"]} == {"311001", "311002"}
    assert result["files"][0]["file_name"]


def test_normalize_callback():
    init = load_fixture("upload_init.json")["data"]
    cb = normalize_callback(init)
    assert cb["callback"].startswith("https://")
    assert "ocode" in cb["callback_var"]
    # 数组形状
    cb2 = normalize_callback({**init, "callback": [init["callback"]]})
    assert cb2 == cb
    try:
        normalize_callback({"callback": ""})
        raise AssertionError("缺 callback 应抛 UploadError")
    except UploadError:
        pass


def test_oss_signature():
    sig1, date1 = oss_signature(
        "PUT", "secret", "bucket-x", "path/to obj.bin",
        content_type="application/octet-stream",
        sub_resources={"uploadId": "abc", "partNumber": "1"},
        extra_headers={"x-oss-security-token": "tok", "x-oss-callback": "Q2FsbA=="},
    )
    assert sig1 and len(sig1) == 28  # base64(sha1) 恒 28 字符
    sig2, _ = oss_signature(
        "PUT", "secret", "bucket-x", "path/to obj.bin",
        content_type="application/octet-stream",
        sub_resources={"uploadId": "abc", "partNumber": "1"},
        extra_headers={"x-oss-security-token": "tok", "x-oss-callback": "Q2FsbA=="},
        date=date1,
    )
    assert sig1 == sig2, "同输入签名必须确定"
    sig3, _ = oss_signature(
        "PUT", "other-secret", "bucket-x", "path/to obj.bin",
        content_type="application/octet-stream",
        sub_resources={"uploadId": "abc", "partNumber": "1"},
        extra_headers={"x-oss-security-token": "tok"},
        date=date1,
    )
    assert sig3 != sig1, "不同密钥签名必须不同"


def test_oss_url_and_canonical_vector():
    import hashlib
    import hmac

    oss = OssUploader(None)
    sts = {"endpoint": "oss-cn-shenzhen.aliyuncs.com", "SecurityToken": "tok"}
    assert oss._url(sts, "fhnfile", "abc123", "uploads") == (
        "https://fhnfile.oss-cn-shenzhen.aliyuncs.com/abc123?uploads"
    )
    sts_https = {"endpoint": "https://oss-cn-shenzhen.aliyuncs.com", "SecurityToken": "tok"}
    assert oss._url(sts_https, "b1", "k") == "https://b1.oss-cn-shenzhen.aliyuncs.com/k"
    assert oss._url({"endpoint": "b1.oss-cn-beijing.aliyuncs.com"}, "b1", "k") == (
        "https://b1.oss-cn-beijing.aliyuncs.com/k"
    ), "已含 bucket 前缀不得重复拼接"

    date = "Tue, 29 Dec 2026 08:00:00 GMT"
    # 独立复算 V1 签名：空值子资源须输出 uploads，不能输出 ? 或丢弃
    expected_s2s = (
        "POST\n\napplication/xml\n" + date + "\n"
        "x-oss-security-token:tok\n/bkt/obj?uploads"
    )
    expected_sig = __import__("base64").b64encode(
        hmac.new(b"sk-test", expected_s2s.encode(), hashlib.sha1).digest()
    ).decode()
    sig, got_date = oss_signature(
        "POST", "sk-test", "bkt", "obj",
        content_type="application/xml", date=date,
        sub_resources={"uploads": ""}, extra_headers={"x-oss-security-token": "tok"},
    )
    assert got_date == date and sig == expected_sig, "空子资源或 Content-Type 入签不符"
    # partNumber/uploadId 按 key 字典序排序：partNumber 在 uploadId 前
    qs_sig, _ = oss_signature(
        "PUT", "sk-test", "bkt", "obj", date=date,
        sub_resources={"uploadId": "u=1", "partNumber": "2"},
    )
    s2s = "PUT\n\n\n" + date + "\n/bkt/obj?partNumber=2&uploadId=u=1"
    exp2 = __import__("base64").b64encode(
        hmac.new(b"sk-test", s2s.encode(), hashlib.sha1).digest()
    ).decode()
    assert qs_sig == exp2, "子资源排序或 key=value 格式错误"


def test_upload_large_uses_streaming_put():
    """即使 part_size 小于文件大小也不走 115 分片回调，改走带 Content-Length 的流式 PutObject。"""
    import warnings

    fc = FakeClient()
    fc.config.upload_part_size = 1024
    fixture = load_fixture("upload_init.json")["data"]
    fc._init_response = {"state": 1, "data": fixture | {"status": 1, "bucket": "bkt", "object": "obj1"}}
    api = UploadAPI(fc)
    payload = os.urandom(4096)
    calls = []

    class FakeOSS:
        def put_object(self, sts, bucket, obj, data, cb, content_type="application/octet-stream", content_length=None):
            body = data.read() if hasattr(data, "read") else data
            calls.append((body, content_length))
            return {"state": True, "file_id": "f1", "pick_code": "pc1"}

        def multipart_upload(self, *a, **kw):
            raise AssertionError("115 上传不得走 multipart_upload（回调必报 10002）")

    api._oss = FakeOSS()
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tf.write(payload)
        tmp = tf.name
    try:
        with warnings.catch_warnings(record=True) as ws:
            warnings.simplefilter("always")
            res = api.upload_file(tmp, "0", part_size=1024)
        assert res["file_id"] == "f1"
        assert calls == [(payload, len(payload))], "必须流式传整文件并带 content_length"
        assert any("10002" in str(w.message) for w in ws), "显式传小 part_size 须告警说明忽略原因"
    finally:
        os.unlink(tmp)


def test_resolve_msys_git_root():
    api = FsAPI(None)
    with tempfile.TemporaryDirectory() as d:
        git_root = os.path.join(d, "PortableGit")
        os.makedirs(os.path.join(git_root, "bin"))
        with open(os.path.join(git_root, "bin", "bash.exe"), "wb") as f:
            f.write(b"MZ")
        # Windows 路径字符串形式（与 Git Bash MSYS 改写后的实参一致）
        assert api.resolve_path(git_root.replace("/", "\\") + "\\") == "0"
        # 非 Git 安装目录不误判：走正常路径解析
        other = os.path.join(d, "MyGit")
        os.makedirs(other)
        api.folder_info_by_path = lambda p: {"file_id": "777"}
        assert api.resolve_path(other) == "777"
        assert api.resolve_path("/") == "0"


def test_callback_nested_data_lifted():
    resp = FakeResponse(200, {"state": True, "code": 0, "message": "",
                              "data": {"pick_code": "pc-9", "file_id": "fid-9", "sha1": "ABC"}})
    out = OssUploader._parse_callback_result(resp)
    assert out["pick_code"] == "pc-9" and out["file_id"] == "fid-9"
    assert out["state"] is True and out["data"]["file_id"] == "fid-9"


def test_upload_fast_pass():
    """秒传路径：init 返回 status=2，不触达 OSS。"""
    fc = FakeClient()
    fc._init_response = {"state": 1, "data": load_fixture("upload_init.json")["data"] | {"status": 2}}
    api = UploadAPI(fc)
    import hashlib
    # 构造 1KB 临时文件
    data = os.urandom(1024)
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(data)
        tmp = f.name
    try:
        result = api.upload_file(tmp, "0")
        assert result.get("fast_upload") is True
        paths = [p for _, p, _ in fc.calls]
        assert "/open/upload/init" in paths and "/open/upload/get_token" not in paths
    finally:
        os.unlink(tmp)


def test_upload_sign_check():
    """二次校验路径：status=8 -> 计算 sign_val 重新 init -> 秒传。"""
    fc = FakeClient()
    data = os.urandom(4096)
    # 让 sign_check 覆盖 [0,1023] 区间，期待服务端校验通过（Fake 不校验值）
    fc._init_response = {"state": 1, "data": load_fixture("upload_init.json")["data"] | {"status": 8}}
    api = UploadAPI(fc)

    calls = {"init": 0}

    def init_route(method, path):
        calls["init"] += 1
        if calls["init"] == 1:
            return fc._init_response
        return {"state": 1, "data": load_fixture("upload_init.json")["data"] | {"status": 2}}

    fc._route = init_route
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(data)
        tmp = f.name
    try:
        result = api.upload_file(tmp, "0")
        assert result.get("fast_upload") is True
        assert calls["init"] == 2, "二次校验必须重新 init 一次"
        # 第二次 init 应带 sign_key/sign_val
        second = [kw for m, p, kw in fc.calls if p == "/open/upload/init"][1]
        assert second["form"]["sign_key"] == "sig-key-001"
        assert len(second["form"]["sign_val"]) == 40  # SHA1 十六进制长度
    finally:
        os.unlink(tmp)


def test_sha1_range():
    import hashlib
    data = bytes(range(256)) * 4
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(data)
        tmp = f.name
    try:
        got = UploadAPI._sha1_range(tmp, 0, 1023)
        assert got == hashlib.sha1(data[0:1024]).hexdigest().upper()
        got2 = UploadAPI._sha1_range(tmp, 100, 199)
        assert got2 == hashlib.sha1(data[100:200]).hexdigest().upper()
    finally:
        os.unlink(tmp)


def test_config_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        os.environ["PAN115_CONFIG_DIR"] = d
        try:
            cfg = Config.load()
            cfg.client_id = "cid-123"
            cfg.client_secret = "sec-456"
            cfg.save()
            cfg2 = Config.load()
            assert cfg2.client_id == "cid-123" and cfg2.client_secret == "sec-456"
            assert (Path(d) / "config.json").exists()
        finally:
            os.environ.pop("PAN115_CONFIG_DIR", None)


def test_cli_parser():
    from pan115.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["ls", "/", "--desc", "--type", "4"])
    assert args.cmd == "ls" and args.desc and args.type == "4"
    args = parser.parse_args(["rb", "restore", "1,2,3"])
    assert args.tid == "1,2,3"
    args = parser.parse_args(["upload", "a.mkv", "b.mkv", "-t", "/电影"])
    assert args.files == ["a.mkv", "b.mkv"] and args.target == "/电影"


# ======================================================================
# 客户端请求链路（FakeSession 模拟，无网络）
# ======================================================================
class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else (json.dumps(payload or {}))
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """按脚本顺序返回响应，并记录请求。"""

    def __init__(self, script):
        self.script = list(script)  # [(method_pattern, FakeResponse)]
        self.requests = []

    def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        for pat, resp in self.script:
            if pat in url:
                self.script.remove((pat, resp))
                return resp
        raise AssertionError(f"脚本未覆盖请求: {method} {url}")


def make_test_client(tmpdir, session):
    os.environ["PAN115_CONFIG_DIR"] = str(tmpdir)
    try:
        cfg = Config.load()
    finally:
        os.environ.pop("PAN115_CONFIG_DIR", None)
    cfg.max_retries = 2
    cfg.rate_limit = 1000  # 测试不限速
    from pan115.client import OpenClient

    client = OpenClient(config=cfg, access_token="old-access", refresh_token="old-refresh", session=session)
    # 跳过真实 sleep
    import pan115.client as _c

    _c.time.sleep = lambda s: None
    return client


def test_client_success_and_error():
    with tempfile.TemporaryDirectory() as d:
        s = FakeSession([
            ("/open/user/info", FakeResponse(200, {"state": 1, "data": {"user_id": 1}})),
        ])
        c = make_test_client(d, s)
        body = c.request("GET", "/open/user/info")
        assert body["data"]["user_id"] == 1
        # 业务错误
        s2 = FakeSession([
            ("/open/folder/add", FakeResponse(200, {"state": False, "code": 990001, "message": "参数错误"})),
        ])
        c2 = make_test_client(d, s2)
        from pan115.exceptions import APIError

        try:
            c2.request("POST", "/open/folder/add", form={"pid": "0", "file_name": "x"})
            raise AssertionError("应抛 APIError")
        except APIError as e:
            assert e.code == 990001 and "参数错误" in e.message


def test_client_auto_refresh():
    """401 系错误 -> 自动刷新 token -> 重放原请求成功。"""
    with tempfile.TemporaryDirectory() as d:
        s = FakeSession([
            # 1) 原请求失败(token 过期)
            ("/open/user/info", FakeResponse(200, {"state": False, "code": 40140123, "message": "token expired"})),
            # 2) 刷新成功(轮换 refresh_token)
            ("/open/refreshToken", FakeResponse(200, {"state": 1, "data": {
                "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 7776000}})),
            # 3) 原请求重放成功
            ("/open/user/info", FakeResponse(200, {"state": 1, "data": {"user_id": 2}})),
        ])
        c = make_test_client(d, s)
        body = c.request("GET", "/open/user/info")
        assert body["data"]["user_id"] == 2
        assert c.access_token == "new-access" and c.refresh_token == "new-refresh"
        # 落盘校验
        assert c.token_store.get_access_token() == "new-access"
        # 请求次数: 失败1 + 刷新1 + 重放1
        assert len(s.requests) == 3


def test_client_retry_on_5xx():
    with tempfile.TemporaryDirectory() as d:
        s = FakeSession([
            ("/open/user/info", FakeResponse(500, {"state": False, "message": "oops"})),
            ("/open/user/info", FakeResponse(200, {"state": 1, "data": {"ok": 1}})),
        ])
        c = make_test_client(d, s)
        body = c.request("GET", "/open/user/info")
        assert body["data"]["ok"] == 1
        assert len(s.requests) == 2, "5xx 后应重试一次"


def test_client_auth_refresh_failure():
    with tempfile.TemporaryDirectory() as d:
        s = FakeSession([
            ("/open/user/info", FakeResponse(200, {"state": False, "code": 40140125, "message": "token expired"})),
            ("/open/refreshToken", FakeResponse(200, {"state": False, "code": 40140001, "message": "invalid refresh token"})),
        ])
        c = make_test_client(d, s)
        from pan115.exceptions import AuthError

        try:
            c.request("GET", "/open/user/info")
            raise AssertionError("应抛 AuthError")
        except AuthError:
            pass


# ======================================================================
# OpenList 公益服务（api.oplist.org）
# ======================================================================
def test_openlist_parse_callback():
    import base64 as b64

    from pan115.openlist import OpenListAuth

    # 1) 成功 fragment（完整URL / 裸base64）
    payload = {"access_token": "at-1234567890abcdef123456", "refresh_token": "rt-0987654321fedcba123456",
               "driver_txt": "115cloud_go"}
    frag = b64.b64encode(json.dumps(payload).encode()).decode()
    for text in (f"https://api.oplist.org/#{frag}", frag):
        data = OpenListAuth.parse_callback_input(text)
        assert data["access_token"] == "at-1234567890abcdef123456"
        assert data["refresh_token"] == "rt-0987654321fedcba123456"

    # 2) 服务端失败形状（实测探针: message_err）→ 必须带出原因
    err_payload = {"message_err": "授权失败，原因:\n1. 无效的授权码"}
    with_url = "https://api.oplist.org/#" + b64.b64encode(json.dumps(err_payload).encode()).decode()
    try:
        OpenListAuth.parse_callback_input(with_url)
        raise AssertionError("message_err 应抛 OpenListError")
    except Exception as e:
        assert "无效的授权码" in str(e)

    # 3) 缺字段
    frag3 = b64.b64encode(json.dumps({"access_token": "only-one-token-value-123"}).encode()).decode()
    try:
        OpenListAuth.parse_callback_input(frag3)
        raise AssertionError("缺 refresh_token 应抛错")
    except Exception:
        pass

    # 4) 直接一对令牌
    data4 = OpenListAuth.parse_callback_input("at-1234567890abcdef rt-0987654321fedcba")
    assert data4["access_token"].startswith("at-") and data4["refresh_token"].startswith("rt-")


def test_openlist_authorize_parsing():
    from pan115.openlist import OpenListAuth

    # 实测探针响应（2026-11）：text 内嵌双重编码的 115 授权URL
    text = ("https://115.com/?ac=open&redirect_uri="
            "https%3A%2F%2Fpassportapi.115.com%2Fopen%2Fauthorize%3Fclient_id%3D100197303"
            "%26state%3DPpGHHlV5R5fc5KdspXuxoeY6BdnOgMZiuPB15iNWI5skY7iSSFgfIKP1rxFLoMhM"
            "%26response_type%3Dcode%26redirect_uri%3Dhttps%253A%252F%252Fapi.oplist.org%252F115cloud%252Fcallback")

    class FakeResp:
        def __init__(self, payload):
            self._p = payload
            self.text = json.dumps(payload)
            self.status_code = 200

        def json(self):
            return self._p

    class FakeSess:
        def get(self, url, params=None, timeout=None, headers=None):
            assert "/115cloud/requests" in url
            assert params["server_use"] == "true" and params["driver_txt"] == "115cloud_go"
            return FakeResp({"text": text})

    ol = OpenListAuth(session=FakeSess())
    info = ol.get_authorize_info()
    assert info.client_id == "100197303"
    assert info.state == "PpGHHlV5R5fc5KdspXuxoeY6BdnOgMZiuPB15iNWI5skY7iSSFgfIKP1rxFLoMhM"
    assert info.callback_url == "https://api.oplist.org/115cloud/callback"
    assert "/open/authorize" in info.authorize_url


def test_openlist_renew_shapes():
    from pan115.exceptions import Pan115Error
    from pan115.openlist import OpenListAuth

    class FakeResp:
        def __init__(self, payload):
            self._p = payload
            self.text = json.dumps(payload)
            self.status_code = 200

        def json(self):
            return self._p

    class FakeSess:
        def __init__(self, script):
            self.script = script

        def get(self, url, params=None, timeout=None, headers=None):
            assert "/115cloud/renewapi" in url
            assert params["apps_types"] == "115cloud_go" and params["refresh_ui"]
            return FakeResp(self.script.pop(0))

    # 成功形状
    ol = OpenListAuth(session=FakeSess([{"access_token": "new-a", "refresh_token": "new-r"}]))
    out = ol.renew("rt-old")
    assert out == {"access_token": "new-a", "refresh_token": "new-r"}
    # 失败形状（实测探针: {"text": "refresh_token 格式错误"}）
    ol2 = OpenListAuth(session=FakeSess([{"text": "refresh_token 格式错误"}]))
    try:
        ol2.renew("bad-token")
        raise AssertionError("失败形状应抛 OpenListError")
    except Pan115Error as e:
        assert "refresh_token 格式错误" in str(e)


def run_all(verbose: bool = True) -> bool:
    """执行全部离线检查，返回是否全部通过。"""
    if verbose:
        print("pan115 离线自检")
    checks = [
        ("PKCE challenge (RFC7636 向量)", test_pkce),
        ("令牌桶限速", test_token_bucket),
        ("授权错误码识别(401系)", test_auth_code_detection),
        ("文件列表响应解析", test_fs_list_parsing),
        ("目录详情数组形状归一", test_folder_info_array_shape),
        ("回收站列表规范化", test_rb_list_parsing),
        ("上传回调字段归一", test_normalize_callback),
        ("OSS 签名确定性与结构", test_oss_signature),
        ("OSS 三级域名与空子资源签名向量", test_oss_url_and_canonical_vector),
        ("大文件默认流式PutObject不走分片", test_upload_large_uses_streaming_put),
        ("回调嵌套data的file_id/pick_code提升", test_callback_nested_data_lifted),
        ("Git Bash MSYS根路径还原", test_resolve_msys_git_root),
        ("上传流程: 秒传路径", test_upload_fast_pass),
        ("上传流程: 二次校验路径", test_upload_sign_check),
        ("SHA1 区间计算", test_sha1_range),
        ("配置读写回环", test_config_roundtrip),
        ("CLI 参数解析", test_cli_parser),
        ("客户端: 成功与业务错误", test_client_success_and_error),
        ("客户端: 401自动刷新并重放", test_client_auto_refresh),
        ("客户端: 5xx指数退避重试", test_client_retry_on_5xx),
        ("客户端: 刷新失败->AuthError", test_client_auth_refresh_failure),
        ("OpenList: 回调解析(4种输入)", test_openlist_parse_callback),
        ("OpenList: 授权链接解析", test_openlist_authorize_parsing),
        ("OpenList: 刷新成功/失败形状", test_openlist_renew_shapes),
    ]
    for name, fn in checks:
        check(name, fn)
    failed = [r for r in _results if not r[1]]
    if verbose:
        print(f"\n结果: {len(checks) - len(failed)}/{len(checks)} 通过")
        if failed:
            print("失败项:", ", ".join(n for n, _, _ in failed))
    return not failed


if __name__ == "__main__":
    ok = run_all()
    sys.exit(0 if ok else 1)
