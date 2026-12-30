"""Top-level command-line composition root."""

import pydantic_ai
from typing import Any
import typer
from typer.core import TyperGroup
from typer import rich_utils

from tabulaflow.app.main import AppLLMServiceTier, AppLogLevel, run_chat
from tabulaflow.app.config import InvalidAppConfigError
from tabulaflow.app.credentials import InvalidCredentialStoreError
from tabulaflow.app.session import ResumeError
from tabulaflow.app.theme import ACCENT
from tabulaflow.examples.cli import examples_app
from tabulaflow.research.cli import benchmark_app

pydantic_ai.BANNER_ENABLED = False


def _configure_help_theme() -> None:
    rich_utils.STYLE_USAGE = ""
    rich_utils.STYLE_OPTION = f"bold {ACCENT}"
    rich_utils.STYLE_SWITCH = f"bold {ACCENT}"
    rich_utils.STYLE_NEGATIVE_OPTION = "bold"
    rich_utils.STYLE_NEGATIVE_SWITCH = "bold"
    setattr(rich_utils, "STYLE_METAVAR", "")
    setattr(rich_utils, "STYLE_TYPES", "")
    rich_utils.STYLE_OPTION_ENVVAR = "dim"
    rich_utils.STYLE_REQUIRED_LONG = "dim"
    rich_utils.STYLE_REQUIRED_SHORT = ""
    rich_utils.STYLE_DEPRECATED = ""
    rich_utils.STYLE_COMMANDS_TABLE_FIRST_COLUMN = f"bold {ACCENT}"


_configure_help_theme()


class _RootGroup(TyperGroup):
    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        for i, arg in enumerate(args):
            if arg in self.commands or arg == "--":
                break
            if arg in ("--resume", "-r") and (i + 1 == len(args) or args[i + 1].startswith("-")):
                args[i] = "--resume="
        return super().parse_args(ctx, args)


app = typer.Typer(
    cls=_RootGroup,
    name="tabulaflow",
    help="A data agent for databases, files, and the web.",
    no_args_is_help=False,
    add_completion=False,
    rich_markup_mode="rich",
)
app.add_typer(benchmark_app, name="benchmark")
app.add_typer(examples_app, name="examples")


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    resume: str | None = typer.Option(
        None, "--resume", "-r", metavar="[ID]", help="Browse conversations or resume a session by ID."
    ),
    llm_service_tier: AppLLMServiceTier = typer.Option(
        AppLLMServiceTier.DEFAULT,
        "--llm-service-tier",
        help="LLM request service tier for this launch. Priority may incur premium API pricing.",
    ),
    enable_schema_cache: bool = typer.Option(
        False,
        "--enable-schema-cache",
        help="Persist and reuse database schemas to speed up repeated connections, especially to large or remote databases.",
    ),
    log_level: AppLogLevel = typer.Option(
        AppLogLevel.INFO,
        "--log-level",
        help="Operational file-log level for this session.",
    ),
    browser_pane_port: int | None = typer.Option(
        None,
        "--browser-pane-port",
        help="Strict port for the browser pane. Defaults to the first free port in 61111-61130.",
    ),
    browser_pane_host: str = typer.Option(
        "127.0.0.1",
        "--browser-pane-host",
        help="Bind host for the browser pane.",
    ),
    browser_pane_public_url: str | None = typer.Option(
        None,
        "--browser-pane-public-url",
        help="Public base URL for the browser pane. The session token is appended automatically.",
    ),
) -> None:
    """Start an interactive chat by default or run a subcommand."""
    if ctx.invoked_subcommand is None:
        try:
            run_chat(
                resume=resume,
                llm_service_tier=llm_service_tier,
                enable_schema_cache=enable_schema_cache,
                log_level=log_level,
                browser_pane_port=browser_pane_port,
                browser_pane_host=browser_pane_host,
                browser_pane_public_url=browser_pane_public_url,
            )
        except (InvalidAppConfigError, InvalidCredentialStoreError, ResumeError) as error:
            typer.echo(str(error), err=True)
            raise typer.Exit(1) from None


def main() -> None:
    app()


__all__ = ["app", "main"]
