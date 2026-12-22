import re
import typing

from jinja2 import Template
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Match, Mount, Route

from .base import Apiman as _Apiman


class Apiman(_Apiman):
    """Starlette extention

    >>> app = Starlette()
    >>> apiman = Apiman(
    ...     template="./examples/docs/cat_template.yml",
    ... )
    >>> apiman.init_app(app)
    >>> apiman.add_schema(
    ...     "Cat",
    ...     {
    ...         "properties": {
    ...             "id": {"description": "global unique", "type": "integer"},
    ...             "name": {"type": "string"},
    ...             "age": {"type": "integer"},
    ...         },
    ...         "type": "object",
    ...     },
    ... )
    >>> @app.route("/cats/", methods=["GET"])
    ... @apiman.from_file("./examples/docs/cats_get.yml")
    ... def list_cats(req: Request):
    ...     return JSONResponse(list(CATS.values()))
    """

    PATH_CONVERTOR_REGEX = re.compile(r"\{(\w+):\w+\}")
    # Older Starlette versions strip the mount prefix from scope["path"].
    MOUNT_STRIPS_PATH = (
        "path"
        in Mount("/m", routes=[]).matches(
            {"type": "http", "path": "/m/x", "root_path": ""}
        )[1]
    )

    def init_app(self, app: Starlette):
        self._app = app
        # Starlette 1.0 removed on_event; requests load the specification lazily.
        if hasattr(app, "on_event"):
            app.on_event("startup")(lambda: self.load_specification(app))

        if self.swagger_template and self.swagger_url:
            swagger_html = Template(open(self.swagger_template).read()).render(
                self.config
            )
            self.route(app, self.swagger_url, lambda _: HTMLResponse(swagger_html))
        if self.redoc_template and self.redoc_url:
            redoc_html = Template(open(self.redoc_template).read()).render(self.config)
            self.route(app, self.redoc_url, lambda _: HTMLResponse(redoc_html))
        if self.specification_url:
            self.route(
                app,
                self.specification_url,
                lambda _: JSONResponse(self.load_specification(app)),
            )
        self.router = app.router

    def get_request_schema(self, request: Request) -> dict:
        if hasattr(self, "_app"):
            self.load_specification(self._app)
        path = self._match_route_path(self.router.routes, self._root_scope(request))
        if not path:
            path = getattr(request.scope.get("route"), "path", "")
        return self._get_path_schema(
            self._covert_path_rule(path), request.method.lower()
        )

    def _root_scope(self, request: Request) -> dict[str, typing.Any]:
        """Undo the scope changes made by mounts the request went through."""
        scope = dict(request.scope)
        root_path = scope.get("root_path", "")
        app_root_path = scope.get("app_root_path", root_path)
        if self.MOUNT_STRIPS_PATH:
            scope["path"] = root_path[len(app_root_path) :] + scope["path"]
        scope["root_path"] = app_root_path
        scope["path_params"] = {}
        return scope

    def _match_route_path(
        self, routes: typing.Iterable[typing.Any], scope: dict[str, typing.Any]
    ) -> str:
        """Return the full path template, e.g. "/api/cats/{id}/"."""
        partial = ""
        for route in routes:
            match, child_scope = route.matches(scope)
            if match is Match.NONE:
                continue
            path = getattr(route, "path", "")
            if isinstance(route, Mount):
                sub_path = self._match_route_path(
                    route.routes or [], {**scope, **child_scope}
                )
                return path + sub_path if sub_path else ""
            if match is Match.FULL:
                return path
            partial = partial or path
        return partial

    _UNREAD = object()

    def _cached_request_value(self, request: Request, name: str) -> typing.Any:
        # Starlette only populates these private cache attributes after the
        # matching async accessor (request.json()/.form()/.body()) has been
        # awaited at least once. Reading them before that silently returns a
        # falsy default and drops the request body from validation, so fail
        # loudly instead when the body was never actually read.
        value = getattr(request, name, self._UNREAD)
        if value is self._UNREAD or (name == "_form" and value is None):
            raise RuntimeError(
                f"Starlette request body ({name!r}) was not read before "
                "validation. Use `await apiman.async_validate_request(request)` "
                "instead of the sync `validate_request` for routes with a "
                "JSON/form/XML body."
            )
        return value

    def get_request_data(self, request: Request, k: str) -> typing.Any:
        if k == "query":
            return self._collect_values(
                (key, [value]) for key, value in request.query_params.multi_items()
            )
        elif k == "path":
            return request.path_params
        elif k == "cookie":
            return request.cookies
        elif k == "header":
            return {key.lower(): value for key, value in request.headers.items()}
        elif k == "json":
            return self._cached_request_value(request, "_json")
        elif k == "form":
            form = self._cached_request_value(request, "_form")
            values = []
            for key, value in form.multi_items():
                if isinstance(value, UploadFile):
                    if not value.filename:
                        continue
                    value = value.filename
                values.append((key, [value]))
            return self._collect_values(values)
        elif k == "xml":
            return self.xmltodict(self._cached_request_value(request, "_body"))
        else:
            return {}

    async def async_get_request_data(self, request: Request, k: str) -> typing.Any:
        if k == "json":
            await request.json()
        elif k == "form":
            await request.form()
        elif k == "xml":
            await request.body()

        return self.get_request_data(request, k)

    def has_request_body(self, request: Request, location: str) -> bool:
        declared = self._declares_body(
            request.headers.get("content-length"),
            request.headers.get("transfer-encoding"),
        )
        if declared is not None:
            return declared
        body = getattr(request, "_body", None)
        if body is not None:
            return bool(body)
        form = getattr(request, "_form", None)
        if form is not None:
            return bool(form)
        # Nothing was read yet: let get_request_data report it for a body that
        # has to be validated.
        return self._is_body_location(location)

    async def async_has_request_body(self, request: Request, location: str) -> bool:
        framed = self._declares_body(
            request.headers.get("content-length"),
            request.headers.get("transfer-encoding"),
        )
        if framed is None and getattr(request, "_form", None) is None:
            # HTTP/2 bodies may have no framing headers, so only reading tells.
            await request.body()
        return self.has_request_body(request, location)

    def load_specification(
        self,
        app: typing.Optional[Starlette] = None,
        mount: typing.Optional[Mount] = None,
        base_path="",
    ) -> dict:
        app = app or self._app
        if not self.loaded:
            for route in mount.routes if mount else app.routes:
                if isinstance(route, Mount) and route.routes:
                    self.loaded = False
                    self.load_specification(
                        app, mount=route, base_path=base_path + route.path
                    )
                elif isinstance(route, Route):
                    if not route.include_in_schema:
                        continue

                    if isinstance(route.endpoint, type):  # for endpoint class
                        # load from endpoint class
                        specification = self.parse(route.endpoint)
                        if specification:
                            self.add_path(base_path + route.path, specification)
                        # load from single method
                        for method in self.HTTP_METHODS:
                            func = getattr(route.endpoint, method, None)
                            if func:
                                specification = self.parse(func)
                                if specification:
                                    self.add_path(
                                        base_path + route.path,
                                        specification,
                                        method=method,
                                    )
                    else:  # for endpoint function
                        specification = self.parse(route.endpoint)
                        if specification:
                            if (
                                set(specification.keys()) & self.HTTP_METHODS
                            ):  # multi method description
                                self.add_path(base_path + route.path, specification)
                            elif route.methods:
                                for method in route.methods:
                                    if method.lower() in self.HTTP_METHODS:
                                        self.add_path(
                                            base_path + route.path,
                                            specification,
                                            method=method,
                                        )

            return self._load_specification()
        else:
            return self.specification

    def add_path(
        self, path: str, specification: dict, method: typing.Optional[str] = None
    ):
        return super().add_path(
            self._covert_path_rule(path), specification, method=method
        )

    def _covert_path_rule(self, path: str) -> str:
        # covert starlette path convertors, eg "/path/{id:int}" to "/path/{id}"
        return self.PATH_CONVERTOR_REGEX.sub(r"{\1}", path)

    def route(self, app: Starlette, url: str, func: typing.Callable):
        app.add_route(url, func, methods=["GET"], include_in_schema=False)


Extension = Apiman
