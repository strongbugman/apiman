from __future__ import annotations

import asyncio
import io
import subprocess
import sys
import types
import uuid

import pytest
from bottle import Bottle, HTTPResponse
from bottle import request as bottle_request
from falcon import App as FalconApp
from falcon import testing as falcon_testing
from falcon.asgi import App as FalconASGIApp
from flask import Flask
from flask import request as flask_request
from jsonschema_rs import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request as StarletteRequest
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient
from tornado.web import Application as TornadoApplication
from webtest import TestApp as WebTestApp
from werkzeug.test import EnvironBuilder

from apiman.bottle import Apiman as BottleApiman
from apiman.django import Apiman as DjangoApiman
from apiman.falcon import Apiman as FalconApiman
from apiman.flask import Apiman as FlaskApiman
from apiman.starlette import Apiman as StarletteApiman
from apiman.tornado import Apiman as TornadoApiman


def test_falcon_wsgi_content_type_is_detected_case_insensitively() -> None:
    app = FalconApp()
    apiman = FalconApiman()
    apiman.init_app(app)
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"a": {"type": "string"}},
                            "required": ["a"],
                        }
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    class ItemsResource:
        def on_post(self, req, resp):
            # No manual header-lowering workaround needed anymore.
            apiman.validate_request(req)
            resp.status = "200 OK"

    app.add_route("/items", ItemsResource())
    client = falcon_testing.TestClient(app)
    result = client.simulate_post(
        "/items",
        body='{"a": "x"}',
        headers={"Content-Type": "application/json"},
    )
    assert result.status_code == 200


@pytest.mark.parametrize(
    "make_apiman_and_app",
    [
        lambda: (DjangoApiman(), None),
        lambda: (FalconApiman(), FalconApp()),
        lambda: (FlaskApiman(), Flask(__name__)),
        lambda: (BottleApiman(), Bottle()),
        lambda: (TornadoApiman(), TornadoApplication()),
        lambda: (StarletteApiman(), Starlette()),
    ],
    ids=["django", "falcon", "flask", "bottle", "tornado", "starlette"],
)
def test_reload_with_no_arguments_does_not_crash_after_init_app(
    make_apiman_and_app,
) -> None:
    apiman, app = make_apiman_and_app()
    if app is not None:
        apiman.init_app(app)

    # Documented as `apiman.reload(...)` — must be safe to call with no args
    # once the adapter is wired up via init_app.
    apiman.reload()


def test_starlette_sync_get_request_data_raises_clear_error_when_body_unread() -> None:
    apiman = StarletteApiman()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b'{"a": 1}', "more_body": False}

    request = StarletteRequest(scope, receive)

    with pytest.raises(RuntimeError):
        apiman.get_request_data(request, "json")


def test_starlette_async_get_request_data_returns_body_once_awaited() -> None:
    apiman = StarletteApiman()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b'{"a": 1}', "more_body": False}

    request = StarletteRequest(scope, receive)

    async def run():
        return await apiman.async_get_request_data(request, "json")

    assert asyncio.run(run()) == {"a": 1}


def test_starlette_repeated_form_values_are_preserved_as_list() -> None:
    apiman = StarletteApiman()
    body = b"tags=red&tags=blue"
    sent = False
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "headers": [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
        ],
        "query_string": b"",
        "client": ("test", 1),
        "server": ("test", 80),
    }

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    request = StarletteRequest(scope, receive)

    async def run():
        return await apiman.async_get_request_data(request, "form")

    assert asyncio.run(run()) == {"tags": ["red", "blue"]}


def test_flask_repeated_form_values_are_preserved_as_list() -> None:
    app = Flask(__name__)
    apiman = FlaskApiman()
    captured: dict = {}

    @app.route("/form", methods=["POST"])
    def form_endpoint():
        captured["data"] = apiman.get_request_data(flask_request, "form")
        return ""

    client = app.test_client()
    client.post("/form", data={"tags": ["red", "blue"]})
    assert captured["data"]["tags"] == ["red", "blue"]


def test_bottle_repeated_form_values_are_preserved_as_list() -> None:
    app = Bottle()
    apiman = BottleApiman()
    captured: dict = {}

    @app.route("/form", method="POST")
    def form_endpoint():
        captured["data"] = apiman.get_request_data(bottle_request, "form")
        return ""

    builder = EnvironBuilder(
        method="POST", path="/form", data={"tags": ["red", "blue"]}
    )
    env = builder.get_environ()

    def start_response(status, headers, exc_info=None):
        pass

    list(app(env, start_response))
    assert captured["data"]["tags"] == ["red", "blue"]


def test_django_nested_re_path_uses_the_runtime_resolver_key() -> None:
    from django.http import HttpResponse
    from django.urls import include, re_path, resolve

    def view(request, item_id):
        _ = request, item_id
        return HttpResponse("ok")

    view.__doc__ = """summary: item
parameters:
- name: item_id
  in: path
  required: true
  schema:
    type: string
responses:
  "200":
    description: OK
"""
    child_patterns = [re_path(r"^items/(?P<item_id>\d+)/$", view)]
    urlconf = types.ModuleType("apiman_test_nested_urls")
    urlconf.urlpatterns = [re_path(r"^api/", include((child_patterns, "child")))]

    apiman = DjangoApiman()
    for pattern in urlconf.urlpatterns:
        apiman._load_pattern_specification(pattern)
    apiman._load_specification()
    match = resolve("/api/items/7/", urlconf=urlconf)
    request_key = "/" + apiman._covert_path_rule(apiman._normalize_route(match.route))
    request = types.SimpleNamespace(resolver_match=match, method="GET")

    assert request_key in apiman.specification["paths"]
    assert apiman.get_request_schema(request)["path"]


OK = {"200": {"description": "OK"}}
QUERY = {
    "parameters": [
        {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}}
    ],
    "responses": OK,
}


def _body(media_type: str, schema: dict, required: bool = False) -> dict:
    return {
        "requestBody": {
            "required": required,
            "content": {media_type: {"schema": schema}},
        },
        "responses": OK,
    }


UPLOAD = _body(
    "multipart/form-data",
    {
        "type": "object",
        "properties": {
            "n": {"type": "string"},
            "f": {"type": "string", "format": "binary"},
        },
        "required": ["n", "f"],
    },
)


def _starlette_client(specification: dict, path: str, methods: list[str], mounts=()):
    apiman = StarletteApiman()

    @apiman.from_dict(specification)
    async def endpoint(request):
        try:
            await apiman.async_validate_request(request)
        except ValidationError as e:
            return PlainTextResponse(str(e), 400)
        return PlainTextResponse("ok")

    routes: list = [Route(path, endpoint, methods=methods)]
    for mount in mounts:
        routes = [Mount(mount, routes=routes)]
    app = Starlette(routes=routes)
    apiman.init_app(app)
    return apiman, app


@pytest.mark.parametrize("root_path", ["", "/proxy"])
@pytest.mark.parametrize("mounts", [(), ("/api",), ("/api", "/v{version:int}")])
def test_starlette_validates_mounted_routes(mounts, root_path) -> None:
    # The inner path repeats the mount prefix to catch ambiguous path handling.
    apiman, app = _starlette_client(QUERY, "/api/{id:int}", ["GET"], mounts)
    client = TestClient(app, root_path=root_path)
    url = "".join(reversed(mounts)).replace("{version:int}", "1") + "/api/7"
    if not StarletteApiman.MOUNT_STRIPS_PATH:
        # Newer Starlette versions follow ASGI: path includes root_path.
        url = root_path + url

    assert client.get(url).status_code == 400
    assert client.get(url, params={"q": "a"}).status_code == 200
    template = "".join(reversed(mounts)).replace(":int", "") + "/api/{id}"
    assert list(apiman.specification["paths"]) == [template]


def test_starlette_upload_and_unframed_body() -> None:
    _, app = _starlette_client(UPLOAD, "/x", ["POST"])
    client = TestClient(app)
    assert client.post("/x", data={"n": "a"}, files={"f": b"x"}).status_code == 200
    assert client.post("/x", files={"n": b"x"}).status_code == 400

    schema = {"type": "object", "required": ["a"]}
    _, app = _starlette_client(_body("application/json", schema), "/x", ["POST"])

    async def send(content_type: bytes, body: bytes) -> int:
        # HTTP/2 servers may provide neither content-length nor
        # transfer-encoding.
        status = []
        scope = {
            "type": "http",
            "http_version": "2",
            "method": "POST",
            "path": "/x",
            "root_path": "",
            "headers": [(b"content-type", content_type)],
            "query_string": b"",
        }

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def respond(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])

        await app(scope, receive, respond)
        return status[0]

    assert asyncio.run(send(b"application/json", b'{"a": 1}')) == 200
    assert asyncio.run(send(b"application/json", b"{}")) == 400
    assert asyncio.run(send(b"text/plain", b"{}")) == 400
    assert asyncio.run(send(b"text/plain", b"")) == 200
    assert asyncio.run(send(b"application/json", b"")) == 200


def _flask_client(specification: dict, rule: str = "/x", methods=("POST",)):
    app = Flask(__name__)
    apiman = FlaskApiman()
    apiman.init_app(app)

    @app.route(rule, methods=list(methods))
    @apiman.from_dict(specification)
    def endpoint(**_):
        try:
            apiman.validate_request(flask_request)
        except ValidationError as e:
            return str(e), 400
        return "ok"

    return app.test_client()


def test_flask_upload_and_optional_body() -> None:
    client = _flask_client(UPLOAD)
    upload = {"n": "a", "f": (io.BytesIO(b"x"), "a.txt")}
    assert client.post("/x", data=upload).status_code == 200
    unselected = {"n": "a", "f": (io.BytesIO(b""), "")}
    assert client.post("/x", data=unselected).status_code == 400

    client = _flask_client(_body("application/json", {"type": "object"}))
    assert client.post("/x", content_type="application/json").status_code == 200
    assert client.post("/x", data="[]").status_code == 400
    chunked = {"Transfer-Encoding": "chunked"}
    response = client.post(
        "/x",
        input_stream=io.BytesIO(b"[]"),
        content_type="text/plain",
        headers=chunked,
    )
    assert response.status_code == 400


def test_flask_converted_path_values_are_validated_as_strings() -> None:
    specification = {
        "parameters": [
            {
                "name": "id",
                "in": "path",
                "required": True,
                "schema": {"type": "string", "format": "uuid"},
            }
        ],
        "responses": OK,
    }
    client = _flask_client(specification, "/x/<uuid:id>", ["GET"])
    assert client.get(f"/x/{uuid.uuid4()}").status_code == 200


def test_flask_views_sharing_a_path_are_both_documented() -> None:
    app = Flask(__name__)
    apiman = FlaskApiman()
    apiman.init_app(app)
    for method in ("get", "post"):
        view = apiman.from_dict({method: {"responses": OK}})(lambda: "ok")
        app.add_url_rule("/y", method, view, methods=[method.upper()])

    assert set(apiman.load_specification()["paths"]["/y"]) == {"get", "post"}


def _bottle_client(specification: dict) -> WebTestApp:
    app = Bottle()
    apiman = BottleApiman()
    apiman.init_app(app)

    @app.route("/x", method="POST")
    @apiman.from_dict(specification)
    def endpoint():
        try:
            apiman.validate_request(bottle_request)
        except ValidationError as e:
            return HTTPResponse(str(e), 400)
        return "ok"

    return WebTestApp(app)


def test_bottle_structured_json_and_upload() -> None:
    client = _bottle_client(_body("application/json", {"type": "object"}, True))
    headers = {"Content-Type": "application/problem+json"}
    assert client.post("/x", b"{}", headers).status_code == 200
    assert client.post("/x", b"[]", headers, status=400)
    assert client.post("/x", b"{", headers, status=400)

    client = _bottle_client(UPLOAD)
    files = [("f", "a.txt", b"x")]
    assert client.post("/x", {"n": "a"}, upload_files=files).status_code == 200
    client.post("/x", {}, upload_files=files, status=400)


def test_falcon_docs_content_type_and_optional_body() -> None:
    app = FalconApp()
    apiman = FalconApiman()
    apiman.init_app(app)

    class Resource:
        def on_post(self, req, resp):
            try:
                apiman.validate_request(req)
            except ValidationError:
                resp.status = "400 Bad Request"

    apiman.from_dict(_body("application/json", {"type": "object"}))(Resource.on_post)
    app.add_route("/x", Resource())
    client = falcon_testing.TestClient(app)

    for url in (apiman.swagger_url, apiman.redoc_url):
        content_type = client.simulate_get(url).headers["content-type"]
        assert content_type.startswith("text/html")
    assert client.simulate_post("/x").status_code == 200
    assert client.simulate_post("/x", json=[]).status_code == 400
    plain = {"Content-Type": "text/plain"}
    assert client.simulate_post("/x", body="{}", headers=plain).status_code == 400


def test_falcon_asgi_body_validation() -> None:
    app = FalconASGIApp()
    apiman = FalconApiman()
    apiman.init_app(app)

    class Resource:
        async def on_post(self, req, resp):
            try:
                await apiman.async_validate_request(req)
            except ValidationError:
                resp.status = "400 Bad Request"

    apiman.from_dict(_body("application/json", {"type": "object"}))(Resource.on_post)
    app.add_route("/x", Resource())

    async def run() -> list[int]:
        async with falcon_testing.ASGIConductor(app) as client:
            json_type = {"Content-Type": "application/json"}
            results = [
                await client.simulate_post("/x"),
                await client.simulate_post("/x", headers=json_type),
                await client.simulate_post("/x", json={}),
                await client.simulate_post("/x", json=[]),
            ]
            return [result.status_code for result in results]

    assert asyncio.run(run()) == [200, 200, 200, 400]


def test_tornado_upload_values() -> None:
    upload = types.SimpleNamespace(filename="a.txt")
    empty = types.SimpleNamespace(filename="")
    request = types.SimpleNamespace(
        body_arguments={"n": [b"a", b"b"]}, files={"f": [upload], "g": [empty]}
    )
    handler = types.SimpleNamespace(request=request)

    data = TornadoApiman().get_request_data(handler, "form")
    assert data == {"n": ["a", "b"], "f": "a.txt"}


DJANGO_SCRIPT = """
import sys, types
from django.conf import settings

urls = types.ModuleType("probe_urls")
urls.urlpatterns = []
sys.modules["probe_urls"] = urls
settings.configure(
    ROOT_URLCONF="probe_urls",
    ALLOWED_HOSTS=["*"],
    MIDDLEWARE=["apiman.django.Middleware"],
    SECRET_KEY="x",
    APIMAN_TEMPLATE=sys.argv[1],
)
import django
django.setup()
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import Client
from django.urls import path
from django.views import View
from jsonschema_rs import ValidationError
from apiman.django import apiman

OK = {"200": {"description": "OK"}}
schema = {"type": "object", "required": ["f"],
          "properties": {"f": {"type": "string", "format": "binary"}}}
content = {"multipart/form-data": {"schema": schema}}

@apiman.from_dict({"requestBody": {"content": content}, "responses": OK})
def upload(request):
    try:
        apiman.validate_request(request)
    except ValidationError:
        return HttpResponse(status=400)
    return HttpResponse("ok")

class Undocumented(View):
    def get(self, request):
        return HttpResponse("ok")

urls.urlpatterns += [path("f", upload), path("c", Undocumented.as_view())]
client = Client()
assert client.get("/apiman/swagger/?a=1").status_code == 200
assert client.post("/f", {"f": SimpleUploadedFile("a.txt", b"x")}).status_code == 200
assert client.post("/f", {"n": "x"}).status_code == 400
assert client.post("/f").status_code == 400
assert client.get("/f").status_code == 200
assert client.post("/f", "x", content_type="text/plain").status_code == 400
assert list(apiman.specification["paths"]) == ["/f"]
assert apiman.specification["info"]["title"] == "Custom"
apiman.validate_specification()
"""


def test_django_documents_and_uploads(tmp_path) -> None:
    # Django settings are process-global, so use a separate interpreter.
    template = tmp_path / "openapi.yml"
    template.write_text(
        "openapi: 3.0.3\ninfo: {title: Custom, version: '1'}\npaths: {}\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", DJANGO_SCRIPT, str(template)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
