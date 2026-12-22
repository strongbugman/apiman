"""OpenAPI2(Swagger) with Starlette"""

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from starlette.endpoints import HTTPEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse
from uvicorn import run

from apiman.starlette import Apiman

app = Starlette()
sub_app = Starlette()
apiman = Apiman(template="./examples/docs/cat_template.yml")
apiman.init_app(app)


# define data
CATS = {
    1: {"id": 1, "name": "DangDang", "age": 2},
    2: {"id": 2, "name": "DingDing", "age": 1},
}
# add schema definition
apiman.add_schema("cat_age", {"type": "integer", "minimum": 0, "maximum": 3000})
apiman.add_schema(
    "Cat",
    {
        "properties": {
            "id": {"description": "global unique", "type": "integer"},
            "name": {"type": "string"},
            "age": {"$ref": "#/definitions/cat_age"},
        },
        "type": "object",
    },
)


# define routes and schema(in doc string)
class Cat(HTTPEndpoint):
    """
    Declare multi method
    ---
    get:
      summary: Get single cat
      tags:
      - cat
      parameters:
      - name: id
        type: string
        in: path
        required: True
      - name: test_param1
        type: string
        in: header
        required: True
      - name: test_param2
        type: string
        in: query
        required: True
      responses:
        "200":
          description: OK
          schema:
            $ref: '#/definitions/Cat'
        "404":
          description: Not found
    """

    def get(self, req: Request):
        apiman.validate_request(req)
        return JSONResponse(CATS[int(req.path_params["id"])])

    def delete(self, req: Request):
        """
        Declare single method
        ---
        summary: Delete single cat
        tags:
        - cat
        parameters:
        - name: id
          type: integer
          in: path
          required: True
        responses:
          "204":
            description: OK
            schema:
              $ref: '#/definitions/Cat'
          "404":
            description: Not found
        """
        cat = CATS.pop(int(req.path_params["id"]))
        return JSONResponse(cat)


# define doc by yaml or json file
@apiman.from_file("./examples/docs/cats_get.yml")
def list_cats(req: Request):
    return JSONResponse(list(CATS.values()))


@apiman.from_file("./examples/docs/cats_post.json")
async def create_cat(req: Request):
    await apiman.async_validate_request(req)
    cat = await req.json()
    CATS[cat["id"]] = cat
    return JSONResponse(cat)


async def create_cat_by_form(req: Request):
    """
    summary: create cat by request form data
    tags:
    - cats
    parameters:
    - name: id
      type: string
      in: formData
      required: True
    - name: name
      type: string
      in: formData
      required: True
    - name: age
      type: string
      in: formData
      required: True
    responses:
      "200":
        description: OK
        schema:
          $ref: '#/definitions/Cat'
    """
    await req.form()
    apiman.validate_request(req)
    cat = dict(await req.form())
    cat["id"] = int(cat["id"])
    cat["age"] = int(cat["age"])
    CATS[cat["id"]] = cat
    return JSONResponse(cat)


app.add_route("/cat/{id}/", Cat)
sub_app.add_route("/cats/", list_cats, methods=["GET"])
sub_app.add_route("/cats/", create_cat, methods=["POST"])
sub_app.add_route("/cats_form/", create_cat_by_form, methods=["POST"])
app.mount("/", sub_app)


def test_app():
    anyio.run(_test_app)


async def _test_app():
    transport = httpx.ASGITransport(app=app)
    spec = apiman.load_specification(app)
    apiman.validate_specification()
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        assert (await client.get(apiman.config["specification_url"])).json() == spec
        assert (await client.get(apiman.config["swagger_url"])).status_code == 200
        assert (await client.get(apiman.config["redoc_url"])).status_code == 200
        # --
        with pytest.raises(Exception):
            await client.get("/cat/1/")
        with pytest.raises(Exception):
            await client.get("/cat/1/?test_param2=test")
        assert (
            await client.get(
                "/cat/1/?test_param2=test", headers={"test_param1": "test"}
            )
        ).status_code == 200
        # --
        with pytest.raises(Exception):
            await client.post("/cats/", json={"name": "test", "id": 3})
        assert (
            await client.post(
                "/cats_form/",
                data={"name": "test", "id": "3", "age": "4"},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        ).status_code == 200
        assert (
            await client.post("/cats/", json={"name": "test", "id": 3, "age": 4})
        ).status_code == 200


if __name__ == "__main__":
    run(app)
