import copy
import json
import os
import typing
from collections import OrderedDict
from email.message import Message
from urllib.parse import unquote

import jsonschema_rs
import xmltodict
import yaml

import apiman


def _build_validator(schema: typing.Any) -> typing.Any:
    # jsonschema-rs ignores ``format`` by default for recent JSON Schema drafts.
    return jsonschema_rs.validator_for(schema, validate_formats=True)


class _RequestSchema(dict):
    """Self-contained request schema that compiles its validator only once."""

    _validator: typing.Any = None

    @property
    def validator(self) -> typing.Any:
        if self._validator is None:
            self._validator = _build_validator(self)
        return self._validator


class Apiman:
    HTTP_METHODS = {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "head",
        "options",
        "trace",
    }
    SPECIFICATION_FILE = "__spec_file__"
    SPECIFICATION_YAML = "__spec_yaml__"
    SPECIFICATION_DICT = "__spec_dict__"
    STATIC_DIR = f"{getattr(apiman, '__path__')[0]}/static/"
    VALIDATE_REQUEST_CONTENT_TYPES = {
        "json": ("application/json",),
        "xml": ("application/xml", "text/xml"),
        "form": ("application/x-www-form-urlencoded", "multipart/form-data"),
    }
    OPENAPI2_PARAMETER_SCHEMA_KEYS = {
        "type",
        "format",
        "items",
        "collectionFormat",
        "default",
        "maximum",
        "exclusiveMaximum",
        "minimum",
        "exclusiveMinimum",
        "maxLength",
        "minLength",
        "pattern",
        "maxItems",
        "minItems",
        "uniqueItems",
        "enum",
        "multipleOf",
    }
    BODY_REQUIRED_KEY = "__body_required__"
    BODY_MEDIA_TYPES_KEY = "__body_media_types__"
    PARAMETER_LOCATIONS = ("query", "header", "path", "cookie")
    REFS_KEY = "x-apiman-refs"

    def __init__(
        self,
        title="OpenAPI Document",
        specification_url="/apiman/specification/",
        swagger_url="/apiman/swagger/",
        redoc_url="/apiman/redoc/",
        swagger_template=os.path.join(STATIC_DIR, "swagger.html"),
        redoc_template=os.path.join(STATIC_DIR, "redoc.html"),
        template=os.path.join(STATIC_DIR, "template.yaml"),
    ):
        self.title = title
        self.specification_url = specification_url
        self.swagger_url = swagger_url
        self.redoc_url = redoc_url
        self.swagger_template = swagger_template
        self.redoc_template = redoc_template
        self.specification = self.load_file(template)
        self.loaded = False
        self._path_schemas: dict[
            str, dict[str, typing.Any]
        ] = {}  # {"{path}_{method}": {schema}}

    @property
    def config(self) -> dict[str, str]:
        return {
            "title": self.title,
            "specification_url": self.specification_url,
            "swagger_url": self.swagger_url,
            "redoc_url": self.redoc_url,
            "swagger_template": self.swagger_template,
            "redoc_template": self.redoc_template,
        }

    @property
    def version(self) -> tuple[int, ...]:
        _version = self.specification.get("swagger") or self.specification.get(
            "openapi"
        )
        assert _version, "Wrong API specification format"
        return tuple(map(int, _version.split(".")))

    def _load_specification(self) -> dict:
        if not self.loaded:
            self.loaded = True
        return self.specification

    def reset(self) -> None:
        """Mark collected routes and compiled validation schemas as stale."""
        self.loaded = False
        self._path_schemas.clear()

    def reload(self, *args: typing.Any, **kwargs: typing.Any) -> dict:
        """Reset internal caches and collect the specification again.

        Framework adapters expose ``load_specification`` with their native app
        argument. ``reload`` keeps that signature flexible so adapters can call
        it safely after routes or schemas change.
        """
        self.reset()
        load_specification = getattr(self, "load_specification", None)
        if callable(load_specification):
            return load_specification(*args, **kwargs)
        return self._load_specification()

    def _invalidate_schema_cache(self) -> None:
        self._path_schemas.clear()

    def get_by_ref(self, ref: str) -> typing.Any:
        data = self.specification
        for k in ref.split("/"):
            if k == "#":
                continue
            # e.g. "#/paths/~1items" -> "/items"
            k = unquote(k).replace("~1", "/").replace("~0", "~")
            if isinstance(data, list) and k.isdigit() and int(k) < len(data):
                data = data[int(k)]
            elif isinstance(data, dict) and k in data:
                data = data[k]
            else:
                raise ValueError(f"Wrong ref: {ref}")

        return data

    def expand_specification(self, obj: typing.Any) -> typing.Any:
        """Return ``obj`` with its outermost references replaced by their targets."""
        if isinstance(obj, dict):
            if isinstance(obj.get("$ref"), str):
                return self.get_by_ref(obj["$ref"])
            return {k: self.expand_specification(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.expand_specification(o) for o in obj]
        return obj

    def _resolve_object(self, obj: dict[str, typing.Any]) -> dict[str, typing.Any]:
        """Follow a reference to a parameter or request body object."""
        seen = set()
        while isinstance(obj.get("$ref"), str):
            ref = obj["$ref"]
            if ref in seen:
                raise ValueError(f"Circular ref: {ref}")
            seen.add(ref)
            obj = self.get_by_ref(ref)
        return obj

    def _bundle_refs(self, schema: typing.Any) -> typing.Any:
        """Copy ``schema`` together with every document reference it reaches.

        The copy can be compiled on its own, supports recursive schemas, and
        leaves the published specification untouched.
        """
        names: dict[str, str] = {}
        definitions: dict[str, typing.Any] = {}

        def rewrite(node: typing.Any) -> typing.Any:
            if isinstance(node, list):
                return [rewrite(item) for item in node]
            if not isinstance(node, dict):
                return node
            result = {key: rewrite(value) for key, value in node.items()}
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#"):
                if ref not in names:
                    # Register the name first so recursive schemas terminate.
                    names[ref] = f"ref{len(names)}"
                    definitions[names[ref]] = rewrite(self.get_by_ref(ref))
                result["$ref"] = f"#/{self.REFS_KEY}/{names[ref]}"
            return result

        bundled = rewrite(schema)
        if not isinstance(bundled, dict):
            return bundled
        if definitions:
            bundled[self.REFS_KEY] = definitions
        return _RequestSchema(bundled)

    def validate_specification(self, schema_path=""):
        if not schema_path:
            if self.version[0] == 2:
                schema_path = os.path.join(self.STATIC_DIR, "openapi2_schema.json")
            elif self.version[:2] == (3, 0):
                schema_path = os.path.join(self.STATIC_DIR, "openapi3.0_schema.yaml")
            elif self.version[:2] == (3, 1):
                schema_path = os.path.join(self.STATIC_DIR, "openapi3.1_schema.yaml")
            else:
                raise ValueError(
                    f"Unsupported OpenAPI specification version: {self.version}"
                )

        _build_validator(self.load_file(schema_path)).validate(self.specification)

    def add_schema(self, name: str, definition: dict[str, typing.Any]):
        if self.version[0] > 2:
            if "components" not in self.specification:
                self.specification["components"] = {}
            if "schemas" not in self.specification["components"]:
                self.specification["components"]["schemas"] = {}
            self.specification["components"]["schemas"][name] = definition
        else:
            if "definitions" not in self.specification:
                self.specification["definitions"] = {}
            self.specification["definitions"][name] = definition
        self.reset()

    def add_path(
        self, path: str, specification: dict, method: typing.Optional[str] = None
    ):
        if "paths" not in self.specification:
            self.specification["paths"] = {}
        if path not in self.specification["paths"]:
            self.specification["paths"][path] = {}

        if method:
            self.specification["paths"][path][method.lower()] = specification
        else:
            # Views may share a path while serving different methods.
            self.specification["paths"][path].update(specification)
        self.reset()

    def _get_operation_parameters(
        self, path: str, method: str
    ) -> list[dict[str, typing.Any]]:
        path_item = self.specification["paths"][path]
        operation = path_item[method]
        # Operation-level parameters override path-level parameters with the
        # same name+location per the OpenAPI spec, so later entries must win.
        parameters: dict[tuple, dict[str, typing.Any]] = {}
        for d in path_item.get("parameters", []):
            d = self._resolve_object(d)
            parameters[self._parameter_identity(d)] = d
        for d in operation.get("parameters", []):
            d = self._resolve_object(d)
            parameters[self._parameter_identity(d)] = d
        return list(parameters.values())

    def _parameter_identity(
        self, parameter: dict[str, typing.Any]
    ) -> tuple[typing.Any, typing.Any]:
        location = parameter.get("in")
        name = parameter.get("name")
        if location == "header" and isinstance(name, str):
            # e.g. ("X-Token", "header") -> ("x-token", "header")
            name = name.lower()
        return name, location

    def _parameter_schema(
        self, parameter: dict[str, typing.Any]
    ) -> typing.Optional[dict[str, typing.Any]]:
        if self.version[0] > 2:
            if "schema" not in parameter:
                return None
            return parameter["schema"]

        schema = {
            key: copy.deepcopy(parameter[key])
            for key in self.OPENAPI2_PARAMETER_SCHEMA_KEYS
            if key in parameter
        }
        if not schema:
            return None
        schema.pop("collectionFormat", None)
        if schema.get("type") == "file":
            # OpenAPI 2 file fields are validated by their file name.
            schema["type"] = "string"
        return schema

    def _parameter_name(self, parameter: dict[str, typing.Any]) -> str:
        name = parameter["name"]
        if parameter.get("in") == "header":
            return name.lower()
        return name

    def _add_parameter_schema(
        self,
        target_schema: dict[str, typing.Any],
        parameter: dict[str, typing.Any],
    ) -> None:
        parameter_schema = self._parameter_schema(parameter)
        if parameter_schema is None:
            return
        name = self._parameter_name(parameter)
        target_schema["properties"][name] = parameter_schema
        if parameter.get("required", False) and name not in target_schema["required"]:
            target_schema["required"].append(name)

    def _normalize_media_type(self, content_type: str) -> str:
        message = Message()
        message["content-type"] = content_type or ""
        return message.get_content_type().lower()

    def _media_type_location(self, media_type: str) -> typing.Optional[str]:
        media_type = self._normalize_media_type(media_type)
        if media_type == "application/json" or media_type.endswith("+json"):
            return "json"
        if media_type in ("application/xml", "text/xml") or media_type.endswith("+xml"):
            return "xml"
        for location, media_types in self.VALIDATE_REQUEST_CONTENT_TYPES.items():
            if media_type in media_types:
                return location
        return None

    def _media_type_rank(self, expected: str, actual: str) -> int:
        """Return how specifically ``expected`` matches ``actual``; 0 is no match."""
        expected = self._normalize_media_type(expected)
        if actual == expected:
            return 4
        # e.g. application/json also describes application/problem+json
        if expected == "application/json" and actual.endswith("+json"):
            return 3
        if expected in ("application/xml", "text/xml") and actual.endswith("+xml"):
            return 3
        if expected == "*/*":
            return 1
        if expected.endswith("/*") and actual.startswith(expected[:-1]):
            return 2
        return 0

    def _openapi2_consumes(self, path: str, method: str) -> list[str]:
        operation = self.specification["paths"][path][method]
        return list(
            operation.get("consumes") or self.specification.get("consumes") or []
        )

    def _is_body_location(self, location: str) -> bool:
        return location in self.VALIDATE_REQUEST_CONTENT_TYPES

    def _get_path_schema(self, path: str, method: str):
        method = method.lower()
        cache_key = f"{path}_{method}"
        if cache_key in self._path_schemas:
            return self._path_schemas[cache_key]

        schema: dict[str, typing.Any] = {
            "query": {},
            "header": {},
            "path": {},
            "cookie": {},
            self.BODY_REQUIRED_KEY: False,
            # Keep each media type paired with its own schema, e.g.
            # [("application/json", schema_a), ("application/problem+json", schema_b)]
            self.BODY_MEDIA_TYPES_KEY: [],
        }
        if (
            "paths" not in self.specification
            or path not in self.specification["paths"]
            or method not in self.specification["paths"][path]
        ):
            return schema
        # parameters
        base_schema: dict[str, typing.Any] = {
            "type": "object",
            "properties": {},
            "required": [],
        }
        query_schema = copy.deepcopy(base_schema)
        header_schema = copy.deepcopy(base_schema)
        path_schema = copy.deepcopy(base_schema)
        cookie_schema = copy.deepcopy(base_schema)
        form_schema = copy.deepcopy(base_schema)
        for d in self._get_operation_parameters(path, method):
            if d.get("in") == "query":
                _schema = query_schema
            elif d.get("in") == "header":
                _schema = header_schema
            elif d.get("in") == "path":
                _schema = path_schema
            elif d.get("in") == "cookie":
                _schema = cookie_schema
            elif d.get("in") == "formData":
                _schema = form_schema
            elif self.version[0] <= 2 and d.get("in") == "body" and "schema" in d:
                schema[self.BODY_REQUIRED_KEY] = d.get("required", False)
                body_schema = self._bundle_refs(d["schema"])
                schema[self.BODY_MEDIA_TYPES_KEY] = [
                    (media_type, body_schema)
                    for media_type in self._openapi2_consumes(path, method)
                    or self.VALIDATE_REQUEST_CONTENT_TYPES["json"]
                ]
                continue
            else:
                continue
            self._add_parameter_schema(_schema, d)
        for k, s in (
            ("query", query_schema),
            ("header", header_schema),
            ("path", path_schema),
            ("cookie", cookie_schema),
        ):
            if s["properties"]:
                schema[k] = self._bundle_refs(s)
        if form_schema["properties"]:
            form_types = self.VALIDATE_REQUEST_CONTENT_TYPES["form"]
            body_schema = self._bundle_refs(form_schema)
            schema[self.BODY_REQUIRED_KEY] = bool(form_schema["required"])
            schema[self.BODY_MEDIA_TYPES_KEY] = [
                (media_type, body_schema)
                for media_type in [
                    media_type
                    for media_type in self._openapi2_consumes(path, method)
                    if self._media_type_location(media_type) == "form"
                ]
                or form_types
            ]
        # request body
        if self.version[0] > 2:
            request_body = self.specification["paths"][path][method].get(
                "requestBody", {}
            )
            request_body = self._resolve_object(request_body)
            content = request_body.get("content") or {}
            if content:
                schema[self.BODY_REQUIRED_KEY] = request_body.get("required", False)
            schema[self.BODY_MEDIA_TYPES_KEY] = [
                (media_type, self._bundle_refs((media_schema or {}).get("schema", {})))
                for media_type, media_schema in content.items()
            ]
        self._path_schemas[cache_key] = schema
        return schema

    def get_request_data(self, request: typing.Any, k: str) -> typing.Any:
        pass

    async def async_get_request_data(self, request: typing.Any, k: str) -> typing.Any:
        return self.get_request_data(request, k)

    def get_request_schema(self, request: typing.Any) -> dict:
        raise NotImplementedError

    def get_request_content_type(self, request: typing.Any) -> str:
        return request.headers.get("Content-Type", "") or request.headers.get(
            "content-type", ""
        )

    def has_request_body(self, request: typing.Any, location: str) -> bool:
        """Return whether the transport contains a body for ``location``.

        The small generic request object used by embedders and tests can expose
        a ``data`` mapping. Framework adapters override this method where body
        presence is represented by raw bytes or a content-length field.
        """
        data = getattr(request, "data", None)
        if isinstance(data, dict):
            return location in data
        body = getattr(request, "body", None)
        if body is not None and not callable(body):
            return bool(body)
        return False

    async def async_has_request_body(self, request: typing.Any, location: str) -> bool:
        return self.has_request_body(request, location)

    @staticmethod
    def _declares_body(
        content_length: typing.Union[str, int, None],
        transfer_encoding: typing.Optional[str],
    ) -> typing.Optional[bool]:
        """Read body presence from HTTP framing; ``None`` means it is unknown."""
        if transfer_encoding:
            return True
        try:
            return int(content_length) > 0  # type: ignore
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _collect_values(
        *groups: typing.Iterable[tuple[str, list[typing.Any]]],
    ) -> dict[str, typing.Any]:
        # e.g. [("tag", ["red", "blue"]), ("name", ["a"])]
        #   -> {"tag": ["red", "blue"], "name": "a"}
        collected: dict[str, list[typing.Any]] = {}
        for group in groups:
            for key, values in group:
                collected.setdefault(key, []).extend(values)
        return {
            key: values if len(values) > 1 else values[0]
            for key, values in collected.items()
            if values
        }

    def _resolve_bundled(
        self, schema: typing.Any, root: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        seen = set()
        while isinstance(schema, dict) and isinstance(schema.get("$ref"), str):
            ref = schema["$ref"]
            name = ref.rsplit("/", 1)[-1]
            if ref in seen or name not in root.get(self.REFS_KEY, {}):
                break
            seen.add(ref)
            schema = root[self.REFS_KEY][name]
        return schema if isinstance(schema, dict) else {}

    def _normalize_request_data(
        self, location: str, data: typing.Any, schema: dict[str, typing.Any]
    ) -> typing.Any:
        if location == "header" and isinstance(data, dict):
            data = {str(key).lower(): value for key, value in data.items()}
        elif location == "path" and isinstance(data, dict):
            # e.g. Flask's <uuid:id> yields a UUID object
            data = {
                key: value
                if value is None or isinstance(value, (str, int, float, list, dict))
                else str(value)
                for key, value in data.items()
            }

        # JSON has native arrays, so only text transports need coercion.
        if location == "json" or not isinstance(data, dict):
            return data
        root = schema
        schema = self._resolve_bundled(schema, root)
        properties = schema.get("properties", {})
        normalized = dict(data)
        for name, property_schema in properties.items():
            if name not in normalized:
                continue
            value = normalized[name]
            types = self._resolve_bundled(property_schema, root).get("type")
            types = types if isinstance(types, list) else [types]
            if "array" in types:
                if not isinstance(value, list) and "string" not in types:
                    # e.g. {"tags": "red"} -> {"tags": ["red"]}
                    normalized[name] = [value]
            elif isinstance(value, list) and len(value) == 1:
                # e.g. {"name": ["alice"]} -> {"name": "alice"}
                normalized[name] = value[0]
        return normalized

    def _match_body_schema(
        self,
        request: typing.Any,
        schema: dict[str, typing.Any],
        ignore: typing.Sequence[str],
    ) -> typing.Optional[tuple[bool, typing.Optional[str], typing.Any]]:
        """Select the body schema for the request's content type.

        Returns ``None`` without a body to check, otherwise
        ``(matched, location, body_schema)``. ``location`` is ``None`` for
        content types that APIMAN cannot parse.
        """
        declared = [
            (media_type, body_schema)
            for media_type, body_schema in schema.get(self.BODY_MEDIA_TYPES_KEY, [])
            if self._media_type_location(media_type) not in ignore
        ]
        actual = self._normalize_media_type(self.get_request_content_type(request))
        location = self._media_type_location(actual)
        if not declared or location in ignore:
            return None
        rank, body_schema = max(
            (
                (self._media_type_rank(media_type, actual), body_schema)
                for media_type, body_schema in declared
            ),
            key=lambda item: item[0],
        )
        return rank > 0, location, body_schema

    @staticmethod
    def _missing_body_error() -> jsonschema_rs.ValidationError:
        # The exception constructor changes between jsonschema-rs releases, so
        # start from an error raised by the library itself.
        message = "Miss body content"
        try:
            jsonschema_rs.validator_for(False).validate(None)
        except jsonschema_rs.ValidationError as e:
            e.message = message
            e.verbose_message = message
            e.args = (message,)
            return e.with_traceback(None)
        raise AssertionError("A false schema must reject every value")

    def _iter_parameter_schema(
        self, schema: dict[str, typing.Any], ignore: typing.Sequence[str]
    ) -> typing.Generator[tuple[str, dict], None, None]:
        for k in self.PARAMETER_LOCATIONS:
            if k not in ignore and schema.get(k):
                yield k, schema[k]

    def iter_request_schema(
        self, request: typing.Any, ignore: typing.Sequence[str] = tuple()
    ) -> typing.Generator[tuple[str, dict], None, None]:
        schema = self.get_request_schema(request)
        yield from self._iter_parameter_schema(schema, ignore)
        match = self._match_body_schema(request, schema, ignore)
        if match is None:
            return
        matched, location, body_schema = match
        if matched and location:
            yield location, body_schema
            return
        self._check_body_presence(schema, matched, self.has_request_body(request, ""))

    def _check_body_presence(
        self, schema: dict[str, typing.Any], matched: bool, has_body: bool
    ) -> None:
        rejected = not matched if has_body else schema.get(self.BODY_REQUIRED_KEY)
        if rejected:
            raise self._missing_body_error()

    def _validate_data(self, location: str, data: typing.Any, schema: typing.Any):
        if isinstance(schema, dict):
            data = self._normalize_request_data(location, data, schema)
        validator = (
            schema.validator
            if isinstance(schema, _RequestSchema)
            else _build_validator(schema)
        )
        validator.validate(data)

    def validate_request(
        self, request: typing.Any, ignore: typing.Sequence[str] = tuple()
    ):
        for k, s in self.iter_request_schema(request, ignore=ignore):
            if self._is_body_location(k) and not self.has_request_body(request, k):
                self._check_body_presence(self.get_request_schema(request), True, False)
                continue
            self._validate_data(k, self.get_request_data(request, k), s)

    async def async_validate_request(
        self, request: typing.Any, ignore: typing.Sequence[str] = tuple()
    ):
        schema = self.get_request_schema(request)
        for k, s in self._iter_parameter_schema(schema, ignore):
            self._validate_data(k, await self.async_get_request_data(request, k), s)

        match = self._match_body_schema(request, schema, ignore)
        if match is None:
            return
        matched, location, body_schema = match
        parsed_location = (location or "") if matched else ""
        has_body = await self.async_has_request_body(request, parsed_location)
        self._check_body_presence(schema, matched, has_body)
        if has_body and parsed_location:
            data = await self.async_get_request_data(request, parsed_location)
            self._validate_data(parsed_location, data, body_schema)

    def from_file(self, file_path: str) -> typing.Callable:
        def decorator(func: typing.Callable) -> typing.Callable:
            setattr(func, self.SPECIFICATION_FILE, file_path)
            return func

        return decorator

    def from_yaml(self, content: str) -> typing.Callable:
        def decorator(func: typing.Callable) -> typing.Callable:
            setattr(func, self.SPECIFICATION_YAML, content)
            return func

        return decorator

    def from_dict(self, content: dict) -> typing.Callable:
        def decorator(func: typing.Callable) -> typing.Callable:
            setattr(func, self.SPECIFICATION_DICT, content)
            return func

        return decorator

    def parse(self, func: typing.Callable) -> dict[str, typing.Any]:
        specification = {}
        if func.__doc__:
            try:
                specification = yaml.safe_load(func.__doc__.split("---")[-1])
            except yaml.error.YAMLError:
                specification = {}
            if not isinstance(specification, dict):
                specification = {}
        if specification:
            return specification
        elif hasattr(func, self.SPECIFICATION_YAML):
            return yaml.safe_load(getattr(func, self.SPECIFICATION_YAML))
        elif hasattr(func, self.SPECIFICATION_DICT):
            return getattr(func, self.SPECIFICATION_DICT)
        elif hasattr(func, self.SPECIFICATION_FILE):
            return self.load_file(getattr(func, self.SPECIFICATION_FILE))
        else:
            return specification

    def generate_specification_file(self, filename: str):
        with open(filename, "w") as f:
            f.writelines(
                json.dumps(self.specification)
                if filename.endswith("json")
                else yaml.safe_dump(self.specification)
            )

    @staticmethod
    def load_file(file_path: str) -> dict:
        with open(file_path) as f:
            if file_path.endswith("json"):
                return json.load(f)
            else:
                return yaml.safe_load(f)

    @staticmethod
    def json_loads(content: typing.Union[str, bytes]) -> typing.Any:
        if not content:
            return None
        return json.loads(content)

    @staticmethod
    def xmltodict(content: typing.Union[str, bytes]):
        data = xmltodict.parse(content)

        for k in list(data.keys()):
            data = dict(data[k]) if isinstance(data[k], OrderedDict) else data[k]
            break
        return data
