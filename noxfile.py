import nox

nox.options.default_venv_backend = "uv"
nox.options.sessions = ["tests", "tests_legacy"]


@nox.session(python=["3.10", "3.11", "3.12", "3.13", "3.14"])
def tests(session: nox.Session) -> None:
    """Run linting, type checking, and tests across supported Python versions."""
    session.install("-e", ".[test]")
    session.run("ruff", "check", "apiman", "tests")
    session.run("mypy", "apiman")
    session.run("pytest", "--cov=apiman", "tests/", *session.posargs)


@nox.session(python="3.10")
def tests_legacy(session: nox.Session) -> None:
    """Run tests against the oldest supported framework versions."""
    session.install(
        "-e",
        ".[test]",
        "jsonschema-rs==0.37.0",
        "starlette==0.27.0",
        "httpx==0.27.2",
        "Django==4.2.*",
        "falcon==3.1.*",
        "bottle==0.12.25",
    )
    session.run("pytest", "tests/", *session.posargs)
