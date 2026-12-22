from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from typing import Any

import jsonschema_rs
import pytest

from apiman import base
from apiman.base import Apiman as BaseApiman


@dataclass
class Request:
    path: str
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)


class Apiman(BaseApiman):
    def get_request_schema(self, request: Request) -> dict[str, Any]:
        return self._get_path_schema(request.path, request.method.lower())

    def get_request_data(self, request: Request, k: str) -> Any:
        return request.data.get(k)

    def get_request_content_type(self, request: Request) -> str:
        return request.headers.get("content-type", "")


def _base_spec(version: str) -> dict[str, Any]:
    if version == "2.0":
        return {
            "swagger": "2.0",
            "info": {"title": "API", "version": "1.0"},
            "paths": {
                "/ping": {
                    "get": {
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
        }
    return {
        "openapi": version,
        "info": {"title": "API", "version": "1.0"},
        "paths": {
            "/ping": {
                "get": {
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }


@pytest.mark.parametrize("version", ["2.0", "3.0.3", "3.1.0"])
def test_validate_specification_accepts_supported_versions(version: str) -> None:
    apiman = Apiman()
    apiman.specification = _base_spec(version)

    apiman.validate_specification()


@pytest.mark.parametrize(
    "specification",
    [
        {"swagger": "2.0", "paths": {}},
        {"openapi": "3.0.3", "paths": {}},
        {"openapi": "3.1.0", "paths": {}},
    ],
)
def test_validate_specification_rejects_invalid_documents(
    specification: dict[str, Any],
) -> None:
    apiman = Apiman()
    apiman.specification = specification

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_specification()


def test_openapi30_validation_rejects_parameter_with_schema_and_content() -> None:
    apiman = Apiman()
    apiman.specification = {
        "openapi": "3.0.3",
        "info": {"title": "API", "version": "1.0"},
        "paths": {
            "/items": {
                "get": {
                    "parameters": [
                        {
                            "name": "q",
                            "in": "query",
                            "schema": {"type": "string"},
                            "content": {
                                "application/json": {
                                    "schema": {"type": "string"},
                                }
                            },
                        }
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_specification()


def test_header_parameters_are_case_insensitive() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "parameters": [
                {
                    "name": "X-Token",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        method="get",
    )

    for header_name in ("x-token", "X-Token", "X-TOKEN"):
        apiman.validate_request(
            Request(
                "/items",
                headers={header_name: "secret"},
                data={"header": {header_name: "secret"}},
            )
        )


def test_non_header_parameter_names_remain_case_sensitive() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "parameters": [
                {
                    "name": "Name",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        method="get",
    )

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(Request("/items", data={"query": {"name": "wrong"}}))


def test_add_path_invalidates_cached_path_schema() -> None:
    apiman = Apiman()
    assert "query" in apiman.get_request_schema(Request("/late"))

    apiman.add_path(
        "/late",
        {
            "parameters": [
                {
                    "name": "required",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        method="get",
    )

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(Request("/late", data={"query": {}}))


def test_reset_and_reload_clear_loaded_state_and_schema_cache() -> None:
    class ReloadingApiman(Apiman):
        def load_specification(self, marker: str) -> dict[str, Any]:
            self.specification["x-marker"] = marker
            return self._load_specification()

    apiman = ReloadingApiman()
    apiman.loaded = True
    apiman._path_schemas["stale"] = {}

    specification = apiman.reload("fresh")

    assert specification["x-marker"] == "fresh"
    assert apiman.loaded is True
    assert apiman._path_schemas == {}


def test_openapi2_parameter_constraints_are_preserved() -> None:
    apiman = Apiman()
    apiman.specification = _base_spec("2.0")
    apiman.add_path(
        "/status",
        {
            "parameters": [
                {
                    "name": "code",
                    "in": "query",
                    "required": True,
                    "type": "string",
                    "pattern": "^[A-Z]+$",
                    "enum": ["OK"],
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        method="get",
    )

    apiman.validate_request(Request("/status", data={"query": {"code": "OK"}}))
    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(Request("/status", data={"query": {"code": "bad"}}))


def test_openapi2_body_uses_declared_consumes_media_type() -> None:
    apiman = Apiman()
    apiman.specification = _base_spec("2.0")
    apiman.add_path(
        "/items",
        {
            "consumes": ["application/problem+json"],
            "parameters": [
                {
                    "name": "body",
                    "in": "body",
                    "required": True,
                    "schema": {
                        "type": "object",
                        "properties": {"title": {"type": "string"}},
                        "required": ["title"],
                    },
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/problem+json"},
            data={"json": {"title": "bad request"}},
        )
    )


def test_required_request_body_rejects_missing_body_even_when_schema_allows_empty() -> (
    None
):
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {}}},
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(
            Request(
                "/items",
                method="POST",
                headers={"content-type": "application/json"},
                data={},
            )
        )
    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/json"},
            data={"json": {}},
        )
    )


@pytest.mark.parametrize(
    "content_type",
    ["application/json; charset=utf-8", "application/problem+json"],
)
def test_json_media_type_matching_accepts_parameters_and_structured_suffixes(
    content_type: str,
) -> None:
    apiman = Apiman()
    apiman.add_path(
        "/errors",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"title": {"type": "string"}},
                            "required": ["title"],
                        }
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    apiman.validate_request(
        Request(
            "/errors",
            method="POST",
            headers={"content-type": content_type},
            data={"json": {"title": "bad request"}},
        )
    )


def test_repeated_query_values_support_array_parameters() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/search",
        {
            "parameters": [
                {
                    "name": "tag",
                    "in": "query",
                    "schema": {"type": "array", "items": {"type": "string"}},
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        method="get",
    )

    apiman.validate_request(
        Request("/search", data={"query": {"tag": ["red", "blue"]}})
    )
    apiman.validate_request(Request("/search", data={"query": {"tag": "red"}}))


def test_repeated_scalar_query_values_remain_invalid() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/search",
        {
            "parameters": [
                {
                    "name": "tag",
                    "in": "query",
                    "schema": {"type": "string"},
                }
            ],
            "responses": {"200": {"description": "OK"}},
        },
        method="get",
    )

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(
            Request("/search", data={"query": {"tag": ["red", "blue"]}})
        )


def test_optional_request_body_is_not_enforced_when_content_type_is_missing() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": False,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"title": {"type": "string"}},
                            "required": ["title"],
                        }
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    # No content-type/body at all: an optional body must not be enforced.
    apiman.validate_request(Request("/items", method="POST"))


def test_required_request_body_still_raises_miss_body_content() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"type": "object"},
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(Request("/items", method="POST"))


def test_required_body_with_array_property_accepts_single_repeated_value() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "tags": {"type": "array", "items": {"type": "string"}}
                            },
                        },
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/x-www-form-urlencoded"},
            data={"form": {"tags": "red"}},
        )
    )


def test_same_location_media_types_do_not_overwrite_each_other() -> None:
    apiman = Apiman()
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
                            "additionalProperties": False,
                        }
                    },
                    "application/problem+json": {
                        "schema": {
                            "type": "object",
                            "properties": {"b": {"type": "string"}},
                            "required": ["b"],
                            "additionalProperties": False,
                        }
                    },
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/json"},
            data={"json": {"a": "x"}},
        )
    )
    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/problem+json"},
            data={"json": {"b": "y"}},
        )
    )

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(
            Request(
                "/items",
                method="POST",
                headers={"content-type": "application/json"},
                data={"json": {"b": "wrong media schema"}},
            )
        )
    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(
            Request(
                "/items",
                method="POST",
                headers={"content-type": "application/problem+json"},
                data={"json": {"a": "wrong media schema"}},
            )
        )


def test_xml_structured_suffix_media_type_matches_declared_xml_body() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/xml": {
                        "schema": {"type": "object"},
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/atom+xml"},
            data={"xml": {}},
        )
    )


def test_operation_level_parameter_overrides_path_level_required() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "parameters": [
                {
                    "name": "q",
                    "in": "query",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "get": {
                "parameters": [
                    {
                        "name": "q",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {"200": {"description": "OK"}},
            },
        },
    )

    # Operation-level required=False must override the path-level required=True.
    apiman.validate_request(Request("/items", data={"query": {}}))


def test_header_parameter_override_identity_is_case_insensitive() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "parameters": [
                {
                    "name": "X-Token",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "get": {
                "parameters": [
                    {
                        "name": "x-token",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {"200": {"description": "OK"}},
            },
        },
    )

    apiman.validate_request(Request("/items", data={"header": {}}))


def test_optional_body_with_content_type_but_no_payload_is_not_validated() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": False,
                "content": {
                    "application/json": {
                        "schema": {"type": "object"},
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/json"},
        )
    )


def test_required_present_json_null_is_allowed_by_nullable_openapi31_schema() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"type": ["object", "null"]},
                    }
                },
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/json"},
            data={"json": None},
        )
    )


def test_required_body_without_a_media_schema_still_requires_payload() -> None:
    apiman = Apiman()
    apiman.add_path(
        "/items",
        {
            "requestBody": {
                "required": True,
                "content": {"application/json": {}},
            },
            "responses": {"200": {"description": "OK"}},
        },
        method="post",
    )

    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(
            Request(
                "/items",
                method="POST",
                headers={"content-type": "application/json"},
            )
        )

    apiman.validate_request(
        Request(
            "/items",
            method="POST",
            headers={"content-type": "application/json"},
            data={"json": None},
        )
    )


OK = {"200": {"description": "OK"}}


def _body_apiman(
    content: dict[str, Any], required: bool = False, schemas: dict | None = None
) -> Apiman:
    apiman = Apiman()
    for name, schema in (schemas or {}).items():
        apiman.add_schema(name, schema)
    apiman.add_path(
        "/items",
        {
            "requestBody": {"required": required, "content": content},
            "responses": OK,
        },
        method="post",
    )
    return apiman


def _post(content_type: str, **data: Any) -> Request:
    return Request(
        "/items", method="POST", headers={"content-type": content_type}, data=data
    )


def test_nested_and_recursive_refs_are_resolved_without_changing_the_document() -> None:
    schemas = {
        "Name": {"type": "string"},
        "Cat": {
            "type": "object",
            "properties": {
                "name": {"$ref": "#/components/schemas/Name"},
                "child": {"$ref": "#/components/schemas/Cat"},
            },
            "required": ["name"],
        },
    }
    apiman = _body_apiman(
        {"application/json": {"schema": {"$ref": "#/components/schemas/Cat"}}},
        schemas=schemas,
    )
    before = copy.deepcopy(apiman.specification)

    apiman.validate_request(
        _post("application/json", json={"name": "a", "child": {"name": "b"}})
    )
    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(
            _post("application/json", json={"name": "a", "child": {"name": 1}})
        )
    assert apiman.specification == before


def test_referenced_parameter_and_array_schema_are_resolved() -> None:
    apiman = Apiman()
    apiman.add_schema("Tags", {"type": "array", "items": {"type": "string"}})
    apiman.specification["components"]["parameters"] = {
        "Tags": {
            "name": "tag",
            "in": "query",
            "required": True,
            "schema": {"$ref": "#/components/schemas/Tags"},
        }
    }
    apiman.add_path(
        "/items",
        {"parameters": [{"$ref": "#/components/parameters/Tags"}], "responses": OK},
        method="get",
    )

    apiman.validate_request(Request("/items", data={"query": {"tag": "red"}}))
    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(Request("/items", data={"query": {}}))


def test_ref_with_escaped_pointer_and_wrong_ref() -> None:
    apiman = _body_apiman({})
    assert apiman.get_by_ref("#/paths/~1items/post/responses") == OK
    with pytest.raises(ValueError, match="Wrong ref"):
        apiman.get_by_ref("#/components/schemas/Missing")


@pytest.mark.parametrize("content_type", ["text/plain", ""])
def test_optional_body_with_undeclared_content_type_is_rejected(
    content_type: str,
) -> None:
    apiman = _body_apiman({"application/json": {"schema": {"type": "object"}}})

    with pytest.raises(jsonschema_rs.ValidationError, match="Miss body content"):
        apiman.validate_request(_post(content_type, **{"": "raw"}))
    with pytest.raises(jsonschema_rs.ValidationError, match="Miss body content"):
        asyncio.run(apiman.async_validate_request(_post(content_type, **{"": "raw"})))
    apiman.validate_request(_post(content_type))
    apiman.validate_request(_post(content_type, **{"": "raw"}), ignore=["json"])


def test_wildcard_and_unparsed_media_types() -> None:
    apiman = _body_apiman(
        {
            "application/*": {"schema": {"type": "object"}},
            "text/plain": {"schema": {"type": "string"}},
        },
        required=True,
    )

    for content_type in ("text/plain", "application/octet-stream"):
        apiman.validate_request(_post(content_type, **{"": "raw"}))
        with pytest.raises(jsonschema_rs.ValidationError):
            apiman.validate_request(_post(content_type))
        with pytest.raises(jsonschema_rs.ValidationError):
            asyncio.run(apiman.async_validate_request(_post(content_type)))
    apiman.validate_request(_post("application/json", json={}))
    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(_post("application/json", json=[]))
    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(_post("image/png"))


def test_json_values_are_not_coerced() -> None:
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
    }
    apiman = _body_apiman({"application/json": {"schema": schema}})

    for data in ({"name": ["a"]}, {"tags": "a"}):
        with pytest.raises(jsonschema_rs.ValidationError):
            apiman.validate_request(_post("application/json", json=data))


def test_openapi2_form_data() -> None:
    apiman = Apiman()
    apiman.specification = _base_spec("2.0")
    apiman.add_path(
        "/items",
        {
            "parameters": [
                {"name": "n", "in": "formData", "type": "string", "required": True},
                {"name": "f", "in": "formData", "type": "file"},
            ],
            "responses": OK,
        },
        method="post",
    )
    form = "application/x-www-form-urlencoded"

    apiman.validate_request(_post(form, form={"n": "a", "f": "a.txt"}))
    for request in (_post(form), _post(""), _post(form, form={"f": "a.txt"})):
        with pytest.raises(jsonschema_rs.ValidationError):
            apiman.validate_request(request)


def test_formats_are_validated() -> None:
    apiman = _body_apiman(
        {"application/json": {"schema": {"type": "string", "format": "date"}}}
    )

    apiman.validate_request(_post("application/json", json="2026-01-01"))
    with pytest.raises(jsonschema_rs.ValidationError):
        apiman.validate_request(_post("application/json", json="tomorrow"))


def test_validators_are_compiled_once(monkeypatch: pytest.MonkeyPatch) -> None:
    built = []
    build = base._build_validator
    monkeypatch.setattr(base, "_build_validator", lambda s: built.append(s) or build(s))
    apiman = _body_apiman({"application/json": {"schema": {"type": "object"}}})

    for _ in range(3):
        apiman.validate_request(_post("application/json", json={}))
    assert len(built) == 1


def test_method_maps_on_one_path_are_merged_without_sharing_input() -> None:
    apiman = Apiman()
    get = {"get": {"responses": OK}}

    apiman.add_path("/a", get)
    apiman.add_path("/a", {"post": {"responses": OK}})

    assert set(apiman.specification["paths"]["/a"]) == {"get", "post"}
    assert set(get) == {"get"}
